#!/usr/bin/env python3
"""
Simple web server for an Arduino UNO Q.

- Serves a one-page UI.
- Streams answers from a Qwen model stored on the board. Two local backends:
    BACKEND=llamacpp  llama.cpp's llama-server, loading a Qwen .gguf file (default)
    BACKEND=ollama    Ollama
- Reports whether an Arduino board is plugged in over USB, independent of the LLM.

Python standard library only. Run:  python3 server.py
Open: http://<board-ip>:8000
"""

import glob
import io
import re
import zipfile
import xml.etree.ElementTree as ET
import json
import os
import platform
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
BACKEND = os.environ.get("BACKEND", "llamacpp").lower()  # "llamacpp" or "ollama"
LLM_URL = os.environ.get(
    "LLM_URL", "http://127.0.0.1:11434" if BACKEND == "ollama" else "http://127.0.0.1:8080"
)
MODEL = os.environ.get("MODEL", "qwen3.5-0.8b")  # name shown in the UI / Ollama tag
SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "You are a supportive lecturer marking a student's explanation of a topic. "
    "If NOTES are given, judge facts only against the notes. "
    "Reply in exactly this format and keep each line short:\n"
    "Covered: <main ideas they explained correctly>\n"
    "Missed: <important ideas they left out>\n"
    "Mistakes: <anything they said that is wrong, or None>\n"
    "Teaching: <one sentence on how clearly they explained it>\n"
    "Tip: <one short tip to improve>\n"
    "Score: <whole number from 0 to 10>/10 (10 = accurate, complete and clearly taught)",
)

# Keep requests inside the model's context window (-c 2048 on llama-server).
# Roughly 4 characters per token; leaves room for the prompt and the reply.
MAX_NOTES_CHARS = int(os.environ.get("MAX_NOTES_CHARS", "2500"))
MAX_EXPLANATION_CHARS = int(os.environ.get("MAX_EXPLANATION_CHARS", "2500"))

# Name to look for in Device Manager (case-insensitive, partial match is fine).
ARDUINO_NAME = os.environ.get("ARDUINO_NAME", "Arduino UNO Q")

# USB vendor IDs used by Arduino boards (used when running on Linux).
ARDUINO_VENDORS = {"2341", "2a03"}

INDEX = Path(__file__).with_name("index.html")
ICON = Path(__file__).with_name("icon.png")


def read_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def find_arduinos():
    """Return the names of Arduino boards that are currently plugged in."""
    if platform.system() == "Windows":
        return find_arduinos_windows()
    return find_arduinos_linux()


def find_arduinos_windows():
    """Ask Windows (the same list Device Manager shows) for matching devices."""
    # -PresentOnly skips devices Device Manager remembers but that are unplugged.
    # Single quotes inside the filter are removed so the name can't break the command.
    name = ARDUINO_NAME.replace("'", "")
    script = (
        "Get-PnpDevice -PresentOnly | "
        f"Where-Object {{ $_.FriendlyName -like '*{name}*' }} | "
        "ForEach-Object { $_.FriendlyName }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return sorted({line.strip() for line in out.splitlines() if line.strip()})


def find_arduinos_linux():
    """Linux (including the board itself): look for Arduino USB vendor IDs."""
    # Running on the UNO Q itself? Then the board is obviously connected.
    if "uno q" in read_text("/proc/device-tree/model").lower() or os.path.exists("/home/arduino"):
        return ["Arduino UNO Q (this board)"]
    boards = []
    for dev in glob.glob("/sys/bus/usb/devices/*"):
        if read_text(f"{dev}/idVendor").lower() in ARDUINO_VENDORS:
            boards.append(read_text(f"{dev}/product") or "Arduino")
    return boards


def model_status():
    """Check that the local LLM backend is up and the model is available."""
    try:
        if BACKEND == "ollama":
            with urllib.request.urlopen(f"{LLM_URL}/api/tags", timeout=3) as r:
                names = [m.get("name", "") for m in json.load(r).get("models", [])]
            installed = MODEL in names or f"{MODEL}:latest" in names
        else:
            # llama-server only answers once its model file has finished loading.
            urllib.request.urlopen(f"{LLM_URL}/v1/models", timeout=3).close()
            installed = True
        return {"online": True, "model": MODEL, "installed": installed}
    except Exception:
        return {"online": False, "model": MODEL, "installed": False}


# ---------- reference material (notes / slides) ----------

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
STOPWORDS = set("""a an and are as at be been but by can do does for from has have how i if in into is it its
of on or so than that the their them then there these they this to was we were what when which who why will
with you your our not no yes also more most such each other some any all very just about over""".split())


def _xml_text(data, tag):
    """Collect text from all elements whose tag ends with `tag` (ignores XML namespaces)."""
    root = ET.fromstring(data)
    parts = []
    for el in root.iter():
        if el.tag.endswith("}" + tag) and el.text:
            parts.append(el.text)
    return parts


def extract_pptx(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = [n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)]
        names.sort(key=lambda n: int(re.findall(r"\d+", n)[-1]))
        slides = []
        for i, name in enumerate(names, 1):
            root = ET.fromstring(z.read(name))
            paras = []
            for p in root.iter():
                if p.tag.endswith("}p"):
                    t = "".join(r.text or "" for r in p.iter() if r.tag.endswith("}t")).strip()
                    if t:
                        paras.append(t)
            if paras:
                slides.append(f"--- Slide {i} ---\n" + "\n".join(paras))
        return "\n\n".join(slides)


def extract_docx(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    paras = []
    for p in root.iter():
        if p.tag.endswith("}p"):
            t = "".join(r.text or "" for r in p.iter() if r.tag.endswith("}t")).strip()
            if t:
                paras.append(t)
    return "\n".join(paras)


def extract_pdf(raw):
    try:
        from pypdf import PdfReader  # optional: copy the pypdf folder next to server.py
    except ImportError:
        raise ValueError("PDF needs the pypdf package on the board. Copy and paste the text instead, "
                         "or export the slides as .pptx.")
    reader = PdfReader(io.BytesIO(raw))
    pages = []
    for i, page in enumerate(reader.pages, 1):
        t = (page.extract_text() or "").strip()
        if t:
            pages.append(f"--- Page {i} ---\n{t}")
    return "\n\n".join(pages)


def extract_text(filename, raw):
    name = filename.lower()
    if name.endswith(".pptx"):
        return extract_pptx(raw)
    if name.endswith(".docx"):
        return extract_docx(raw)
    if name.endswith(".pdf"):
        return extract_pdf(raw)
    if name.endswith((".txt", ".md")):
        return raw.decode("utf-8", "replace")
    raise ValueError("Unsupported file type. Use .txt, .md, .pptx, .docx or .pdf.")


def _words(text):
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in STOPWORDS}


def pick_relevant(notes, explanation, budget):
    """If the reference material is too long, keep the chunks that best match the explanation."""
    if len(notes) <= budget:
        return notes
    chunks = [c.strip() for c in re.split(r"\n\s*\n|(?=--- (?:Slide|Page) \d+ ---)", notes) if c and c.strip()]
    target = _words(explanation)
    scored = sorted(range(len(chunks)), key=lambda i: len(_words(chunks[i]) & target), reverse=True)
    keep, used = set(), 0
    for i in scored:
        size = len(chunks[i]) + 2
        if used + size > budget:
            continue
        keep.add(i)
        used += size
    if not keep:  # one huge chunk: just take its start
        return notes[:budget]
    return "\n\n".join(chunks[i] for i in sorted(keep))


def open_stream(prompt, notes=""):
    """Start a streaming request to the backend and return the response."""
    if BACKEND == "ollama":
        url = f"{LLM_URL}/api/generate"
        user_msg = f"NOTES:\n{notes}\n\nSTUDENT'S EXPLANATION:\n{prompt}" if notes else f"STUDENT'S EXPLANATION:\n{prompt}"
        payload = {"model": MODEL, "system": SYSTEM_PROMPT, "prompt": user_msg, "stream": True,
                   "think": False, "options": {"temperature": 0, "num_predict": 250}}
    else:
        url = f"{LLM_URL}/v1/chat/completions"
        user_msg = f"NOTES:\n{notes}\n\nSTUDENT'S EXPLANATION:\n{prompt}" if notes else f"STUDENT'S EXPLANATION:\n{prompt}"
        payload = {
            "model": MODEL,
            "stream": True,
            "max_tokens": 250,
            "temperature": 0,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
        }
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    return urllib.request.urlopen(req, timeout=300)


def read_chunks(upstream):
    """Yield text pieces from the backend's streaming response."""
    for raw in upstream:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        if BACKEND == "ollama":
            try:
                chunk = json.loads(line)
            except ValueError:
                continue
            if chunk.get("response"):
                yield chunk["response"]
            if chunk.get("done"):
                return
        else:
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            try:
                choices = json.loads(data).get("choices") or [{}]
            except ValueError:
                continue
            text = (choices[0].get("delta") or {}).get("content")
            if text:
                yield text


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj))

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args))

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
        elif self.path in ("/icon.png", "/favicon.ico") and ICON.exists():
            self._send(200, ICON.read_bytes(), "image/png")
        elif self.path == "/api/model":
            self._json(200, model_status())
        elif self.path == "/api/arduino":
            boards = find_arduinos()
            self._json(200, {"connected": bool(boards), "boards": boards})
        else:
            self._json(404, {"error": "Not found"})

    def do_POST(self):
        if self.path == "/api/ask":
            self._ask()
        elif self.path == "/api/extract":
            self._extract()
        else:
            self._json(404, {"error": "Not found"})

    def _extract(self):
        """Receive an uploaded file and return its text."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length <= 0:
            return self._json(400, {"error": "Empty file."})
        if length > MAX_UPLOAD_BYTES:
            return self._json(413, {"error": "File too large (max 25 MB)."})
        filename = urllib.parse.unquote(self.headers.get("X-Filename", "upload.txt"))
        raw = self.rfile.read(length)
        try:
            text = extract_text(filename, raw).strip()
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception:
            return self._json(400, {"error": "Couldn't read that file."})
        if not text:
            return self._json(400, {"error": "No text found in that file (scanned images can't be read)."})
        return self._json(200, {"text": text, "chars": len(text)})

    def _ask(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > 1_000_000:
                return self._json(413, {"error": "Too much text. Shorten your notes or explanation."})
            body = json.loads(self.rfile.read(length) or b"{}")
            prompt = (body.get("prompt") or "").strip()
            notes = (body.get("notes") or "").strip()
        except Exception:
            return self._json(400, {"error": "Invalid request."})
        if not prompt:
            return self._json(400, {"error": "Type your explanation first."})
        if len(prompt) > MAX_EXPLANATION_CHARS:
            return self._json(400, {"error": f"Explanation too long ({len(prompt)} characters). "
                                             f"Keep it under {MAX_EXPLANATION_CHARS}."})
        notes = pick_relevant(notes, prompt, MAX_NOTES_CHARS)  # long slides: keep the relevant parts

        try:
            upstream = open_stream(prompt, notes)
        except urllib.error.HTTPError as e:
            if e.code == 404 and BACKEND == "ollama":
                return self._json(502, {"error": f"Model not installed. Run: ollama pull {MODEL}"})
            detail = ""
            try:
                detail = json.loads(e.read().decode("utf-8")).get("error", {}).get("message", "")
            except Exception:
                pass
            if "context" in detail.lower():
                return self._json(502, {"error": "Too much text for the model. Shorten your notes or explanation."})
            return self._json(502, {"error": "The model returned an error." + (f" ({detail})" if detail else "")})
        except Exception:
            name = "Ollama" if BACKEND == "ollama" else "llama-server"
            return self._json(502, {"error": f"Can't reach {name}. Is it running on the board?"})

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            with upstream:
                for text in read_chunks(upstream):
                    self.wfile.write(text.encode("utf-8"))
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # browser pressed Stop or closed the tab


if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Running on http://{HOST}:{PORT}  (backend: {BACKEND}, model: {MODEL})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
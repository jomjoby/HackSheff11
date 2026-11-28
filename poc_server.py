import json
import os
import re
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LLM_URL = "http://127.0.0.1:8080/v1/chat/completions"

# llama-server runs with -c 2048, so keep inputs small.
MAX_REFERENCE_CHARS = 2500    # longer references are trimmed
MAX_EXPLANATION_CHARS = 2500  # longer explanations are rejected


def load_env(path=".env"):
    """Minimal .env loader (no extra packages needed)."""
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env()
ELEVEN_KEY = os.environ.get("API_KEY", "")
ELEVEN_VOICE = os.environ.get("ELEVENLABS_VOICE_ID", "fATgBRI8wg5KkDFg8vBd")  # default voice
ELEVEN_MODEL = os.environ.get("ELEVENLABS_MODEL_ID", "eleven_flash_v2_5")  # low latency

SCORE_RE = re.compile(r"Score:\s*(\d+(?:\.\d+)?)\s*/\s*10", re.IGNORECASE)

HTML = rb"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8" />
  <title>UNO Q Study Buddy PoC</title>
  <style>
    body { font-family: sans-serif; max-width: 640px; margin: 32px auto; padding: 0 16px; }
    textarea { width: 100%; height: 85px; margin-bottom: 10px; }
    button { padding: 10px 16px; font-size: 15px; }
    button:disabled { opacity: 0.5; }
    pre { background: #f3f3f3; padding: 12px; white-space: pre-wrap; }
    #score { font-size: 48px; font-weight: bold; margin: 8px 0; }
    #error { color: #c00; font-weight: bold; }
  </style>
</head>
<body>
  <h2>UNO Q Study Buddy (PoC)</h2>
  <label><b>Reference Note:</b></label>
  <textarea id="ref"></textarea>
  <label><b>Your Explanation:</b></label>
  <textarea id="exp"></textarea>
  <button id="checkBtn" onclick="check()">Check Accuracy</button>
  <button onclick="speak()">Replay Audio</button>
  <p id="status">Idle</p>
  <p id="error"></p>
  <div id="score"></div>
  <pre id="out"></pre>
  <audio id="player"></audio>
  <script>
    const $ = (id) => document.getElementById(id);

    // Tiny silent WAV, used to "unlock" the <audio> element during the click.
    function silentWavUrl() {
      const n = 80, buf = new ArrayBuffer(44 + n * 2), v = new DataView(buf);
      const str = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
      str(0, "RIFF"); v.setUint32(4, 36 + n * 2, true); str(8, "WAVEfmt ");
      v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
      v.setUint32(24, 8000, true); v.setUint32(28, 16000, true);
      v.setUint16(32, 2, true); v.setUint16(34, 16, true);
      str(36, "data"); v.setUint32(40, n * 2, true);
      return URL.createObjectURL(new Blob([buf], { type: "audio/wav" }));
    }

    // Must run synchronously inside a click handler.
    function unlockAudio() {
      const player = $("player");
      player.src = silentWavUrl();
      const p = player.play();
      if (p) p.then(() => player.pause()).catch(() => {});
      if (window.speechSynthesis) speechSynthesis.speak(new SpeechSynthesisUtterance(""));
    }

    function browserSpeak(text) {
      if (!window.speechSynthesis) return false;
      speechSynthesis.cancel();
      speechSynthesis.speak(new SpeechSynthesisUtterance(text));
      return true;
    }

    async function speak() {
      const text = $("out").textContent;
      if (!text) return;
      const status = $("status");
      status.textContent = "Generating audio...";
      let blob;
      try {
        const r = await fetch("/speak", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text })
        });
        if (!r.ok) {
          const err = await r.json().catch(() => ({}));
          throw new Error(err.error || "TTS failed");
        }
        blob = await r.blob();
      } catch (e) {
        // Offline or no API key: use the browser's built-in voice.
        status.textContent = browserSpeak(text)
          ? "Done (browser voice: " + e.message + ")"
          : "Audio error: " + e.message;
        return;
      }
      const player = $("player");
      player.src = URL.createObjectURL(blob);
      try {
        await player.play();
        status.textContent = "Done";
      } catch (e) {
        status.textContent = "Click Replay Audio";
      }
    }

    async function check() {
      const btn = $("checkBtn"), status = $("status"), error = $("error");
      unlockAudio();
      btn.disabled = true;
      error.textContent = "";
      status.textContent = "Running on UNO Q...";
      try {
        const r = await fetch("/check", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ reference: $("ref").value, explanation: $("exp").value })
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok || !data.feedback) throw new Error(data.error || ("Server error " + r.status));
        $("out").textContent = data.feedback;
        $("score").textContent = (data.score === null || data.score === undefined ? "?" : data.score) + "/10";
        status.textContent = "Done";
        speak();
      } catch (e) {
        error.textContent = "Error: " + e.message;
        status.textContent = "Idle";
      } finally {
        btn.disabled = false;
      }
    }
  </script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def send_json(self, code, obj):
        out = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        if self.path != "/":
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(HTML)))
        self.end_headers()
        self.wfile.write(HTML)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
        except (ValueError, UnicodeDecodeError) as exc:
            self.send_json(400, {"error": f"Bad request: {exc}"})
            return

        if self.path == "/check":
            self.handle_check(body)
        elif self.path == "/speak":
            self.handle_speak(body)
        else:
            self.send_response(404)
            self.end_headers()

    def handle_check(self, body):
        reference = str(body.get("reference") or "").strip()
        explanation = str(body.get("explanation") or "").strip()
        if not reference:
            self.send_json(400, {"error": "Reference Note is empty"})
            return
        if not explanation:
            self.send_json(400, {"error": "Your Explanation is empty"})
            return
        if len(explanation) > MAX_EXPLANATION_CHARS:
            self.send_json(400, {
                "error": f"Explanation is too long ({len(explanation)} characters). "
                         f"Please keep it under {MAX_EXPLANATION_CHARS}."
            })
            return
        reference = reference[:MAX_REFERENCE_CHARS]

        prompt = (
            "Grade the Student Explanation against the Reference Note.\n"
            "Rules:\n"
            "- Never just copy a sentence from the Reference Note without explaining why it matters.\n"
            "- First line: 'Wrong/Incomplete:' if inaccurate or missing key points, or 'Accurate.' if right.\n"
            "- Next 1-2 short lines: state what is inaccurate or missing in plain words.\n"
            "- Last line must be exactly 'Score: X/10' where X is a whole number from 0 to 10.\n\n"
            f"Reference Note:\n{reference}\n\n"
            f"Student Explanation:\n{explanation}"
        )
        req_body = json.dumps({
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 100,
            "temperature": 0.0,
            "repeat_penalty": 1.15,
            "chat_template_kwargs": {"enable_thinking": False},
        }).encode("utf-8")

        req = urllib.request.Request(
            LLM_URL,
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                text = result["choices"][0]["message"]["content"].strip()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            if "context" in detail.lower():
                self.send_json(400, {"error": "Too much text, shorten it"})
            else:
                self.send_json(502, {"error": f"LLM error {exc.code}: {detail[:300]}"})
            return
        except Exception as exc:
            self.send_json(502, {"error": f"Could not reach llama-server: {exc}"})
            return

        match = SCORE_RE.search(text)
        score = None
        if match:
            value = max(0.0, min(10.0, float(match.group(1))))
            score = int(value) if value.is_integer() else value
        self.send_json(200, {"feedback": text, "score": score})

    def handle_speak(self, body):
        text = str(body.get("text") or "").strip()
        if not text:
            self.send_json(400, {"error": "No text provided"})
            return
        if not ELEVEN_KEY:
            self.send_json(500, {"error": "API_KEY not set"})
            return

        req = urllib.request.Request(
            f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVEN_VOICE}",
            data=json.dumps({"text": text, "model_id": ELEVEN_MODEL}).encode("utf-8"),
            headers={
                "xi-api-key": ELEVEN_KEY,
                "Content-Type": "application/json",
                "Accept": "audio/mpeg",
                "User-Agent": "uno-q-study-buddy/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                audio = resp.read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(audio)))
            self.end_headers()
            self.wfile.write(audio)
        except Exception as exc:
            self.send_json(502, {"error": str(exc)})

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    print("running the server on http://127.0.0.1:8000")
    ThreadingHTTPServer(("127.0.0.1", 8000), Handler).serve_forever()

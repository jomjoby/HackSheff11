import json
import os
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LLM_URL = "http://127.0.0.1:8080/v1/chat/completions"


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
ELEVEN_VOICE = os.environ.get("ELEVENLABS_VOICE_ID", "21m00Tcm4TlvDq8ikWAM")  # default voice
ELEVEN_MODEL = os.environ.get("ELEVENLABS_MODEL_ID", "eleven_flash_v2_5")  # low latency

HTML = b"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8" />
  <title>UNO Q Study Buddy PoC</title>
  <style>
    body { font-family: sans-serif; max-width: 640px; margin: 32px auto; padding: 0 16px; }
    textarea { width: 100%; height: 85px; margin-bottom: 10px; }
    button { padding: 10px 16px; font-size: 15px; }
    pre { background: #f3f3f3; padding: 12px; white-space: pre-wrap; }
  </style>
</head>
<body>
  <h2>UNO Q Study Buddy (PoC)</h2>
  <label><b>Reference Note:</b></label>
  <textarea id="ref"></textarea>
  <label><b>Your Explanation:</b></label>
  <textarea id="exp"></textarea>
  <button onclick="check()">Check Accuracy</button>
  <button onclick="speak()">Replay Audio</button>
  <p id="status">Idle</p>
  <pre id="out"></pre>
  <audio id="player"></audio>
  <script>
    async function speak() {
      const text = document.getElementById("out").textContent;
      if (!text) return;
      const status = document.getElementById("status");
      status.textContent = "Generating audio...";
      try {
        const r = await fetch("/speak", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text })
        });
        if (!r.ok) {
          const err = await r.json();
          throw new Error(err.error || "TTS failed");
        }
        const blob = await r.blob();
        const player = document.getElementById("player");
        player.src = URL.createObjectURL(blob);
        await player.play();
        status.textContent = "Done";
      } catch (e) {
        status.textContent = "Audio error: " + e.message;
      }
    }

    async function check() {
      const status = document.getElementById("status");
      status.textContent = "Running on UNO Q...";
      const payload = {
        reference: document.getElementById("ref").value,
        explanation: document.getElementById("exp").value
      };
      const r = await fetch("/check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      const data = await r.json();
      document.getElementById("out").textContent = data.feedback || JSON.stringify(data, null, 2);
      status.textContent = "Done";
      if (data.feedback) speak();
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
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")

        if self.path == "/check":
            self.handle_check(body)
        elif self.path == "/speak":
            self.handle_speak(body)
        else:
            self.send_response(404)
            self.end_headers()

    def handle_check(self, body):
        prompt = (
            "Grade the Student Explanation against the Reference Note.\n"
            "Rules:\n"
            "- Never just copy a sentence from the Reference Note without explaining why it matters.\n"
            "- First line: 'Wrong/Incomplete:' if inaccurate or missing key points, or 'Accurate.' if right.\n"
            "- Next 1-2 short lines: state what is inaccurate or missing in plain words.\n\n"
            f"Reference Note:\n{body.get('reference', '')}\n\n"
            f"Student Explanation:\n{body.get('explanation', '')}"
        )
        req_body = json.dumps({
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 80,
            "temperature": 0.0,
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
                text = result["choices"][0]["message"]["content"]
            self.send_json(200, {"feedback": text})
        except Exception as exc:
            self.send_json(500, {"error": str(exc)})

    def handle_speak(self, body):
        text = (body.get("text") or "").strip()
        if not text:
            self.send_json(400, {"error": "No text provided"})
            return
        if not ELEVEN_KEY:
            self.send_json(500, {"error": "API_KEY not found in .env"})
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
            self.send_json(500, {"error": str(exc)})

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    print("running the server")
    ThreadingHTTPServer(("127.0.0.1", 8000), Handler).serve_forever()
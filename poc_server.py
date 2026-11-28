import json
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

LLM_URL = "http://127.0.0.1:8080/v1/chat/completions"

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
  <p id="status">Idle</p>
  <pre id="out"></pre>
  <script>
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
    }
  </script>
</body>
</html>
"""

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        print("do get")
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
        print("do post")
        if self.path != "/check":
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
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
            out = json.dumps({"feedback": text}).encode("utf-8")
            self.send_response(200)
        except Exception as exc:
            out = json.dumps({"error": str(exc)}).encode("utf-8")
            self.send_response(500)

        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, fmt, *args):
        return

if __name__ == "__main__":
    print("running the server")
    HTTPServer(("127.0.0.1", 8000), Handler).serve_forever()

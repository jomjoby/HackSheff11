"""LED face helper for the Arduino UNO Q (runs on the board's Linux side).

Listens on 127.0.0.1:8090 and forwards the face state to the sketch through the
arduino-router (MessagePack-RPC over /var/run/arduino-router.sock).
Python standard library only - the board has no internet.

    GET /idle  /listening  /thinking  /marking  /speaking  /offline   (or /0 .. /5)

Run:   python3 led_helper.py
Test:  curl http://127.0.0.1:8090/thinking
"""
import json
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROUTER_SOCK = "/var/run/arduino-router.sock"
PORT = 8090
STATES = ["idle", "listening", "thinking", "marking", "speaking", "offline"]  # same order as the sketch


# ---- Tiny MessagePack (only what the RPC messages need) ----
def pack(obj):
    if obj is None:
        return b"\xc0"
    if obj is True:
        return b"\xc3"
    if obj is False:
        return b"\xc2"
    if isinstance(obj, int):
        if 0 <= obj < 128:
            return bytes([obj])
        if -32 <= obj < 0:
            return struct.pack("b", obj)
        return b"\xd3" + struct.pack(">q", obj)
    if isinstance(obj, str):
        data = obj.encode("utf-8")
        if len(data) < 32:
            return bytes([0xA0 | len(data)]) + data
        return b"\xda" + struct.pack(">H", len(data)) + data
    if isinstance(obj, (list, tuple)):
        head = bytes([0x90 | len(obj)]) if len(obj) < 16 else b"\xdc" + struct.pack(">H", len(obj))
        return head + b"".join(pack(x) for x in obj)
    raise TypeError(f"can't pack {type(obj)}")


def unpack(buf, i=0):
    """Return (value, next_index). Raises IndexError if buf is incomplete."""
    b = buf[i]
    i += 1
    if b <= 0x7F:
        return b, i
    if b >= 0xE0:
        return b - 256, i
    if 0xA0 <= b <= 0xBF:
        n = b & 0x1F
        return _take(buf, i, n).decode("utf-8", "replace"), i + n
    if 0x90 <= b <= 0x9F:
        return _array(buf, i, b & 0x0F)
    if 0x80 <= b <= 0x8F:
        return _map(buf, i, b & 0x0F)
    if b == 0xC0:
        return None, i
    if b == 0xC2:
        return False, i
    if b == 0xC3:
        return True, i
    fixed = {0xCC: ">B", 0xCD: ">H", 0xCE: ">I", 0xCF: ">Q", 0xD0: ">b", 0xD1: ">h",
             0xD2: ">i", 0xD3: ">q", 0xCA: ">f", 0xCB: ">d"}
    if b in fixed:
        size = struct.calcsize(fixed[b])
        return struct.unpack(fixed[b], _take(buf, i, size))[0], i + size
    lengths = {0xD9: ">B", 0xDA: ">H", 0xDB: ">I", 0xC4: ">B", 0xC5: ">H", 0xC6: ">I",
               0xDC: ">H", 0xDD: ">I", 0xDE: ">H", 0xDF: ">I"}
    if b in lengths:
        size = struct.calcsize(lengths[b])
        n = struct.unpack(lengths[b], _take(buf, i, size))[0]
        i += size
        if b in (0xDC, 0xDD):
            return _array(buf, i, n)
        if b in (0xDE, 0xDF):
            return _map(buf, i, n)
        data = _take(buf, i, n)
        return (data.decode("utf-8", "replace") if b >= 0xD9 else data), i + n
    raise ValueError(f"unsupported msgpack byte 0x{b:02x}")


def _take(buf, i, n):
    if i + n > len(buf):
        raise IndexError("incomplete")
    return buf[i:i + n]


def _array(buf, i, n):
    out = []
    for _ in range(n):
        v, i = unpack(buf, i)
        out.append(v)
    return out, i


def _map(buf, i, n):
    out = {}
    for _ in range(n):
        k, i = unpack(buf, i)
        v, i = unpack(buf, i)
        out[k] = v
    return out, i


# ---- RPC call through the router ----
_msgid = 0
_lock = threading.Lock()


def rpc_call(method, *params, timeout=2.0):
    """Send [0, msgid, method, params] and wait for [1, msgid, error, result]."""
    global _msgid
    with _lock:
        _msgid = (_msgid + 1) % 0x7FFFFFFF
        msgid = _msgid
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(ROUTER_SOCK)
            s.sendall(pack([0, msgid, method, list(params)]))
            buf = b""
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    raise ConnectionError("router closed the connection")
                buf += chunk
                try:
                    msg, _ = unpack(buf)
                except IndexError:
                    continue            # need more bytes
                if isinstance(msg, list) and len(msg) == 4 and msg[0] == 1 and msg[1] == msgid:
                    if msg[2]:
                        raise RuntimeError(f"sketch error: {msg[2]}")
                    return msg[3]
                buf = b""               # some other message; keep waiting


def set_state(name):
    name = name.strip("/").lower()
    state = int(name) if name.isdigit() else STATES.index(name)
    if not 0 <= state < len(STATES):
        raise ValueError("state out of range")
    rpc_call("set_state", state)
    return STATES[state]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        name = self.path.strip("/").lower()
        if name in ("", "help"):
            return self.reply(200, {"states": STATES})
        if not (name in STATES or (name.isdigit() and int(name) < len(STATES))):
            return self.reply(400, {"error": f"unknown state '{name}'", "states": STATES})
        try:
            self.reply(200, {"ok": True, "state": set_state(name)})
        except PermissionError:
            self.reply(500, {"error": f"no permission for {ROUTER_SOCK}: run with sudo, or "
                                         "'sudo usermod -aG arduino-router arduino' then log in again"})
        except Exception as exc:
            self.reply(500, {"error": str(exc)})

    do_POST = do_GET

    def reply(self, code, obj):
        out = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    print(f"LED helper on http://127.0.0.1:{PORT} -> {ROUTER_SOCK}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

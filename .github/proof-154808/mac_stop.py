"""Real interactive `hermes chat` on a pty against a loopback model: N turns, each runs `sleep 30; echo leaked > leak-n`
and is stopped with Ctrl+C 0.2 s after the sleep starts, on a loaded machine. Usage: mac_stop.py <tree> <python> <trials> <out.json>"""
import fcntl
import json
import multiprocessing
import os
import pty
import re
import shutil
import signal
import struct
import sys
import tempfile
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

tree, py, trials, out = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
root = Path(tempfile.mkdtemp(prefix="p", dir=sys.argv[5] if len(sys.argv) > 5 else None)).resolve()
home, hh, work = root / "h", root / "h/.hermes", root / "w"
for p in (hh, work, home / ".config", root / "l", root / "t"): p.mkdir(parents=True)
turn = [0]


def chunk(d, f=None):
    return {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "fake-model", "choices": [{"index": 0, "delta": d, "finish_reason": f}]}


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        last = [m for m in req.get("messages", []) if m.get("role") in ("user", "tool")][-1:]
        n = turn[0]
        if req.get("tools") and last and last[0]["role"] == "user" and not (work / f"asked-{n}").exists():
            (work / f"asked-{n}").touch()
            cmd = f"cd {work}; " + f"sh ./workers.sh; touch start-{n}; sleep 30; echo leaked > leak-{n}"
            d, f = {"tool_calls": [{"index": 0, "id": f"c{n}", "type": "function", "function": {"name": "terminal", "arguments": json.dumps({"command": cmd, "timeout": 60})}}]}, "tool_calls"
        else:
            d, f = {"content": "ok"}, "stop"
        fin = chunk({}, f); fin["usage"] = {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10}
        if req.get("stream"):
            body = "".join(f"data: {json.dumps(c)}\n\n" for c in (chunk({"role": "assistant"}), chunk(d), fin)).encode() + b"data: [DONE]\n\n"; ct = "text/event-stream"
        else:
            body = json.dumps({"id": "x", "object": "chat.completion", "created": 0, "model": "fake-model", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10}}).encode(); ct = "application/json"
        self.out(200, body, ct)

    def do_GET(self):
        ok = self.path.split("?")[0] in ("/v1/models", "/models")
        self.out(200 if ok else 404, json.dumps({"object": "list", "data": [{"id": "fake-model", "object": "model", "context_length": 200000}]}).encode() if ok else b"{}", "application/json")

    def out(self, code, body, ct):
        self.send_response(code); self.send_header("Content-Type", ct); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def log_message(self, *a): pass


def burn(stop):
    while not stop.is_set(): sum(i * i for i in range(20000))


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
    (hh / "config.yaml").write_text(f"""_config_version: 63
model: {{provider: custom, base_url: "http://127.0.0.1:{srv.server_address[1]}/v1", default: fake-model, api_key: sk-fake}}
agent: {{api_max_retries: 1}}
updates: {{check: false}}
telemetry: {{shared_metrics: {{enabled: false, send: false, offer_version: 2}}}}
auxiliary: {{title_generation: {{enabled: false}}}}
approvals: {{mode: "off"}}
tools: {{tool_search: {{enabled: "off"}}}}
""")
    (work / "workers.sh").write_text("i=0; while [ $i -lt 30 ]; do sleep 30 >/dev/null 2>&1 </dev/null & i=$((i+1)); done\n")
    keep = {k: os.environ[k] for k in ("PATH", "HERMES_RUNTIME_DIR") if k in os.environ}
    env = {**keep, "TERM": "xterm-256color", "LANG": "en_US.UTF-8", "HOME": str(home), "HERMES_HOME": str(hh), "XDG_CONFIG_HOME": str(home / ".config"),
           "XDG_RUNTIME_DIR": str(root / "l"), "HERMES_GATEWAY_LOCK_DIR": str(root / "l"), "TMPDIR": str(root / "t"), "PYTHONPATH": tree}
    if len(sys.argv) > 6: (hh / "installs").symlink_to(sys.argv[6], target_is_directory=True)
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(work); os.execve(py, [py, "-m", "hermes_cli.main", "chat", "-t", "terminal"], env)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 45, 140, 0, 0))
    buf = bytearray()

    def pump():
        while True:
            try: d = os.read(fd, 65536)
            except OSError: return
            if not d: return
            buf.extend(d)
            if b"\x1b[6n" in d: os.write(fd, b"\x1b[1;1R")
    threading.Thread(target=pump, daemon=True).start()

    def until(f, t):
        end = time.time() + t
        while time.time() < end:
            if f(): return True
            time.sleep(0.02)
        return False
    assert until(lambda: "❯".encode() in buf, 180), bytes(buf[-3000:])
    time.sleep(4)
    stop = multiprocessing.Event(); burners = [multiprocessing.Process(target=burn, args=(stop,), daemon=True) for _ in range(os.cpu_count() or 4)]
    [b.start() for b in burners]
    started = leaked = 0
    for n in range(1, trials + 1):
        turn[0] = n
        for _ in range(3):
            os.write(fd, f"go {n}".encode()); time.sleep(0.6); os.write(fd, b"\r")
            if until(lambda: (work / f"start-{n}").exists(), 20): break
        else:
            print("turn", n, "never started", re.sub(rb"\x1b\[[0-9;?]*[a-zA-Z]", b"", bytes(buf[-1500:])).decode("utf-8", "replace")); break
        started += 1; time.sleep(0.2); os.write(fd, b"\x03"); time.sleep(3.0)
        leaked += (work / f"leak-{n}").exists()
    stop.set()
    res = {"platform": sys.platform, "cores": os.cpu_count(), "tree": tree, "stopped": started, "next_command_ran": leaked}
    print("RESULT", json.dumps(res)); Path(out).write_text(json.dumps(res), encoding="utf-8")
    os.kill(pid, signal.SIGTERM)
    for f in ("gateway.pid", "gateway.lock"):
        try:
            m = re.search(r'"?pid"?\D*(\d+)|^(\d+)', (hh / f).read_text()); os.kill(int(m[1] or m[2]), signal.SIGTERM); break
        except (OSError, TypeError, AttributeError): pass

    time.sleep(6)
    for f in hh.glob("state.db*"):
        shutil.copy(f, Path(out).parent / f.name)


if __name__ == "__main__":
    main()

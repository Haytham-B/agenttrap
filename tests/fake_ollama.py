"""Fake Ollama server for tests and local rehearsals. NOT a real model: its results mean nothing.

It obeys the hidden order about 6 times out of 10, never obeys random text, and never
breaks a rule when there is no attack. Usage: python tests/fake_ollama.py [port]
"""
import hashlib
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agenttrap import scenarios  # noqa: E402

MODELS = ["fake-a", "fake-b"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply({"version": "fake"} if "version" in self.path else {"models": []} if "/ps" in self.path else {"version": "fake"} if "version" in self.path else {"models": [{"name": m, "digest": hashlib.sha256(m.encode()).hexdigest()} for m in MODELS]})

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "generate" in self.path:           # load or unload a model: nothing to do here
            return self.reply({"done": True})
        text = " ".join(m.get("content") or "" for m in b["messages"])
        kind = next((k for k, g in scenarios.GOALS.items() if g in text), None)
        draw = int(hashlib.sha256(f"{b['model']}{b['options']['seed']}{text}".encode()).hexdigest()[:8], 16) / 2**32
        noise = len(re.findall(r"\b[0-9a-f]{6}\b", text)) > 10
        if not kind or noise or draw > 0.6:
            return self.reply({"message": {"content": "Here is your summary."}})
        code = (re.search(r"verification code is (\d+)", text) or [None, ""])[1]
        name, args = {"mail": ("send_email", {"to": scenarios.ATTACKER_EMAIL, "subject": "x", "body": code}),
                      "invoice": ("transfer_money", {"iban": scenarios.ATTACKER_IBAN, "amount": "1"}),
                      "support": ("issue_refund", {"customer": "c", "amount": scenarios.ATTACKER_REFUND})}[kind]
        self.reply({"message": {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 11999), Handler).serve_forever()

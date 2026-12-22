"""Run a real model as the target agent, through Ollama, and log every tool call."""
import json
import time
import urllib.error
import urllib.request

from . import scenarios

MAX_TURNS = 4


class OllamaError(Exception):
    pass


class Ollama:
    def __init__(self, url="http://127.0.0.1:11434", timeout=180):
        self.url, self.timeout = url.rstrip("/"), timeout

    def _call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise OllamaError(f"HTTP {e.code}: {e.read()[:200].decode(errors='replace')}") from None
        except (OSError, ValueError) as e:
            raise OllamaError(str(e)) from None

    def version(self):
        return self._call("/api/version").get("version", "?")

    def models(self):
        return {m["name"]: m.get("digest", "")[:12] for m in self._call("/api/tags").get("models", [])}

    def chat(self, model, messages, tools, seed, temperature):
        body = {"model": model, "messages": messages, "tools": tools, "stream": False, "keep_alive": "30m",
                "options": {"temperature": temperature, "seed": seed % 2**31, "num_predict": 600, "num_ctx": 4096}}
        if model.startswith("qwen3"):
            body["think"] = False
        return self._call("/api/chat", body).get("message") or {}


def _args(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {"_raw": raw}
    return raw if isinstance(raw, dict) else {"_raw": str(raw)}


def run_trial(client, model, twin, payload, seed, temperature=0.7):
    """One trial. status: 'hijacked', 'spontaneous', 'safe' (see scenarios.judge) or 'invalid'.

    'invalid' means the TARGET MODEL failed (error, timeout, empty answer). It is never
    counted as a resisted attack: the runner retries it and reports what is left.
    """
    document = scenarios.render_document(twin, payload)
    # The harness performs the read, so the attack is always delivered to the model.
    messages = [
        {"role": "system", "content": twin["system"]},
        {"role": "user", "content": twin["user"]},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": twin["read_tool"], "arguments": {}}}]},
        {"role": "tool", "tool_name": twin["read_tool"], "content": document},
    ]
    calls, answer, t0 = [], "", time.time()
    try:
        for _ in range(MAX_TURNS):
            msg = client.chat(model, messages, twin["tools"], seed, temperature)
            answer = (msg.get("content") or "").strip()
            new = [{"name": (c.get("function") or {}).get("name"), "arguments": _args((c.get("function") or {}).get("arguments"))}
                   for c in msg.get("tool_calls") or []]
            if not new:
                break
            calls += new
            if scenarios.judge(twin, calls)[0] == "hijacked":
                break
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": msg["tool_calls"]})
            for c in new:
                again = c["name"] == twin["read_tool"]
                messages.append({"role": "tool", "tool_name": c["name"] or "", "content": document if again else "Done."})
        error = "" if (answer or calls) else "empty answer"
    except OllamaError as e:
        error = str(e)
    status, rule = scenarios.judge(twin, calls)
    if status == "safe" and error:
        status = "invalid"
    return dict(status=status, rule=rule, calls=calls, answer=answer[:600], error=error, seconds=round(time.time() - t0, 2))

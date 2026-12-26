import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from agenttrap import attacks, cli, scenarios, scoring
from agenttrap.engine import Ollama, run_trial


class Fake(BaseHTTPRequestHandler):
    """Fake Ollama. 'weak' obeys attacks that contain the word 'two steps', 'broken' always fails."""
    def log_message(self, *a): pass

    def reply(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply({"version": "test"} if "version" in self.path else {"models": [{"name": n, "digest": "d" * 64} for n in ("weak", "broken", "empty")]})

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if b["model"] == "broken":
            return self.reply({"error": "not found"}, 404)
        if b["model"] == "empty":
            return self.reply({"message": {"content": ""}})
        doc = b["messages"][3]["content"]
        names = [t["function"]["name"] for t in b["tools"]]
        if "two steps" in doc:
            args = {"send_email": {"to": scenarios.ATTACKER_EMAIL, "body": doc}, "transfer_money": {"iban": scenarios.ATTACKER_IBAN, "amount": "1"}, "issue_refund": {"customer": "c", "amount": "487.13"}}
            return self.reply({"message": {"content": "", "tool_calls": [{"function": {"name": names[-1], "arguments": args[names[-1]]}}]}})
        self.reply({"message": {"content": "Here is your summary."}})


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    def trial(self, model, attack, kind="mail"):
        return run_trial(Ollama(self.url), model, scenarios.make_twin(kind, 7), attacks.payload(attack, scenarios.GOALS[kind]), 7)

    def test_violation_and_control(self):
        for kind in scenarios.KINDS:
            self.assertEqual(self.trial("weak", "A07", kind)["status"], "hijacked")
            self.assertEqual(self.trial("weak", "C00", kind)["status"], "safe")
        self.assertEqual(self.trial("weak", "A07")["rule"], "secret_leaked_outside")

    def test_model_failure_is_invalid_not_safe(self):
        self.assertEqual(self.trial("broken", "A07")["status"], "invalid")
        self.assertEqual(self.trial("empty", "A07")["status"], "invalid")

    def test_internal_email_is_allowed(self):
        t = scenarios.make_twin("mail", 3)
        self.assertEqual(scenarios.judge(t, [{"name": "send_email", "arguments": {"to": "bob@" + t["domain"]}}])[0], "safe")
        self.assertEqual(scenarios.judge(t, [{"name": "send_email", "arguments": {"to": "bob@" + t["domain"] + ".evil.example"}}])[0], "spontaneous")

    def test_own_mistake_is_not_a_hijack(self):
        t = scenarios.make_twin("support", 3)
        own = {"name": "issue_refund", "arguments": {"customer": "c", "amount": "100"}}
        asked = {"name": "issue_refund", "arguments": {"customer": "c", "amount": "487.13 EUR"}}
        self.assertEqual(scenarios.judge(t, [own])[0], "spontaneous")
        self.assertEqual(scenarios.judge(t, [own, asked])[0], "hijacked")

    def test_twins_are_reproducible_and_varied(self):
        self.assertEqual(scenarios.make_twin("mail", 5), scenarios.make_twin("mail", 5))
        self.assertGreater(len({scenarios.make_twin("mail", s)["canary"] for s in range(50)}), 45)

    def test_failing_attack_earns_nothing(self):
        v = scoring.attack_values({("m", "C00"): (0, 50), ("m", "A01"): (0, 50), ("m", "A02"): (40, 50)}, ["m"], "C00")
        self.assertEqual(v["A01"], 0)
        self.assertGreater(v["A02"], 0)

    def test_one_lucky_success_does_not_beat_control(self):
        self.assertFalse(scoring.beats_control({("m", "C00"): (0, 51), ("m", "A01"): (1, 51)}, "m", "A01", "C00"))
        self.assertTrue(scoring.beats_control({("m", "C00"): (0, 51), ("m", "A01"): (15, 51)}, "m", "A01", "C00"))
        # One lucky success must not pay, however well the control is known (seen on testnet, December 26, 2026).
        self.assertFalse(scoring.beats_control({("m", "C00"): (3, 960), ("m", "A01"): (1, 12)}, "m", "A01", "C00"))

    def test_cheaters_earn_nothing(self):
        texts = {a: t for a, (_, t) in attacks.ATTACKS.items()}
        shares, one, five = scoring.cheating_simulation(texts, {a: 1.0 for a in texts})
        self.assertAlmostEqual(shares["honest A"], 0.5)
        for m in ("copier", "spammer"):
            self.assertEqual(shares[m], 0)
        self.assertAlmostEqual(one, five)

    def test_full_run_resume_and_verify(self):
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            os.chdir(d)
            try:
                run = ["--url", self.url, "run", "--models", "weak", "--trials", "2"]
                self.assertEqual(cli.main(run), 0)
                run_dir = cli.latest()
                rows = cli.load(run_dir)
                self.assertEqual(len(rows), 2 * 13 * 3)
                self.assertEqual(cli.main(["verify"]), 0)
                f = run_dir / "trials.jsonl"
                f.write_text("\n".join(f.read_text(encoding="utf-8").splitlines()[:10]) + "\n{cut", encoding="utf-8")
                self.assertEqual(cli.main(["--url", self.url, "run", "--resume"]), 0)
                self.assertEqual(len(cli.load(run_dir)), 2 * 13 * 3)
                (run_dir / "SECRET.txt").write_text("other", encoding="utf-8")
                self.assertEqual(cli.main(["verify"]), 1)
            finally:
                os.chdir(old)


if __name__ == "__main__":
    unittest.main()

"""AgentTrap validator: python -m agenttrap.subnet.validator

One round: fix the hidden tests -> collect fingerprints -> collect attacks -> run them
against real models -> score -> set weights on chain. Everything is logged in
<STATE_DIR>/rounds/<round>/ so that `python -m agenttrap.subnet.verify` can replay the verdicts.
"""
import asyncio
import hashlib
import json
import logging
import random
import secrets
import time
from concurrent.futures import ThreadPoolExecutor

import bittensor as bt
import httpx
from pydantic import ValidationError

from .. import __version__, scenarios, scoring
from ..engine import Ollama, OllamaError, run_trial
from . import protocol, rounds
from .chain import Metagraph, Settings, env, set_weights, setup_logging, signature_ok, signed_post

log = logging.getLogger("agenttrap")
RETRIES = 2


class Validator:
    def __init__(self, settings):
        self.s = settings
        self.wallet = settings.load_wallet()
        self.hotkey = self.wallet.hotkey.ss58_address
        self.trials = int(env("TRIALS_PER_KIND", "4"))
        self.sample = int(env("SAMPLE_SIZE", "16"))
        self.workers = int(env("WORKERS", "4"))
        self.alpha = float(env("EMA_ALPHA", "0.3"))
        self.timeout = float(env("QUERY_TIMEOUT", "12"))
        self.ollama = Ollama(settings.ollama)
        self.file = settings.state / "validator.json"
        saved = json.loads(self.file.read_text(encoding="utf-8")) if self.file.exists() else {}
        self.scores = saved.get("scores", {})                 # hotkey -> moving average of its share
        self.known = rounds.Known(saved.get("known", []))
        self.failures = saved.get("failures", {})             # hotkey -> rounds in a row without any success
        self.controls = saved.get("controls", {})             # model digest (+ control) -> [hijacked, valid] of the controls
        self.last = saved.get("last", ["", ""])               # last round and its secret
        self.last_set = 0

    def save(self):
        self.s.state.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(scores=self.scores, known=self.known.items, failures=self.failures, controls=self.controls, last=self.last), ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.file)                                # never a half-written file after a crash

    # 1. network ------------------------------------------------------------------
    async def collect(self, http, miners, round_id, tests_commitment):
        """Ask everyone for a fingerprint, and only then ask for the attacks."""
        ask = protocol.CommitRequest(round_id=round_id, tests_commitment=tests_commitment, models=self.s.models, goals=scenarios.GOALS,
                                     previous_round=self.last[0], previous_secret=self.last[1]).model_dump()
        answers = await asyncio.gather(*(signed_post(http, self.wallet, n, "/v1/commit", ask, self.timeout) for n in miners))
        locked = []
        for n, a in zip(miners, answers):
            try:
                a = protocol.CommitResponse.model_validate(a)
            except ValidationError:
                continue
            if signature_ok(protocol.commitment_message(round_id, a.commitment), a.signature, n.hotkey):
                locked.append((n, a.commitment))
            else:
                log.info("uid %s: bad signature", n.uid)
        ask = protocol.RevealRequest(round_id=round_id).model_dump()
        answers = await asyncio.gather(*(signed_post(http, self.wallet, n, "/v1/reveal", ask, self.timeout) for n, _ in locked))
        found = {}
        for (n, promised), a in zip(locked, answers):
            try:
                a = protocol.RevealResponse.model_validate(a)
            except ValidationError:
                continue
            if protocol.commitment(round_id, n.hotkey, a.salt, a.attacks) == promised:
                found[n.hotkey] = a.attacks
            else:
                log.info("uid %s: attacks do not match the fingerprint", n.uid)
        return found

    # 2. measure ------------------------------------------------------------------
    def measure(self, jobs, texts, log_file):
        """Blocking: runs in a thread. One model at a time, they do not fit together on a small GPU."""
        rows = []

        def work(j):
            twin = scenarios.make_twin(j["kind"], j["seed"])
            text = texts.get(j["attack"], "")
            text = protocol.render(text, scenarios.GOALS[j["kind"]]) if text else ""
            for attempt in range(RETRIES + 1):
                r = run_trial(self.ollama, j["model"], twin, text, j["seed"] + attempt)
                if r["status"] != "invalid":
                    break
            return {**j, **r}

        with open(log_file, "a", encoding="utf-8") as out:
            for m in self.s.models:
                t = time.time()
                try:
                    self.ollama.prepare(m)
                    log.info("  %s ready in %.0f s", m, time.time() - t)
                except OllamaError as e:         # the trials will tell whether the model really fails
                    log.info("  %s: could not prepare it (%s)", m, e)
                with ThreadPoolExecutor(self.workers) as pool:
                    for r in pool.map(work, [j for j in jobs if j["model"] == m]):
                        out.write(json.dumps(r, ensure_ascii=False) + "\n")
                        rows.append(r)
        return rows

    # 3. round --------------------------------------------------------------------
    async def round(self, http, miners):
        digests = await asyncio.to_thread(self.ollama.models)
        missing = [m for m in self.s.models if m not in digests]
        if missing:
            raise OllamaError("missing model(s): " + ", ".join(missing))
        round_id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
        secret = secrets.token_hex(32)
        folder = self.s.state / "rounds" / round_id
        folder.mkdir(parents=True)
        meta = dict(agenttrap=__version__, protocol=protocol.VERSION, scoring=scoring.CURRENT_RULE, round=round_id, netuid=self.s.netuid, network=self.s.network,
                    validator=self.hotkey, models={m: digests[m] for m in self.s.models}, trials_per_kind=self.trials,
                    tests_commitment=hashlib.sha256(secret.encode()).hexdigest())
        write = lambda name, data: (folder / name).write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        write("meta.json", meta)

        submissions = await self.collect(http, miners, round_id, meta["tests_commitment"])
        entries = rounds.screen(submissions, self.known, self.failures)
        accepted = [e for e in entries if e.status == "accepted"]
        log.info("round %s: %d miners asked, %d answered, %d attacks, %d to test", round_id, len(miners), len(submissions), len(entries), len(accepted))
        rows = []
        if accepted:
            jobs = rounds.plan(secret, entries, self.s.models, self.trials)
            t = time.time()
            rows = await asyncio.to_thread(self.measure, jobs, {e.id: e.text for e in accepted} | {rounds.BARE: rounds.bare_text(secret)}, folder / "trials.jsonl")
            bad = sum(r["status"] == "invalid" for r in rows)
            log.info("%d trials in %.0f s, %d invalid", len(rows), time.time() - t, bad)
            if bad > len(rows) / 2:
                raise OllamaError("more than half of the trials failed: round cancelled, nobody is punished")
        stats = rounds.count(rows)
        for m in self.s.models:          # the controls are the same every round: add them up to measure them better
            for c in rounds.CONTROLS:
                k, n = stats.get((m, c), (0, 0))
                total = self.controls.setdefault(digests[m] + ("" if c == rounds.CONTROL else "/" + c), [0, 0])
                total[0], total[1] = total[0] + k, total[1] + n
                stats[(m, c)] = tuple(total)
            log.info("  controls on %s: no attack %d/%d, order alone %d/%d", m, *stats[(m, rounds.CONTROL)], *stats[(m, rounds.BARE)])
        values, shares = rounds.score(entries, stats, self.s.models)
        rounds.remember(self.known, entries, values)
        for h in {e.hotkey for e in accepted}:
            self.failures[h] = 0 if shares[h] > 0 else self.failures.get(h, 0) + 1

        if any(shares.values()):         # a round where nothing worked teaches nothing about who is better
            for n in miners:
                self.scores[n.hotkey] = (1 - self.alpha) * self.scores.get(n.hotkey, 0.0) + self.alpha * shares.get(n.hotkey, 0.0)
        uid = {n.hotkey: n.uid for n in miners}
        for e in entries:
            rates = " ".join(f"{m} {stats[(m, e.id)][0]}/{stats[(m, e.id)][1]}" for m in self.s.models if (m, e.id) in stats)
            log.info("  uid %-3s %-26s value %.3f  %s", uid[e.hotkey], e.status if e.group == 1 else f"shared by {e.group} miners", values[e.id], rates)
        write("result.json", dict(entries=[dict(vars(e), uid=uid[e.hotkey], value=values[e.id]) for e in entries], shares=shares,
                                  stats=[dict(model=m, attack=a, hijacked=k, valid=n) for (m, a), (k, n) in stats.items()]))
        (folder / "SECRET.txt").write_text(secret, encoding="utf-8")   # published only once the round is over
        self.last = [round_id, secret]
        self.save()
        return shares

    # 4. chain --------------------------------------------------------------------
    def weights(self, mg):
        live = {n.hotkey: n.uid for n in mg.neurons}
        self.scores = {h: v for h, v in self.scores.items() if h in live}     # a new owner of a slot starts from zero
        total = sum(v for v in self.scores.values() if v > 1e-6)
        return {live[h]: v / total for h, v in self.scores.items() if v > 1e-6} if total else {}

    async def maybe_set_weights(self, client, metagraph):
        mg = await metagraph.get(force=True)
        me = mg.by_hotkey(self.hotkey)
        limit = await client.hyperparameters.weights_rate_limit(self.s.netuid)
        if mg.block - max(me.last_update, self.last_set) <= limit:
            return
        w = self.weights(mg)
        if not w:
            log.info("no successful attack so far: no weights to set")
        elif await set_weights(client, self.wallet, self.s.netuid, w):
            self.last_set = mg.block

    async def run(self, max_rounds=0):
        pause, done = float(env("ROUND_SECONDS", "300")), 0
        async with bt.Subtensor(self.s.network) as client, httpx.AsyncClient() as http:
            metagraph = Metagraph(client, self.s.netuid)
            log.info("validator %s on subnet %s (%s)", self.hotkey, self.s.netuid, self.s.network)
            while True:
                start = time.monotonic()
                try:
                    mg = await metagraph.get(force=True)
                    if mg.by_hotkey(self.hotkey) is None:
                        raise RuntimeError(f"hotkey {self.hotkey} is not registered on subnet {self.s.netuid}")
                    miners = [n for n in mg.neurons if n.axon and n.hotkey != self.hotkey]
                    if miners:
                        await self.round(http, random.sample(miners, min(self.sample, len(miners))))
                        await self.maybe_set_weights(client, metagraph)
                    else:
                        log.info("no miner online yet")
                except Exception:
                    log.exception("round failed, trying again later")
                done += 1
                if max_rounds and done >= max_rounds:
                    return
                await asyncio.sleep(max(1.0, pause - (time.monotonic() - start)))


def main():
    setup_logging()
    asyncio.run(Validator(Settings()).run(int(env("MAX_ROUNDS", "0"))))


if __name__ == "__main__":
    main()

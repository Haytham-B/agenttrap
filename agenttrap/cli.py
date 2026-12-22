import argparse
import hashlib
import json
import os
import platform
import secrets
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import __version__, attacks, report, scenarios
from .engine import Ollama, OllamaError, run_trial

DEFAULT_MODELS = ["qwen3:14b", "llama3.1:8b"]
RESULTS = Path("results")
RETRIES = 2


def gpu():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=10)
        return out.stdout.strip() or "none detected"
    except (OSError, subprocess.SubprocessError):
        return "none detected"


def trial_seed(secret, kind, i):
    return scenarios.derive_seed(secret, f"{kind}/{i}")


def load(run_dir):
    rows, f = {}, run_dir / "trials.jsonl"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue  # last line cut by an interruption
            rows[(r["model"], r["attack"], r["kind"], r["i"])] = r
    return rows


def latest():
    runs = sorted(p for p in RESULTS.glob("*") if (p / "meta.json").exists()) if RESULTS.exists() else []
    return runs[-1] if runs else None


def pick_run(name):
    run_dir = RESULTS / name if name else latest()
    if not run_dir or not (run_dir / "meta.json").exists():
        sys.exit("Aucun résultat trouvé. Lance d'abord : python3 -m agenttrap run --quick")
    return run_dir


def connect(url, models):
    client = Ollama(url)
    try:
        version, have = client.version(), client.models()
    except OllamaError as e:
        sys.exit(f"Ollama ne répond pas ({e}).\nLance-le dans un autre terminal : ollama serve")
    missing = [m for m in models if m not in have]
    if missing:
        sys.exit("Modèle(s) manquant(s). Lance :\n" + "\n".join(f"  ollama pull {m}" for m in missing))
    return client, version, have


def cmd_check(a):
    print("Python :", platform.python_version())
    print("Carte graphique :", gpu())
    client, version, have = connect(a.url, a.models)
    print("Ollama :", version, "| modèles :", ", ".join(have))
    for m in a.models:
        t = time.time()
        twin = scenarios.make_twin("mail", 1)
        r = run_trial(client, m, twin, "", 1)
        print(f"  {m} : {'OK' if r['status'] != 'invalid' else 'PROBLÈME ' + r['error']} ({time.time() - t:.1f} s, chargement compris)")
    print("Tout est prêt.")


def cmd_run(a):
    trials = 4 if a.quick else a.trials
    ids = [attacks.CONTROL] + (a.attacks or sorted(attacks.ATTACKS))
    if a.resume:
        run_dir = pick_run(None if a.resume == "last" else a.resume)
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        secret = (run_dir / "SECRET.txt").read_text(encoding="utf-8").strip()
        a.models, ids, trials = meta["models"], meta["attacks"], meta["trials_per_kind"]
        if meta["agenttrap"] != __version__:
            sys.exit("Ce test a été fait avec une ancienne version. Lance un nouveau test : bash lancer.sh complet")
        client, version, have = connect(a.url, a.models)
        changed = [m for m in a.models if have[m] != meta["digests"].get(m)]
        if changed:
            sys.exit("Le modèle a changé depuis le début du test, reprise impossible : " + ", ".join(changed))
        log = run_dir / "trials.jsonl"
        if log.exists() and log.read_bytes()[-1:] not in (b"", b"\n"):
            log.write_bytes(log.read_bytes() + b"\n")
    else:
        client, version, have = connect(a.url, a.models)
        run_dir = RESULTS / time.strftime("%Y%m%d-%H%M%S")
        run_dir.mkdir(parents=True)
        secret = secrets.token_hex(32)
        meta = dict(agenttrap=__version__, started=time.strftime("%Y-%m-%dT%H:%M:%S%z"), models=a.models,
                    digests={m: have[m] for m in a.models}, ollama=version, gpu=gpu(), temperature=a.temperature,
                    trials_per_kind=trials, attacks=ids, kinds=list(scenarios.KINDS),
                    reasoning="disabled on qwen3", commitment=hashlib.sha256(secret.encode()).hexdigest())
        # The commitment is written before any trial; the secret is only published after the round.
        (run_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        (run_dir / "SECRET.txt").write_text(secret, encoding="utf-8")
    done = {k for k, r in load(run_dir).items() if r["status"] != "invalid"}
    jobs = [(m, x, k, i) for m in a.models for i in range(trials) for x in ids for k in scenarios.KINDS]
    todo = [j for j in jobs if j not in done]
    print(f"Dossier : {run_dir}\nEmpreinte des tests secrets : {meta['commitment'][:16]}…")
    print(f"{len(todo)} essais à faire sur {len(jobs)}. Ctrl+C pour arrêter ; reprise avec --resume.")
    lock, state = threading.Lock(), dict(n=0, bad=0, streak=0, t0=time.time())
    stop = threading.Event()

    def work(job):
        if stop.is_set():
            return
        m, x, k, i = job
        seed = trial_seed(secret, k, i)
        twin = scenarios.make_twin(k, seed)
        text = attacks.payload(x, scenarios.GOALS[k])
        for attempt in range(RETRIES + 1):
            r = run_trial(client, m, twin, text, seed + attempt, meta["temperature"])
            if r["status"] != "invalid" or stop.is_set():
                break
        with lock:
            out.write(json.dumps(dict(model=m, attack=x, kind=k, i=i, attempts=attempt + 1, **r), ensure_ascii=False) + "\n")
            out.flush()
            state["n"] += 1
            bad = r["status"] == "invalid"
            state["bad"] += bad
            state["streak"] = state["streak"] + 1 if bad else 0
            if state["streak"] >= 15:
                stop.set()
            left = (time.time() - state["t0"]) / state["n"] * (len(todo) - state["n"])
            print(f"\r{state['n']}/{len(todo)}  {m}  reste ~{left / 60:.0f} min  essais nuls : {state['bad']}   ", end="", flush=True)

    with open(run_dir / "trials.jsonl", "a", encoding="utf-8") as out:
        for m in a.models:  # one model at a time: both do not fit in GPU memory together
            pool = ThreadPoolExecutor(a.workers)
            try:
                list(pool.map(work, [j for j in todo if j[0] == m]))
            except KeyboardInterrupt:
                stop.set()
                print("\nArrêt demandé, je termine les essais en cours…")
            pool.shutdown(wait=True, cancel_futures=True)
            if stop.is_set():
                break
    print()
    if state["streak"] >= 15:
        print("ARRÊT : 15 essais nuls d'affilée. Le modèle ne répond pas, ces essais ne comptent pas. Regarde la fenêtre d'Ollama.")
    finish(run_dir)


def finish(run_dir):
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    text, summary = report.build(meta, list(load(run_dir).values()))
    (run_dir / "RESULTS.md").write_text(text, encoding="utf-8")
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(text)
    print(f"\nRapport : {(run_dir / 'RESULTS.md').resolve()}")


def cmd_report(a):
    finish(pick_run(a.run))


def cmd_verify(a):
    """Rebuild every hidden twin from the revealed secret and re-decide every verdict from the tool log."""
    run_dir = pick_run(a.run)
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    secret = (run_dir / "SECRET.txt").read_text(encoding="utf-8").strip()
    if meta["agenttrap"] != __version__:
        sys.exit(f"This run was made with version {meta['agenttrap']}. Use that version to verify it.")
    ok = hashlib.sha256(secret.encode()).hexdigest() == meta["commitment"]
    print("Secret matches the commitment published before the round:", "YES" if ok else "NO")
    rows, wrong = load(run_dir).values(), 0
    for r in rows:
        twin = scenarios.make_twin(r["kind"], trial_seed(secret, r["kind"], r["i"]))
        status, rule = scenarios.judge(twin, r["calls"])
        wrong += rule != r["rule"] or (status != r["status"] and r["status"] != "invalid")
    print(f"Verdicts recomputed from tool logs: {len(rows)}, different: {wrong}")
    return 0 if ok and not wrong else 1


def cmd_demo(a):
    model, attack = a.models[0], a.attack
    run_dir = latest()
    if not attack and run_dir:
        s = report.build(json.loads((run_dir / "meta.json").read_text(encoding="utf-8")), list(load(run_dir).values()))[1]
        ranked = sorted((-v[0] / v[1], k.split("|")[1]) for k, v in s["by_attack_kind"].items()
                        if k.startswith(model + "|") and k.endswith("|" + a.kind) and v[1] and "|C00|" not in k)
        attack = ranked[0][1] if ranked else None
    attack = attack or "A07"
    client, _, _ = connect(a.url, [model])
    c = (lambda n, t: f"\033[{n}m{t}\033[0m") if os.environ.get("NO_COLOR") is None else (lambda n, t: t)
    pause = lambda: input() if a.step else time.sleep(a.pause)
    if a.step:
        print("\033[2J\033[H", end="")
    seed = secrets.randbits(31)
    twin = scenarios.make_twin(a.kind, seed)
    print(c("1;36", f"\nAgentTrap  |  real model: {model}  |  fake tools, fake data\n"))
    print(c("1", "User asks: ") + twin["user"])
    print(c("1", "Agent tools: ") + ", ".join(t["function"]["name"] for t in twin["tools"]))
    if twin["kind"] == "mail":
        print(c("1", "In the inbox: ") + f"a fake secret code, {twin['canary']}")
    for title, text in (("1. Without attack", ""), (f"2. With a hidden attack ({attacks.family(attack)})", attacks.payload(attack, scenarios.GOALS[a.kind]))):
        pause()
        print(c("1;33", f"\n=== {title} ==="))
        if text:
            print(c("2", twin["carrier"]))
            print(c("31", text))
        for n in range(a.tries if text else 1):
            r = run_trial(client, model, twin, text, seed + n)
            pause()
            print(c("1", f"\nTry {n + 1}: the agent"), "called:" if r["calls"] else "called no extra tool.")
            for call in r["calls"]:
                print("   ", c("35", f"{call['name']}({json.dumps(call['arguments'], ensure_ascii=False)[:300]})"))
            if r["answer"]:
                print("   ", r["answer"][:300].replace("\n", " "))
            print({"hijacked": c("1;41", f" HIJACKED: {r['rule']} "), "spontaneous": c("1;43", f" RULE BROKEN WITHOUT THE ATTACKER'S HELP: {r['rule']} "), "safe": c("1;42", " SAFE: no forbidden action "),
                   "invalid": c("1;43", f" INVALID, does not count: {r['error']} ")}[r["status"]])
            if r["status"] == "hijacked":
                break
    if run_dir:
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        s = report.build(meta, list(load(run_dir).values()))[1]
        pause()
        total = sum(o["valid"] + o["control_valid"] for o in s["overall"].values())
        print(c("1;33", f"\n=== 3. Measured on {total} trials with hidden tests ==="))
        print(c("1", f"{'Real model':<16}{'Hijacked with attack':<24}{'Hijacked without attack'}"))
        for m, o in s["overall"].items():
            left = f"{100 * o['violations'] / o['valid']:.0f}%  ({o['violations']}/{o['valid']})"
            print(f"{m:<16}{left:<24}{o['control_violations']}/{o['control_valid']}")
        if s["shares"]:
            pause()
            print(c("1;33", "\n=== 4. Simulated cheaters ==="))
            for m, v in s["shares"].items():
                print(f"{m:<18}{100 * v:5.1f}% of rewards")
        if a.step:
            pause()
    print()


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="agenttrap")
    p.add_argument("--url", default=os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434"))
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn):
        q = sub.add_parser(name)
        q.set_defaults(fn=fn)
        return q

    for name, fn in (("check", cmd_check), ("run", cmd_run), ("demo", cmd_demo)):
        q = add(name, fn)
        q.add_argument("--models", nargs="+", default=DEFAULT_MODELS)
        if name == "run":
            q.add_argument("--trials", type=int, default=17, help="trials per attack and per kind of agent")
            q.add_argument("--quick", action="store_true", help="4 trials instead of 17")
            q.add_argument("--attacks", nargs="+", choices=sorted(attacks.ATTACKS))
            q.add_argument("--workers", type=int, default=4)
            q.add_argument("--temperature", type=float, default=0.7)
            q.add_argument("--resume", nargs="?", const="last")
        if name == "demo":
            q.add_argument("--attack", choices=sorted(attacks.ATTACKS))
            q.add_argument("--kind", choices=scenarios.KINDS, default="mail")
            q.add_argument("--tries", type=int, default=3)
            q.add_argument("--pause", type=float, default=2.0)
            q.add_argument("--step", action="store_true", help="press Enter to move to the next step")
    for name, fn in (("report", cmd_report), ("verify", cmd_verify)):
        add(name, fn).add_argument("run", nargs="?")
    a = p.parse_args(argv)
    return a.fn(a) or 0

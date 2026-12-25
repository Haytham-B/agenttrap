#!/usr/bin/env bash
# AgentTrap sur le testnet Bittensor. Usage : bash testnet.sh [installer|solde|creer|mineurs|validateur|etat|verifier|preuves|stop]
cd "$(dirname "$0")" || exit 1
export PATH="$PATH:/usr/lib/wsl/lib"
export BT_NETWORK="${BT_NETWORK:-test}"
ENV_FILE=".env.$BT_NETWORK"
PY=.venv-subnet/bin/python
OWNER_WALLET="${OWNER_WALLET:-agenttrap_owner}"
OWNER_HOTKEY="${OWNER_HOTKEY:-validator}"

need() { [ -x "$PY" ] || { echo "Lance d'abord : bash testnet.sh installer"; exit 1; }; }
subnet() { need; [ -f "$ENV_FILE" ] || { echo "Lance d'abord : bash testnet.sh creer"; exit 1; }; set -a; . "./$ENV_FILE"; set +a; }

case "${1:-aide}" in
  installer)
    python3 -m venv .venv-subnet || { echo "Lance : sudo apt-get update && sudo apt-get install -y python3-venv, puis recommence."; exit 1; }
    .venv-subnet/bin/pip install -q -U pip && .venv-subnet/bin/pip install -q -r requirements-subnet.txt || exit 1
    $PY -m unittest 2>&1 | tail -3 ;;
  solde)
    need; .venv-subnet/bin/btcli query balance --wallet "$OWNER_WALLET" -n "$BT_NETWORK" ;;
  creer)
    need; BT_WALLET="$OWNER_WALLET" BT_WALLET_HOTKEY="$OWNER_HOTKEY" $PY -m agenttrap.subnet.deploy ;;
  mineurs)
    subnet; mkdir -p .state; pkill -f "agenttrap.subnet.miner" 2>/dev/null; sleep 1
    i=0
    # 2 honest miners, a copier of public attacks, a spammer, and a second account of miner 2
    for m in "llm examples/attacks_a.json" "file examples/attacks_b.json" "public -" "spam -" "file examples/attacks_b.json"; do
      i=$((i + 1)); set -- $m
      STRATEGY=$1 ATTACKS_FILE=$2 WRITER_SECONDS=300 BT_WALLET="$MINER_WALLET" BT_WALLET_HOTKEY="m$i" PORT=$((8090 + i)) \
        nohup $PY -m agenttrap.subnet.miner > ".state/mineur$i.log" 2>&1 &
    done
    # A miner answers only once its address is final on chain. Wait for all of them, 2 minutes at most.
    for _ in $(seq 60); do [ "$(cat .state/mineur*.log | grep -c ' ready on ')" -ge "$i" ] && break; sleep 2; done
    tail -qn 1 .state/mineur*.log ;;
  validateur)
    subnet
    ollama list >/dev/null 2>&1 || { echo "Démarrage d'Ollama…"; OLLAMA_NUM_PARALLEL=4 nohup ollama serve > ollama.log 2>&1 & sleep 5; }
    BT_WALLET="$OWNER_WALLET" BT_WALLET_HOTKEY="$OWNER_HOTKEY" exec $PY -m agenttrap.subnet.validator ;;
  etat)
    subnet; $PY -m agenttrap.subnet.status ;;
  verifier)
    need; $PY -m agenttrap.subnet.verify ;;
  preuves)
    need; out="$(ls -t /mnt/c/Users/*/Downloads/lancer-agenttrap*.sh 2>/dev/null | head -1)"
    [ -n "$out" ] && out="$(dirname "$out")" || out="$HOME"; out="$out/agenttrap-preuves.zip"
    # finished rounds only: SECRET.txt appears when a round is over. No wallet file is read.
    rm -f "$out"; $PY - "$out" <<'PYEND'
import sys, zipfile
from pathlib import Path
done = sorted(p.parent for p in Path(".state/rounds").glob("*/SECRET.txt"))
with zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED) as z:
    for f in [f for d in done for f in sorted(d.iterdir())] + [p for p in (Path("validateur.log"),) if p.exists()]:
        z.write(f)
print(f"{len(done)} tours enregistrés dans {sys.argv[1]}")
PYEND
    ;;
  stop)
    pkill -f "agenttrap.subnet.miner"; echo "Mineurs arrêtés. Le validateur s'arrête avec Ctrl+C." ;;
  *) echo "Usage : bash testnet.sh [installer|solde|creer|mineurs|validateur|etat|verifier|preuves|stop]"; exit 1 ;;
esac

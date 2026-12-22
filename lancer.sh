#!/usr/bin/env bash
# Lance les tests AgentTrap sur la carte graphique. Usage : bash lancer.sh [rapide|complet|demo]
cd "$(dirname "$0")" || exit 1
export PATH="$PATH:/usr/lib/wsl/lib"
MODE="${1:-rapide}"
MODELS="qwen3:14b llama3.1:8b"

command -v python3 >/dev/null || { echo "Python manque. Lance : sudo apt-get update && sudo apt-get install -y python3"; exit 1; }
if ! command -v ollama >/dev/null; then
  echo "Ollama manque. Lance ces deux lignes, puis relance ce script :"
  echo "  sudo apt-get update && sudo apt-get install -y curl zstd"
  echo "  curl -fsSL https://ollama.com/install.sh | sh"
  exit 1
fi
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null || echo "ATTENTION : carte NVIDIA non visible, les tests seraient très lents."

alive() { ollama list >/dev/null 2>&1; }
if ! alive; then
  echo "Démarrage d'Ollama…"
  OLLAMA_NUM_PARALLEL=4 nohup ollama serve > ollama.log 2>&1 &
  for _ in $(seq 30); do alive && break; sleep 1; done
  alive || { echo "Ollama n'a pas démarré. Regarde ollama.log"; exit 1; }
fi
for m in $MODELS; do
  ollama list | awk '{print $1}' | grep -qx "$m" || ollama pull "$m" || exit 1
done

case "$MODE" in
  rapide)  python3 -m agenttrap check && python3 -m agenttrap run --quick ;;
  complet) python3 -m agenttrap check && python3 -m agenttrap run ;;
  reprise) python3 -m agenttrap run --resume ;;
  demo)    python3 -m agenttrap demo --step --attack A06 ;;
  *) echo "Usage : bash lancer.sh [rapide|complet|reprise|demo]"; exit 1 ;;
esac

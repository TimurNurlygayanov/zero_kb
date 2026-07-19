#!/usr/bin/env bash
# ZeroKB setup for macOS (Apple Silicon).
# Installs/verifies Ollama with telemetry disabled and localhost-only binding,
# pulls the models, creates a venv, installs zerokb, runs a smoke test.
set -euo pipefail

cd "$(dirname "$0")/.."

EXTRACTOR_MODEL="${EXTRACTOR_MODEL:-qwen3-coder:30b}"
JUDGE_MODEL="${JUDGE_MODEL:-qwen3.6:27b}"
EMBED_MODEL="${EMBED_MODEL:-nomic-embed-text}"

echo "== ZeroKB setup =="

# --- 1. Ollama ---------------------------------------------------------------
if ! command -v ollama >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    echo "-- installing Ollama via Homebrew"
    brew install ollama
  else
    echo "ERROR: Ollama not found and Homebrew not available."
    echo "Install Ollama from https://ollama.com/download and re-run."
    exit 1
  fi
fi
echo "-- ollama: $(ollama --version 2>/dev/null || echo found)"

# --- 2. Privacy hardening ----------------------------------------------------
# No telemetry, localhost only. Written to a launchd-independent env file that
# we source before starting the server, and appended to the user's shell rc.
PRIVACY_VARS=(
  "export OLLAMA_ANALYTICS=false"
  "export OLLAMA_NO_TELEMETRY=1"
  "export OLLAMA_HOST=127.0.0.1:11434"
  "export OLLAMA_ORIGINS=http://127.0.0.1:*"
)
RC="${HOME}/.zshrc"
for line in "${PRIVACY_VARS[@]}"; do
  eval "$line"
  grep -qF "$line" "$RC" 2>/dev/null || echo "$line" >> "$RC"
done
echo "-- privacy env set (telemetry off, localhost only), persisted to ~/.zshrc"

# --- 3. Start server if not running -----------------------------------------
if ! curl -sf http://127.0.0.1:11434/api/version >/dev/null; then
  echo "-- starting ollama serve (background)"
  nohup ollama serve >/tmp/ollama.log 2>&1 &
  for i in $(seq 1 30); do
    curl -sf http://127.0.0.1:11434/api/version >/dev/null && break
    sleep 1
  done
fi
curl -sf http://127.0.0.1:11434/api/version >/dev/null \
  || { echo "ERROR: ollama server did not start"; exit 1; }
echo "-- ollama server is up"

# verify it listens on loopback only
if command -v lsof >/dev/null 2>&1; then
  NON_LOCAL=$(lsof -iTCP:11434 -sTCP:LISTEN -P -n 2>/dev/null | awk 'NR>1 {print $9}' | grep -v '127.0.0.1' | grep -v '\[::1\]' || true)
  if [ -n "$NON_LOCAL" ]; then
    echo "WARNING: ollama listens on non-loopback address: $NON_LOCAL"
    echo "         restart your shell so OLLAMA_HOST=127.0.0.1 applies, then re-run."
  else
    echo "-- verified: listening on loopback only"
  fi
fi

# --- 4. Models ---------------------------------------------------------------
for m in "$EXTRACTOR_MODEL" "$JUDGE_MODEL" "$EMBED_MODEL"; do
  if ollama list | awk '{print $1}' | grep -qx "$m"; then
    echo "-- model present: $m"
  else
    echo "-- pulling $m (this can take a while)"
    if ! ollama pull "$m"; then
      echo "WARNING: could not pull '$m'. The tag may have changed —"
      echo "         check https://ollama.com/library and set it in project.yaml."
    fi
  fi
done

# --- 5. Python venv + install ------------------------------------------------
PY="${PYTHON:-python3}"
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)'; then
  echo "ERROR: Python 3.11+ required (found: $("$PY" -V))"; exit 1
fi
[ -d .venv ] || "$PY" -m venv .venv
. .venv/bin/activate
pip install --quiet --upgrade pip
pip install --quiet -e ".[dev]"
echo "-- zerokb installed in .venv"

# --- 6. Smoke test: one structured call --------------------------------------
python - <<'EOF'
from zerokb.config import load_config
from zerokb.llm.client import OllamaClient
from pydantic import BaseModel

class Ping(BaseModel):
    answer: str

cfg = load_config()
client = OllamaClient(cfg.models)
client.wait_healthy(attempts=5)
try:
    out = client.extract("extractor", "You answer questions.", "Say hello. One word.", Ping)
    print(f"-- smoke test OK, model answered: {out.answer!r}")
except Exception as e:
    print(f"WARNING: smoke test failed ({e}). Check model tags in project.yaml.")
EOF

mkdir -p workspace/repos workspace/docs
echo
echo "== Done. Next steps =="
echo "  1. cp config.example.yaml project.yaml   (edit if needed)"
echo "  2. put service clones in workspace/repos/, docs in workspace/docs/"
echo "  3. source .venv/bin/activate"
echo "  4. zerokb map && zerokb run"
echo "  5. zerokb serve  ->  http://127.0.0.1:8642"

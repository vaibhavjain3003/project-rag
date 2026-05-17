#!/bin/bash
# Start API server, Celery worker, and Cloudflare tunnel in a tmux session.
# Usage: ./scripts/serve.sh [--tunnel]
#
# Pane layout:
#   [0] api     — uvicorn
#   [1] worker  — celery
#   [2] tunnel  — cloudflared (only if --tunnel flag passed)

set -e

SESSION="rag"
DIR="$(cd "$(dirname "$0")/.." && pwd)"
TUNNEL="${1:-}"

# Kill existing session if any
tmux kill-session -t "$SESSION" 2>/dev/null || true

# Create new session, start in project root
tmux new-session -d -s "$SESSION" -c "$DIR" -x 220 -y 50

# Pane 0 — API server
tmux rename-window -t "$SESSION:0" "api"
tmux send-keys -t "$SESSION:0" "source .venv/bin/activate && uvicorn src.main:app --host 0.0.0.0 --port 8000" Enter

# Pane 1 — Celery worker (split horizontally)
tmux split-window -t "$SESSION:0" -v -c "$DIR"
tmux send-keys -t "$SESSION:0.1" "source .venv/bin/activate && celery -A src.celery_app worker --pool=solo --queues=ingestion --loglevel=info" Enter

if [ "$TUNNEL" = "--tunnel" ]; then
  # Pane 2 — Cloudflare tunnel (split again)
  tmux split-window -t "$SESSION:0" -v -c "$DIR"
  tmux send-keys -t "$SESSION:0.2" "cloudflared tunnel --url http://localhost:8000 2>&1 | tee /tmp/cloudflare.log" Enter
  echo ""
  echo "Tunnel URL will appear in pane 2 in ~5 seconds."
  echo "Or: grep -o 'https://.*trycloudflare.com' /tmp/cloudflare.log"
fi

# Even pane heights
tmux select-layout -t "$SESSION" even-vertical

# Attach
tmux attach-session -t "$SESSION"

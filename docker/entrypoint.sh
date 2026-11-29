#!/bin/sh
# Entrypoint for both services in the compose stack.
#   web  -> Flask/gunicorn controller (default)
#   sim  -> stand-alone PDU/host simulator
set -eu

role="${1:-web}"
shift 2>/dev/null || true

case "$role" in
  web)
    exec gunicorn \
      --bind "0.0.0.0:${PORT:-8000}" \
      --workers "${WEB_WORKERS:-1}" \
      --threads "${WEB_THREADS:-4}" \
      --timeout 30 \
      --access-logfile - \
      "powerdrill.app:app"
    ;;
  sim)
    exec gunicorn \
      --bind "0.0.0.0:${PORT:-8001}" \
      --workers "${SIM_WORKERS:-1}" \
      --threads "${SIM_THREADS:-4}" \
      --timeout 30 \
      --access-logfile - \
      "powerdrill.simulator:app"
    ;;
  *)
    echo "unknown role: $role (expected web|sim)" >&2
    exit 2
    ;;
esac

#!/usr/bin/env bash
# Start the API (127.0.0.1:8000) and the live translation service (127.0.0.1:8001) locally, and the Speech stub
# with them when .env points Azure Speech at this machine. Requires docker-compose services up.
set -euo pipefail
cd "$(dirname "$0")"

if grep -qsE '^(export +)?SPEECH_BACKEND=' .env; then
  echo "run-local: .env sets SPEECH_BACKEND, which the API no longer reads. For fixed transcripts set" >&2
  echo "  AZURE_SPEECH_ENDPOINT=http://127.0.0.1:5100 and AZURE_SPEECH_KEY=speech-stub (see .env.example)." >&2
fi

# The translation service checks the tickets the API signs, so both need the same key: without one in .env,
# each process would make its own.
if [ -z "${APP_JWT_SIGNING_KEY:-}" ] && ! grep -qsE '^(export +)?APP_JWT_SIGNING_KEY=.+' .env; then
  APP_JWT_SIGNING_KEY="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(48))')"
  export APP_JWT_SIGNING_KEY
  echo "run-local: no APP_JWT_SIGNING_KEY in .env, so the API and the translation service share one for this run." >&2
fi

api=(.venv/bin/python -m uvicorn transcribe_api.api.app:create_app --factory --host 127.0.0.1 --port 8000 "$@")
translation=(.venv/bin/python -m uvicorn transcribe_api.translation.app:create_app --factory --host 127.0.0.1 --port 8001)

stub_port="$(.venv/bin/python -c '
import socket
import sys
from urllib.parse import urlsplit

from transcribe_api.runtime.settings_recording import get_settings

endpoint = urlsplit(get_settings().AZURE_SPEECH_ENDPOINT or "")
if endpoint.hostname in ("127.0.0.1", "localhost") and endpoint.port:
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", endpoint.port)) == 0:
            print(f"run-local: port {endpoint.port} already answers, so no Speech stub is started.", file=sys.stderr)
        else:
            print(endpoint.port)
')"

pids=()
trap 'kill "${pids[@]}" 2>/dev/null || true' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [ -n "$stub_port" ]; then
  .venv/bin/python charts/transcribe-api/files/speech_stub.py --port "$stub_port" &
  pids+=($!)
fi
"${translation[@]}" &
pids+=($!)
"${api[@]}" &
api_pid=$!
pids+=("$api_pid")
wait "$api_pid"

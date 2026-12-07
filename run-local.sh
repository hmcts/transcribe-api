#!/usr/bin/env bash
# Start the API locally, and the Speech stub with it when .env points Azure Speech at this machine.
# Requires docker-compose services up.
set -euo pipefail
cd "$(dirname "$0")"

if grep -qsE '^(export +)?SPEECH_BACKEND=' .env; then
  echo "run-local: .env sets SPEECH_BACKEND, which the API no longer reads. For fixed transcripts set" >&2
  echo "  AZURE_SPEECH_ENDPOINT=http://127.0.0.1:5100 and AZURE_SPEECH_KEY=speech-stub (see .env.example)." >&2
fi

api=(.venv/bin/python -m uvicorn transcribe_api.api.app:create_app --factory --host 127.0.0.1 --port 8000 "$@")

stub_port="$(.venv/bin/python -c '
import socket
import sys
from urllib.parse import urlsplit

from transcribe_api.runtime.settings_recording import get_settings

settings = get_settings()
endpoint = urlsplit(settings.AZURE_SPEECH_ENDPOINT or "")
if endpoint.hostname in ("127.0.0.1", "localhost") and endpoint.port:
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", endpoint.port)) == 0:
            print(f"run-local: port {endpoint.port} already answers, so no Speech stub is started.", file=sys.stderr)
        else:
            print(endpoint.port)
elif endpoint.hostname not in (None, "127.0.0.1", "localhost", "::1") and settings.AZURE_STORAGE_CONNECTION_STRING:
    print(
        "run-local: .env points AZURE_SPEECH_ENDPOINT at an address that is not on this machine, with storage on\n"
        "  Azurite (AZURE_STORAGE_CONNECTION_STRING). Hearing recordings will not be transcribed: Azure Speech\n"
        "  fetches the audio itself and cannot reach Azurite. Dictation uploads are not affected (see the README).",
        file=sys.stderr,
    )
')"

if [ -z "$stub_port" ]; then
  exec "${api[@]}"
fi

.venv/bin/python charts/transcribe-api/files/speech_stub.py --port "$stub_port" &
stub_pid=$!
"${api[@]}" &
api_pid=$!
trap 'kill "$stub_pid" "$api_pid" 2>/dev/null || true' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
wait "$api_pid"

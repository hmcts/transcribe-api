""".env.example: a shell that loads the file reads the same values as the API."""

import json
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"
LOAD_THEN_RUN = 'set -a; . "$1"; exec "$2" -c "$3"'
PRINT_THE_ENVIRONMENT = "import json, os; print(json.dumps(dict(os.environ)))"


def test_a_shell_that_loads_the_file_reads_the_values_the_api_reads():
    """A shell ends an unquoted value at its first semicolon, and the storage connection string has four."""
    read_by_the_api = dotenv_values(ENV_EXAMPLE)

    loaded = subprocess.run(
        ["/bin/sh", "-c", LOAD_THEN_RUN, "sh", str(ENV_EXAMPLE), sys.executable, PRINT_THE_ENVIRONMENT],
        env={},
        capture_output=True,
        text=True,
        check=True,
    )
    read_by_the_shell = json.loads(loaded.stdout)

    assert {name: read_by_the_shell.get(name) for name in read_by_the_api} == read_by_the_api

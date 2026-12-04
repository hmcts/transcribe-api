"""docker-compose.yml: who can reach the local Postgres and Azurite."""

import re
from pathlib import Path

COMPOSE = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text()


def test_every_published_port_is_bound_to_this_machine():
    """Both services take well-known credentials."""
    published = re.findall(r'^\s+- "([^"\s]+:\d+)"$', COMPOSE, re.MULTILINE)

    assert len(published) == 2
    assert all(port.startswith("127.0.0.1:") for port in published)

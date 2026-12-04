"""docker-compose.yml: who can reach the local Postgres and Azurite, and where Azurite keeps its data."""

import re
from pathlib import Path

COMPOSE = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text()


def test_every_published_port_is_bound_to_this_machine():
    """Both services take well-known credentials."""
    published = re.findall(r'^\s+- "([^"\s]+:\d+)"$', COMPOSE, re.MULTILINE)

    assert len(published) == 2
    assert all(port.startswith("127.0.0.1:") for port in published)


def test_azurite_keeps_its_data_in_the_volume_it_mounts():
    """A command without --location leaves the volume empty, and a recreated container loses every blob."""
    assert re.search(r"^\s+command: azurite .*--location /data\b", COMPOSE, re.MULTILINE)
    assert re.search(r"^\s+- transcribe-azurite:/data$", COMPOSE, re.MULTILINE)

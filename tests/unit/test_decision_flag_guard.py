"""DIAAT-547, DIAAT-538, DIAAT-566 (D18, D33, D38, DA-4, DA-13), ``decision-21-parity-a11y-enable``: the guard that keeps
``decision_tab`` off, and the proof of how it holds.

A person switches the flag on, after ``docs/decision-tab-enablement.md`` (in the web repository) is done. Until then:

* it defaults to false in the settings model, in the flag layer and in every chart (nothing in a chart, a compose file, a
  workflow, a migration or a script sets it to true, and nothing sets ``HEARING_RETENTION_AGREED`` to true either);
* the Admin flag list shows it, with its description, off, and in effect only with ``hearing_workspace``;
* every route of ``routes_decision.py``, found by looping over the router and not from a list, is the same 404
  ``decision_tab_off`` with the flag off; and **every route except** ``/preview`` and ``/document`` is also that 404 when
  the flag is on and ``hearing_records`` does nothing, in a simulated production without ``HEARING_RETENTION_AGREED``
  (D38: nothing is stored in production on one flag alone);
* the status route of ``decision-5b`` (``POST /{hearing_id}/status``) is part of that loop and has its own walk below.

The per-route behaviour is tested where it is built (``test_decision_store``, ``test_decision_status`` and the others);
this file holds what must stay true whichever of them changes, and fails when a route is added that nobody classified.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from tests.unit import test_admin_flags as admin_flags
from tests.unit import test_decision_store as store
from tests.unit.admin_fixtures import JUDGE
from tests.unit.flag_helpers import flags_on
from tests.unit.test_decision_store import OCTET, make_hearing, put, rows
from transcribe_api.api import routes_decision
from transcribe_api.domain import feature_flags
from transcribe_api.runtime import settings_dictation

pytestmark = pytest.mark.real_jurisdictions

# The fixtures of the store's tests and of the flag admin's tests, shared by name (as test_decision_status does).
_fresh_layout_cache = store._fresh_layout_cache
admin_app = store.admin_app
as_admin = store.as_admin
as_et_judge = store.as_et_judge
et = store.et
judge = store.judge
judge_app = store.judge_app
stored = store.stored
template = store.template
world = admin_flags.world
cast = admin_flags.cast
flag = admin_flags.flag

REPO = Path(__file__).resolve().parents[2]

# The routes that store nothing: the preview and the Word file of a hearing with no stored decision
# (``/hearing/current``). They need ``decision_tab`` only. Every other route reads or writes a stored decision.
STATELESS = {("POST", "/api/decisions/preview"), ("POST", "/api/decisions/document")}

# What the loop fills a path parameter with.
PARAMETERS = {"hearing_id": None, "tag": "Jurisdiction", "number": "1", "quote_id": "q1"}


@pytest.fixture(autouse=True)
def _fresh_settings():
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    yield
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


def _set(monkeypatch, *, tab: bool, records: bool, environment: str = "test", retention: bool = False) -> None:
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", "true" if tab else "false")
    monkeypatch.setenv("HEARING_WORKSPACE", "true")
    monkeypatch.setenv("HEARING_RECORDS", "true" if records else "false")
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("HEARING_RETENTION_AGREED", "true" if retention else "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


def _routes() -> list[tuple[str, str]]:
    """Every (method, path) of ``routes_decision.router``, as mounted under ``/api``."""
    found = sorted((method, "/api" + route.path) for route in routes_decision.router.routes for method in route.methods)
    assert len(found) >= 13  # not vacuous: preview, document and the stored routes
    return found


def _url(path: str, hearing_id: UUID) -> str:
    def fill(match: re.Match) -> str:
        name = match.group(1)
        return str(hearing_id) if name == "hearing_id" else PARAMETERS[name]

    return re.sub(r"\{(\w+)\}", fill, path)


def _call(client, method: str, path: str, hearing_id: UUID):
    """A route called with a body the gate must refuse before it is ever read (an empty object, as octet-stream)."""
    url = _url(path, hearing_id)
    if method in {"GET", "DELETE"}:
        return client.request(method, url)
    return client.request(method, url, content=json.dumps({}), headers=OCTET)


def _code(response) -> str | None:
    detail = (
        response.json().get("detail")
        if response.headers.get("content-type", "").startswith("application/json")
        else None
    )
    return detail.get("code") if isinstance(detail, dict) else None


# --- defaults: off in code, in settings and in every chart ----------------------------------------------------------------


def test_decision_tab_is_off_in_the_settings_model_and_the_flag_layer(monkeypatch):
    assert settings_dictation.Settings.model_fields["DECISION_TAB"].default is False
    assert settings_dictation.Settings.model_fields["HEARING_RECORDS"].default is False
    assert settings_dictation.Settings.model_fields["HEARING_RETENTION_AGREED"].default is False
    for name in ("DECISION_TAB", "HEARING_RECORDS", "HEARING_RETENTION_AGREED", "REDESIGN"):
        monkeypatch.delenv(name, raising=False)
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    assert settings_dictation.get_settings().DECISION_TAB is False
    assert feature_flags.SIGN_OFF_SETTINGS[feature_flags.DECISION_TAB] == "DECISION_TAB"
    assert feature_flags.flag_value(feature_flags.DECISION_TAB) is False
    assert feature_flags.is_decision_tab_enabled() is False
    assert feature_flags.is_hearing_records_enabled() is False


def test_decision_tab_is_a_sign_off_flag_so_it_is_on_only_with_its_setting_and_the_redesign(monkeypatch):
    """Its value is its setting AND ``redesign``; it has no stored row, so it is not a settable flag and has no description."""
    assert feature_flags.DECISION_TAB in feature_flags.SIGN_OFF_FLAGS
    assert feature_flags.DECISION_TAB not in feature_flags.FLAG_DEFAULTS
    assert feature_flags.DECISION_TAB not in feature_flags.FLAG_DESCRIPTIONS
    assert feature_flags.DECISION_TAB not in feature_flags.FLAG_REQUIRES
    flags_on(monkeypatch, feature_flags.DECISION_TAB, redesign=False)
    assert feature_flags.is_decision_tab_enabled() is False  # the setting without the redesign
    flags_on(monkeypatch)  # the redesign without the setting
    monkeypatch.setenv("DECISION_TAB", "false")
    settings_dictation.get_settings.cache_clear()
    assert feature_flags.is_decision_tab_enabled() is False
    flags_on(monkeypatch, feature_flags.DECISION_TAB)
    assert feature_flags.is_decision_tab_enabled() is True


def _deployment_files() -> list[Path]:
    files = [*REPO.glob("charts/**/*"), *REPO.glob("docker-compose*.y*ml"), *REPO.glob(".github/**/*")]
    files += [REPO / "run-local.sh", REPO / "Jenkinsfile_CNP", *REPO.glob(".env*"), *REPO.glob("alembic/versions/*.py")]
    return sorted(p for p in files if p.is_file() and p.stat().st_size < 2_000_000)


_TRUE = r"(?:true|yes|on|1|y|t)"


def _sets_on(name: str) -> re.Pattern:
    """``NAME: true``, ``NAME=true``, ``"NAME": "true"``, ``- name: NAME`` / ``value: "true"`` and a SQL insert of ('name', true)."""
    return re.compile(
        rf"{name}[\"']?\s*[:=]\s*[\"']?{_TRUE}[\"']?(?![\w-])"
        rf"|{name}[\"']\s*,\s*[\"']?{_TRUE}[\"']?(?![\w-])"
        rf"|{name}[\"']?\s*\n\s*(?:-\s*)?value\s*:\s*[\"']?{_TRUE}[\"']?(?![\w-])",
        re.IGNORECASE,
    )


def test_the_scan_finds_the_files_it_must_scan_and_every_chart_values_file():
    names = {p.name for p in _deployment_files()}
    assert {"values.yaml", "docker-compose.yml", "lint.yml", "run-local.sh"} <= names
    charts = sorted(p.relative_to(REPO).as_posix() for p in REPO.glob("charts/**/values*.yaml"))
    assert charts, "no chart values file found: the guard would pass on nothing"
    assert "charts/transcribe-api/values.yaml" in charts


@pytest.mark.parametrize("name", ["decision_tab", "hearing_retention_agreed"])
def test_no_chart_compose_file_workflow_script_or_migration_switches_it_on(name):
    """Not ``decision_tab`` (D33: a person turns it on, in one environment, after the checklist) and not
    ``HEARING_RETENTION_AGREED`` (D38: set only when the retention rule is agreed, by deployment configuration)."""
    pattern = _sets_on(name)
    offenders = [
        p.relative_to(REPO).as_posix() for p in _deployment_files() if pattern.search(p.read_text(errors="replace"))
    ]
    assert offenders == [], f"{name} is set on in {offenders}: only a person does that, per environment"


@pytest.mark.parametrize(
    "text",
    [
        "DECISION_TAB: true",
        "DECISION_TAB=true",
        "DECISION_TAB: 'True'",
        '  DECISION_TAB: "true"',
        "decision_tab: yes",
        "--set api.env.DECISION_TAB=1",
        '- name: DECISION_TAB\n  value: "true"',
        "INSERT INTO system_feature_flag (name, value) VALUES ('decision_tab', true)",
    ],
)
def test_the_scan_pattern_catches_the_ways_a_file_could_switch_it_on(text):
    assert _sets_on("decision_tab").search(text)


@pytest.mark.parametrize(
    "text",
    [
        "DECISION_TAB: false",
        "DECISION_TAB=false",
        'DECISION_TAB: "false"',
        "DECISION_TAB:",
        "DECISION_TAB_NOTE: true",
        "decision_tab: trueish",
    ],
)
def test_the_scan_pattern_leaves_alone_a_file_that_keeps_it_off(text):
    assert not _sets_on("decision_tab").search(text)


# --- the Admin flag list and the public flags -----------------------------------------------------------------------------


@pytest.mark.real_feature_flags
def test_the_admin_flag_list_does_not_show_decision_tab_and_the_public_flags_say_off(world, cast):
    listing = cast.sysadmin.get("/api/admin/feature-flags").json()
    assert "decision_tab" not in [f["name"] for f in listing["flags"]]
    # Off for the web app too (GET /api/flags is what it reads).
    public = world.client.get("/api/flags", headers=cast.judge.headers(JUDGE, "IAC")).json()
    assert public["decision_tab"] is False


# --- every route of the router --------------------------------------------------------------------------------------------


def test_every_route_is_classified_as_stateless_or_stored_and_declares_its_gate():
    """A route added to ``routes_decision.py`` fails here until it is classified: stateless (needs ``decision_tab``) or stored
    (needs ``require_decision_store``, the D38 guard too). No route may be mounted with neither."""
    stateless, stored_routes = [], []
    for route in routes_decision.router.routes:
        calls, stack = [], [route.dependant]
        while stack:
            dependant = stack.pop()
            calls.append(getattr(dependant.call, "__name__", ""))
            stack.extend(dependant.dependencies)
        for method in route.methods:
            key = (method, "/api" + route.path)
            if key in STATELESS:
                stateless.append(key)
                assert "require_decision_tab" in calls, key
                assert "require_decision_store" not in calls, key
            else:
                stored_routes.append(key)
                assert "require_decision_store" in calls, key
    assert sorted(stateless) == sorted(STATELESS)
    assert len(stored_routes) >= 11


def test_every_route_is_404_decision_tab_off_with_the_flag_off(judge, template, jurisdiction_db, et, monkeypatch):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    _set(monkeypatch, tab=False, records=True)
    for method, path in _routes():
        refused = _call(judge, method, path, hearing_id)
        unknown = _call(judge, method, path, uuid4())
        assert (refused.status_code, _code(refused)) == (404, "decision_tab_off"), (method, path)
        assert refused.json() == unknown.json(), (method, path)
    assert rows(jurisdiction_db) == (0, 0)


@pytest.mark.parametrize(
    "records, environment, retention, why",
    [
        (False, "production", False, "production, hearing_records off"),
        (True, "production", False, "production, hearing_records on but the retention rule is not agreed"),
        (False, "test", False, "hearing_records off in a non-production environment"),
        (True, "unset", False, "an environment nobody named counts as production"),
    ],
)
def test_with_decision_tab_on_every_stored_route_is_404_when_the_store_is_off_and_the_stateless_ones_are_not(
    records,
    environment,
    retention,
    why,
    judge,
    template,
    jurisdiction_db,
    et,
    monkeypatch,
):
    """D38: nothing is stored in production on one flag alone. ``/preview`` and ``/document`` store nothing and still answer."""
    hearing_id = make_hearing(jurisdiction_db, et, template)
    _set(monkeypatch, tab=True, records=records, environment=environment, retention=retention)
    assert feature_flags.is_decision_tab_enabled() and not feature_flags.is_hearing_records_enabled(), why
    for method, path in _routes():
        response = _call(judge, method, path, hearing_id)
        if (method, path) in STATELESS:
            assert _code(response) != "decision_tab_off", (why, method, path)
        else:
            assert (response.status_code, _code(response)) == (404, "decision_tab_off"), (why, method, path)
    assert rows(jurisdiction_db) == (0, 0), why


def test_the_guard_is_the_store_gate_and_not_a_blanket_404(judge, template, jurisdiction_db, et, monkeypatch):
    """With both flags on in a non-production environment, and with the retention rule agreed in production, the stored
    routes answer (the loop above would pass a route that is 404 for every reason)."""
    hearing_id = make_hearing(jurisdiction_db, et, template)
    for environment, retention in (("test", False), ("production", True)):
        _set(monkeypatch, tab=True, records=True, environment=environment, retention=retention)
        assert feature_flags.is_hearing_records_enabled()
        response = judge.get(f"/api/decisions/{hearing_id}")
        assert response.status_code == 200, (environment, response.text)


# --- decision-5b: the status route, tested and not rebuilt ------------------------------------------------------------------


def _status(client, hearing_id, to: str, version: int):
    return client.post(
        f"/api/decisions/{hearing_id}/status", content=json.dumps({"to": to, "version": version}), headers=OCTET
    )


def test_the_status_route_is_mounted_under_the_stored_gate_and_walks_ready_issued_reopen(
    judge,
    template,
    jurisdiction_db,
    et,
    monkeypatch,
):
    """The one rule on the server (DA-13): ready, issued, then Make a new version (``to: draft`` from issued)."""
    assert ("POST", "/api/decisions/{hearing_id}/status") in _routes()
    _set(monkeypatch, tab=True, records=True)
    hearing_id = make_hearing(jurisdiction_db, et, template)
    assert put(judge, hearing_id).status_code == 201

    ready = _status(judge, hearing_id, "ready", 1)
    assert ready.status_code == 200, ready.text
    assert ready.json()["state"] == "ready"
    issued = _status(judge, hearing_id, "issued", ready.json()["version"])
    assert issued.status_code == 200, issued.text
    assert issued.json()["state"] == "issued"
    reopened = _status(judge, hearing_id, "draft", issued.json()["version"])
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["state"] == "draft"
    assert reopened.json()["version"] == issued.json()["version"] + 1
    # The refusals the web page shows: a stale version, and issuing a draft.
    stale = _status(judge, hearing_id, "ready", 1)
    assert (stale.status_code, _code(stale)) == (409, "decision_changed")
    not_ready = _status(judge, hearing_id, "issued", reopened.json()["version"])
    assert (not_ready.status_code, _code(not_ready)) == (409, "decision_not_ready")


def test_the_status_route_is_404_with_the_flag_off_and_changes_nothing(
    judge, template, jurisdiction_db, et, monkeypatch
):
    _set(monkeypatch, tab=True, records=True)
    hearing_id = make_hearing(jurisdiction_db, et, template)
    assert put(judge, hearing_id).status_code == 201
    before = rows(jurisdiction_db)
    _set(monkeypatch, tab=False, records=True)
    refused = _status(judge, hearing_id, "ready", 1)
    assert (refused.status_code, _code(refused)) == (404, "decision_tab_off")
    assert rows(jurisdiction_db) == before

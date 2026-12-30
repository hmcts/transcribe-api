"""The role -> permission map (DIAAT-373, DIAAT-376; domain/auth/permissions.py)."""

from __future__ import annotations

import pytest

from transcribe_api.domain.auth import permissions as p

# The contract's list, exactly (authz-contract.md section 1).
CONTRACT_PERMISSIONS = ["app.access", "context.switch", "access.request", "access.approve", "dictation.use", "recording.upload", "recording.own", "documents.export", "recording.audit.read", "hearing.own", "recording.any.read", "recording.any.edit", "recording.any.delete", "dictation.any.read", "admin.access", "legal_text.manage", "templates.manage", "document_content.read", "document_content.write", "users.manage", "accounts.manage", "jurisdiction_admin.assign", "jurisdiction_super_admin.assign", "role_audit.read", "jurisdiction.create", "jurisdictions.manage", "jurisdiction.wording.edit", "jurisdiction.features", "feature_flags.manage", "system.settings", "security.alert_test", "feedback.read", "translation.use"]

COMMON = ["app.access", "context.switch", "access.request"]

# DIAAT-406: each role manages one thing.
CONTRACT_ROLE_MAP = {
    "Judge": COMMON
    + ["dictation.use", "recording.upload", "recording.own", "documents.export", "recording.audit.read"]
    + ["hearing.own", "document_content.read", "translation.use"],
    "LegalTextManager": COMMON + ["admin.access", "legal_text.manage", "document_content.read", "document_content.write"],
    "JurisdictionAdministrator": COMMON
    + ["admin.access", "users.manage", "access.approve", "role_audit.read", "templates.manage"],
    "JurisdictionSuperAdministrator": COMMON
    + [
        "admin.access",
        "accounts.manage",
        "role_audit.read",
        "jurisdiction.create",
        "jurisdictions.manage",
        "jurisdiction.wording.edit",
        "jurisdiction.features",
        "jurisdiction_admin.assign",
    ],
}
CONTRACT_SYSADMIN = [
    "admin.access",
    "feature_flags.manage",
    "system.settings",
    "security.alert_test",
    "jurisdiction_super_admin.assign",
    "feedback.read",
]


def test_the_permission_list_is_the_contracts():
    assert list(p.PERMISSIONS) == CONTRACT_PERMISSIONS
    assert len(set(p.PERMISSIONS)) == len(p.PERMISSIONS)


def test_the_stored_roles_are_the_four_and_never_system_administrator_or_normal():
    assert p.STORED_ROLES == (
        "Judge",
        "LegalTextManager",
        "JurisdictionAdministrator",
        "JurisdictionSuperAdministrator",
    )
    assert "SystemAdministrator" not in p.STORED_ROLES
    assert "Normal" not in p.STORED_ROLES
    assert set(p.ROLE_PERMISSIONS) == set(p.STORED_ROLES)


@pytest.mark.parametrize("role", p.STORED_ROLES)
def test_each_role_has_exactly_the_contracts_permissions(role):
    assert set(p.permissions_for(role)) == set(CONTRACT_ROLE_MAP[role])


def test_only_a_judge_has_the_recording_and_dictation_permissions():
    own = {"dictation.use", "recording.upload", "recording.own", "documents.export", "recording.audit.read"}
    for role in p.STORED_ROLES:
        for sysadmin in (False, True):
            held = set(p.permissions_for(role, sysadmin))
            assert (own <= held) is (role == "Judge"), (role, sysadmin)
            assert not held & (own - {"recording.audit.read"}) or role == "Judge"


def test_only_a_judge_holds_hearing_own_and_a_system_administrator_never_does():
    """DIAAT-547 (D30, D34): the permission of the hearing-record and hearing-summary routes. Not dictation.use, so
    none of them depends on the dictation switch."""
    assert "hearing.own" in p.PERMISSIONS and "hearing.own" not in p.UNGRANTED_PERMISSIONS
    assert p.PERMISSIONS.index("hearing.own") == p.PERMISSIONS.index("recording.audit.read") + 1
    for role in p.STORED_ROLES:
        for sysadmin in (False, True):
            assert ("hearing.own" in p.permissions_for(role, sysadmin)) is (role == "Judge"), (role, sysadmin)
    for role in ("LegalTextManager", "JurisdictionAdministrator", "JurisdictionSuperAdministrator"):
        assert "hearing.own" not in p.ROLE_PERMISSIONS[role]
    assert "hearing.own" not in p.permissions_for("SystemAdministrator", True)
    assert "hearing.own" not in p.permissions_for("SystemAdministrator", False)
    assert "hearing.own" not in p.SYSTEM_ADMIN_PERMISSIONS


def test_only_a_judge_can_use_live_translation():
    for role in p.STORED_ROLES:
        for sysadmin in (False, True):
            assert ("translation.use" in p.permissions_for(role, sysadmin)) is (role == "Judge"), (role, sysadmin)
    assert "translation.use" not in p.permissions_for("SystemAdministrator", True)


def test_nobody_has_the_any_permissions():
    anyone = {"recording.any.read", "recording.any.edit", "recording.any.delete", "dictation.any.read"}
    assert anyone == set(p.UNGRANTED_PERMISSIONS)
    for role in (*p.STORED_ROLES, None):
        for sysadmin in (False, True):
            assert not anyone & set(p.permissions_for(role, sysadmin))


def test_the_system_permissions_apply_only_while_acting_as_system_administrator():
    assert set(p.permissions_for("SystemAdministrator", True)) == set(CONTRACT_SYSADMIN)
    for role in p.STORED_ROLES:
        assert set(p.permissions_for(role, True)) == set(CONTRACT_ROLE_MAP[role])
    assert p.permissions_for(None, True) == []
    assert p.permissions_for(None, False) == []


def test_acting_as_system_administrator_needs_the_entra_role():
    assert p.permissions_for("SystemAdministrator", False) == []


def test_a_system_administrator_gets_no_recording_or_dictation_permission():
    held = set(p.permissions_for("SystemAdministrator", True))
    assert not held & {"dictation.use", "recording.own", "recording.upload", "documents.export", "app.access"}


def test_only_a_super_administrator_creates_jurisdictions_and_only_system_administrators_assign_them():
    for role in p.STORED_ROLES:
        for sysadmin in (False, True):
            held = set(p.permissions_for(role, sysadmin))
            assert ("jurisdiction.create" in held) is (role == "JurisdictionSuperAdministrator")
            assert "jurisdiction_super_admin.assign" not in held
            assert ("jurisdiction_admin.assign" in held) is (role == "JurisdictionSuperAdministrator")
    assert "jurisdiction_super_admin.assign" in p.permissions_for("SystemAdministrator", True)


def test_a_role_that_is_not_a_context_role_has_no_permissions_with_or_without_the_flag():
    for role in ("Normal", "Admin", "judge", "systemadministrator", ""):
        for sysadmin in (False, True):
            assert p.permissions_for(role, sysadmin) == []


def test_system_administrator_is_a_context_role_but_never_a_stored_one():
    assert p.CONTEXT_ROLES == (*p.STORED_ROLES, "SystemAdministrator")


def test_permissions_come_in_the_order_of_the_list():
    for role in ("JurisdictionSuperAdministrator", "SystemAdministrator"):
        held = p.permissions_for(role, True)
        assert held == [permission for permission in p.PERMISSIONS if permission in held]


def test_every_role_map_entry_is_a_listed_permission():
    listed = set(p.PERMISSIONS)
    for role, granted in p.ROLE_PERMISSIONS.items():
        assert granted <= listed, role
    assert p.SYSTEM_ADMIN_PERMISSIONS <= listed


def test_a_role_needs_a_jurisdiction_unless_it_is_global():
    assert [p.role_needs_jurisdiction(role) for role in p.STORED_ROLES] == [True, True, True, False]
    assert not p.role_needs_jurisdiction("SystemAdministrator")


def test_only_judge_and_legal_text_manager_can_be_requested():
    assert p.REQUESTABLE_ROLES == ("Judge", "LegalTextManager")


def test_each_area_is_managed_by_one_role():
    holders = {
        permission: {role for role in p.STORED_ROLES if permission in p.permissions_for(role)}
        for permission in (
            "users.manage",
            "accounts.manage",
            "access.approve",
            "templates.manage",
            "legal_text.manage",
            "jurisdictions.manage",
            "jurisdiction_admin.assign",
        )
    }
    assert holders == {
        "users.manage": {"JurisdictionAdministrator"},
        "accounts.manage": {"JurisdictionSuperAdministrator"},
        "access.approve": {"JurisdictionAdministrator"},
        "templates.manage": {"JurisdictionAdministrator"},
        "legal_text.manage": {"LegalTextManager"},
        "jurisdictions.manage": {"JurisdictionSuperAdministrator"},
        "jurisdiction_admin.assign": {"JurisdictionSuperAdministrator"},
    }


def test_each_role_assigns_only_the_role_it_manages():
    assert p.assignable_roles("Judge") == []
    assert p.assignable_roles("LegalTextManager") == []
    assert p.assignable_roles("JurisdictionAdministrator") == ["Judge", "LegalTextManager"]
    assert p.assignable_roles("JurisdictionSuperAdministrator") == ["JurisdictionAdministrator"]
    assert p.assignable_roles("SystemAdministrator", sysadmin=True) == ["JurisdictionSuperAdministrator"]
    assert p.assignable_roles("SystemAdministrator", sysadmin=False) == []

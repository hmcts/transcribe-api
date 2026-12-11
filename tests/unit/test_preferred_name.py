"""How a judge wants their name shown on hearing documents (``user.preferred_name``).

What they may save (one line, not blank, not too long) and which name ``{{Judge}}`` prints. The
route and the document are in tests/unit/test_jurisdiction_templates_api.py; the migration in
tests/unit/test_migration_0022_user_preferred_name.py.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from transcribe_api.documents.minutes.types import UpdateUserRequest
from transcribe_api.domain.models_dictation import judge_display_name


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("HHJ Alice Smith", "HHJ Alice Smith"),
        ("  Employment Judge   O'Brien-Jones ", "Employment Judge O'Brien-Jones"),
        ("Alice\nSmith", "Alice Smith"),  # one line
        ("Siân Ní Bhriain", "Siân Ní Bhriain"),
    ],
)
def test_a_name_is_kept_on_one_line_with_single_spaces(sent, kept):
    assert UpdateUserRequest(preferred_name=sent).preferred_name == kept


@pytest.mark.parametrize("sent", ["", "   ", "A" * 201, "Alice\x00Smith"])
def test_a_blank_too_long_or_unprintable_name_is_refused(sent):
    with pytest.raises(ValidationError):
        UpdateUserRequest(preferred_name=sent)


def test_saving_other_settings_leaves_the_name_alone():
    assert "preferred_name" not in UpdateUserRequest(hide_citations=True).model_dump(exclude_unset=True)


@pytest.mark.parametrize(
    ("preferred", "signed_in", "shown"),
    [
        ("HHJ Alice Smith", "Smith, Alice", "HHJ Alice Smith"),
        (None, "Smith, Alice", "Smith, Alice"),
        (None, None, ""),
    ],
)
def test_the_judge_prints_as_their_chosen_name_else_their_sign_in_name(preferred, signed_in, shown):
    assert judge_display_name(SimpleNamespace(preferred_name=preferred, name=signed_in)) == shown

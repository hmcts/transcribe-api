"""Turn the redesign flags on in a test (DIAAT-547, one redesign toggle).

Only ``redesign`` (a settable flag) and the six older flags can be stored. The nine page flags follow ``redesign``, and
each of the six sign-off flags follows its environment setting AND ``redesign``, so a test that needs one of the 15
on sets ``REDESIGN`` (and, for a sign-off flag, its setting) the way a deployment would.
"""

from __future__ import annotations

from transcribe_api.domain import feature_flags
from transcribe_api.runtime import settings_dictation


def flags_on(monkeypatch, *names: str, redesign: bool = True) -> None:
    """``redesign`` on and each named sign-off flag's setting on; a page flag needs nothing more than ``redesign``."""
    monkeypatch.setenv("REDESIGN", "true" if redesign else "false")
    for name in names:
        if name in feature_flags.SIGN_OFF_SETTINGS:
            monkeypatch.setenv(feature_flags.SIGN_OFF_SETTINGS[name], "true")
        elif name not in feature_flags.REDESIGN_PAGES:
            msg = f"{name} is not a redesign flag"
            raise ValueError(msg)
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


def flags_off(monkeypatch, *names: str) -> None:
    """Each named sign-off flag's setting off (``redesign`` untouched)."""
    for name in names:
        monkeypatch.setenv(feature_flags.SIGN_OFF_SETTINGS[name], "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


def set_redesign(monkeypatch, redesign: bool, *on: str) -> None:
    """``redesign`` as given, the named sign-off flags' settings on and every other sign-off setting off."""
    monkeypatch.setenv("REDESIGN", "true" if redesign else "false")
    for name, setting in feature_flags.SIGN_OFF_SETTINGS.items():
        monkeypatch.setenv(setting, "true" if name in on else "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()

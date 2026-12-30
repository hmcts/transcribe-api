"""The languages live translation offers, each paired with English. Shared by the API and the translation service."""

from __future__ import annotations

from dataclasses import dataclass

ENGLISH_LOCALE = "en-GB"
ENGLISH = "en"


@dataclass(frozen=True)
class Language:
    code: str
    name: str
    native_name: str
    # None: Azure has no real-time recognition for it, so only English speech is captured and translated into it.
    speech_locale: str | None
    text_code: str
    rtl: bool

    @property
    def speech_input(self) -> bool:
        return self.speech_locale is not None

    @property
    def candidate_locales(self) -> tuple[str, ...]:
        return (ENGLISH_LOCALE, self.speech_locale) if self.speech_locale else (ENGLISH_LOCALE,)

    @property
    def target_languages(self) -> tuple[str, str]:
        return (ENGLISH, self.text_code)

    def as_contract(self) -> dict[str, object]:
        return {
            "code": self.code,
            "name": self.name,
            "nativeName": self.native_name,
            "speechLocale": self.speech_locale,
            "textCode": self.text_code,
            "rtl": self.rtl,
            "speechInput": self.speech_input,
        }


LANGUAGES: tuple[Language, ...] = (
    Language("sq", "Albanian", "Shqip", "sq-AL", "sq", rtl=False),
    Language("ro", "Romanian", "Română", "ro-RO", "ro", rtl=False),
    Language("pl", "Polish", "Polski", "pl-PL", "pl", rtl=False),
    Language("ar", "Arabic", "العربية", "ar-SA", "ar", rtl=True),
    # ckb-IQ is batch-only in Azure Speech and has no translation.
    Language("ku", "Kurdish Sorani", "کوردیی ناوەندی", None, "ku", rtl=True),
)

_BY_CODE = {language.code: language for language in LANGUAGES}


def language_for(code: str) -> Language | None:
    return _BY_CODE.get(code)

"""A backend with no Speech behind it (``TRANSLATION_BACKEND=simulated``): local runs and PR previews.

It replays a short bail hearing in English and the session's language, word by word as partials and then each
statement as a final, paced like speech, and loops. It starts once the first audio frame arrives and only
counts what it receives, so the browser's capture and streaming are exercised all the same. For Kurdish Sorani,
as with Azure, only the English statements produce anything (translated into Sorani).

The non-English text is demo data written for this purpose and has not been reviewed by a translator.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from dataclasses import dataclass

from transcribe_api.realtime.translation.backend import Event, Utterance, UtteranceIds
from transcribe_api.realtime.translation.languages import ENGLISH, Language

WORD_SECONDS = 0.35
GAP_SECONDS = 1.2


@dataclass(frozen=True)
class Statement:
    english: str
    # The applicant speaks the other language; the judge and the presenting officer English.
    english_spoken: bool


ENGLISH_SCRIPT: tuple[Statement, ...] = (
    Statement("Good morning. Can you confirm your full name and date of birth, please?", True),
    Statement("Good morning. My name is {name} and I was born on the twelfth of March 1990.", False),
    Statement("The respondent opposes bail because the applicant failed to report on two occasions last year.", True),
    Statement("I missed those appointments because I was in hospital. I have the letters from the doctor.", False),
    Statement("Where would you live if bail were granted, and who would support you?", True),
    Statement("I would live with my cousin in Leeds. He has a job and he has offered to pay a surety.", False),
    Statement("I am granting bail on condition that you report every Monday and live at that address.", True),
    Statement("Thank you. I understand the conditions and I will follow them.", False),
)

NAMES = {"sq": "Arben Hoxha", "ro": "Andrei Popescu", "pl": "Piotr Nowak", "ar": "Ahmed Hassan", "ku": ""}

# One line per statement of ENGLISH_SCRIPT, in order. Unreviewed demo translations.
TRANSLATIONS: dict[str, tuple[str, ...]] = {
    "sq": (
        "Mirëmëngjes. A mund të konfirmoni emrin tuaj të plotë dhe datëlindjen, ju lutem?",
        "Mirëmëngjes. Quhem Arben Hoxha dhe kam lindur më dymbëdhjetë mars 1990.",
        "Pala përgjegjëse kundërshton lirimin me dorëzani, sepse aplikuesi nuk u paraqit dy herë vitin e kaluar.",
        "I humba ato takime sepse isha në spital. Kam letrat nga mjeku.",
        "Ku do të jetonit nëse do t'ju jepej lirimi me dorëzani, dhe kush do t'ju mbështeste?",
        "Do të jetoja me kushëririn tim në Leeds. Ai ka punë dhe ka ofruar të paguajë një garanci.",
        "Po ju jap lirimin me dorëzani me kusht që të paraqiteni çdo të hënë dhe të jetoni në atë adresë.",
        "Faleminderit. I kuptoj kushtet dhe do t'i respektoj.",
    ),
    "ro": (
        "Bună dimineața. Puteți să vă confirmați numele complet și data nașterii, vă rog?",
        "Bună dimineața. Mă numesc Andrei Popescu și m-am născut pe douăsprezece martie 1990.",
        "Partea pârâtă se opune eliberării pe cauțiune, deoarece solicitantul nu s-a prezentat de două ori anul trecut.",
        "Am lipsit de la acele întâlniri pentru că eram internat în spital. Am scrisorile de la medic.",
        "Unde ați locui dacă vi s-ar acorda eliberarea pe cauțiune și cine v-ar sprijini?",
        "Aș locui cu vărul meu în Leeds. El are un loc de muncă și s-a oferit să plătească o garanție.",
        "Vă acord eliberarea pe cauțiune cu condiția să vă prezentați în fiecare luni și să locuiți la acea adresă.",
        "Vă mulțumesc. Înțeleg condițiile și le voi respecta.",
    ),
    "pl": (
        "Dzień dobry. Czy może pan potwierdzić swoje pełne imię i nazwisko oraz datę urodzenia?",
        "Dzień dobry. Nazywam się Piotr Nowak i urodziłem się dwunastego marca 1990 roku.",
        "Strona przeciwna sprzeciwia się zwolnieniu za kaucją, ponieważ wnioskodawca dwukrotnie nie stawił się w zeszłym roku.",
        "Opuściłem te spotkania, ponieważ byłem w szpitalu. Mam zaświadczenia od lekarza.",
        "Gdzie by pan mieszkał, gdyby zwolniono pana za kaucją, i kto by pana wspierał?",
        "Mieszkałbym u mojego kuzyna w Leeds. On ma pracę i zaoferował, że wpłaci poręczenie.",
        "Zwalniam pana za kaucją pod warunkiem, że będzie się pan zgłaszał w każdy poniedziałek i mieszkał pod tym adresem.",
        "Dziękuję. Rozumiem warunki i będę ich przestrzegał.",
    ),
    "ar": (
        "صباح الخير. هل يمكنك تأكيد اسمك الكامل وتاريخ ميلادك من فضلك؟",
        "صباح الخير. اسمي أحمد حسن، وُلدت في الثاني عشر من مارس عام 1990.",
        "يعترض المدعى عليه على الإفراج بكفالة لأن مقدم الطلب لم يحضر للتوقيع مرتين في العام الماضي.",
        "فاتتني تلك المواعيد لأنني كنت في المستشفى. لدي رسائل من الطبيب.",
        "أين ستسكن إذا تم الإفراج عنك بكفالة، ومن سيدعمك؟",
        "سأسكن مع ابن عمي في ليدز. لديه عمل وقد عرض أن يدفع ضمانًا ماليًا.",
        "أقرر الإفراج عنك بكفالة بشرط أن تحضر للتوقيع كل يوم اثنين وأن تقيم في ذلك العنوان.",
        "شكرًا لك. أفهم الشروط وسألتزم بها.",
    ),
    # Only the English statements: Sorani speech cannot be recognised.
    "ku": (
        "بەیانیت باش. تکایە دەتوانیت ناوی تەواوت و ڕێکەوتی لەدایکبوونت پشتڕاست بکەیتەوە؟",
        "",
        "لایەنی بەرامبەر دژی ئازادکردن بە کەفالەتە، چونکە داواکار ساڵی ڕابردوو دوو جار ئامادە نەبووە.",
        "",
        "ئەگەر بە کەفالەت ئازاد بکرێیت، لە کوێ دەژیت و کێ پشتگیریت دەکات؟",
        "",
        "بڕیار دەدەم بە کەفالەت ئازاد بکرێیت بەو مەرجەی هەموو دووشەممەیەک ئامادە بیت و لەو ناونیشانە بژیت.",
        "",
    ),
}


@dataclass(frozen=True)
class Line:
    detected_language: str
    source: str
    translation: str


def script_for(language: Language) -> tuple[Line, ...]:
    """The exchange as recognised: who spoke which language, what they said and its translation."""
    lines = []
    for statement, foreign in zip(ENGLISH_SCRIPT, TRANSLATIONS[language.code], strict=True):
        english = statement.english.format(name=NAMES[language.code])
        if statement.english_spoken:
            lines.append(Line(ENGLISH, english, foreign))
        elif language.speech_input:
            lines.append(Line(language.code, foreign, english))
    return tuple(lines)


def _prefix(words: list[str], fraction: float) -> str:
    return " ".join(words[: math.ceil(len(words) * fraction)])


class SimulatedBackend:
    def __init__(self, language: Language, *, word_seconds: float = WORD_SECONDS, gap_seconds: float = GAP_SECONDS):
        self.events: asyncio.Queue[Event] = asyncio.Queue()
        self._script = script_for(language)
        self._word_seconds = word_seconds
        self._gap_seconds = gap_seconds
        self._heard = asyncio.Event()
        self._running = asyncio.Event()
        self._running.set()
        self._task: asyncio.Task | None = None
        self._ids = UtteranceIds()
        self.audio_bytes = 0
        self._started_at = 0.0

    async def start(self) -> None:
        self._task = asyncio.create_task(self._play())

    def push_audio(self, pcm: bytes) -> None:
        self.audio_bytes += len(pcm)
        self._heard.set()

    async def pause(self) -> None:
        self._running.clear()

    async def resume(self) -> None:
        self._running.set()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _wait(self, seconds: float) -> None:
        await self._running.wait()
        await asyncio.sleep(seconds)
        await self._running.wait()

    async def _play(self) -> None:
        await self._heard.wait()
        self._started_at = time.monotonic()
        while True:
            for line in self._script:
                await self._say(line)
                await self._wait(self._gap_seconds)

    async def _say(self, line: Line) -> None:
        source, translation = line.source.split(), line.translation.split()
        utterance_id = self._ids.current()
        began = time.monotonic()
        for count in range(1, len(source)):
            await self._wait(self._word_seconds)
            fraction = count / len(source)
            await self.events.put(
                Utterance(
                    False,
                    utterance_id,
                    line.detected_language,
                    _prefix(source, fraction),
                    _prefix(translation, fraction),
                )
            )
        await self._wait(self._word_seconds)
        ended = time.monotonic()
        await self.events.put(
            Utterance(
                True,
                self._ids.close(),
                line.detected_language,
                line.source,
                line.translation,
                offset_ms=round((began - self._started_at) * 1000),
                duration_ms=round((ended - began) * 1000),
            )
        )

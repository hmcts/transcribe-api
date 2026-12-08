"""Made-up transcripts with a waiting-room announcement in them (DIAAT-458), built the way the
service builds one: Azure-shaped phrases through _parse_results and process_speakers."""

from transcribe_api.stt.batch_client import _parse_results
from transcribe_api.stt.speakers_recording import process_speakers

ANNOUNCEMENT_TEXT = "Waiting for the conference host to join."
VOICE = 1
JUDGE = 2
CLERK = 3

_TICKS = 10_000_000
_WORD_SECONDS = 0.4


def azure_phrase(text: str, start: float, speaker: int, confidence: float = 0.9) -> dict:
    """One recognised phrase as Azure Speech batch transcription returns it."""
    spoken = [word.strip(".,?!").lower() for word in text.split()]
    return {
        "offsetInTicks": int(start * _TICKS),
        "durationInTicks": int(len(spoken) * _WORD_SECONDS * _TICKS),
        "speaker": speaker,
        "nBest": [
            {
                "display": text,
                "lexical": " ".join(spoken),
                "confidence": confidence,
                "words": [
                    {
                        "word": word,
                        "offsetInTicks": int((start + position * _WORD_SECONDS) * _TICKS),
                        "durationInTicks": int(_WORD_SECONDS * _TICKS),
                        "confidence": confidence,
                    }
                    for position, word in enumerate(spoken)
                ],
            }
        ],
    }


def announcement(start: float, speaker: int = VOICE, confidence: float = 0.9) -> dict:
    return azure_phrase(ANNOUNCEMENT_TEXT, start, speaker, confidence)


def stored(*phrases: dict) -> list[dict]:
    """The sections the service would store for these phrases, as the JSON column holds them."""
    return [entry.model_dump() for entry in process_speakers(_parse_results({"recognizedPhrases": list(phrases)}))]


def waiting_room(times: int, every: float = 15.0, start: float = 5.0) -> list[dict]:
    return [announcement(start + position * every) for position in range(times)]

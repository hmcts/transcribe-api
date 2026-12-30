"""Live translation of a hearing (DIAAT-573): the languages, and the backends that turn speech into text in both
languages of a pair. The API mints a session (api/routes_translation.py); the translation service
(transcribe_api/translation) streams audio to a backend and its results to the browser."""

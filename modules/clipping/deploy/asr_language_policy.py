"""Shared request language policy and evidence labels; no model imports."""
from __future__ import annotations

LANGUAGE_POLICY_VERSION = 1
SUPPORTED_LANGUAGES = (
    "Chinese", "English", "Cantonese", "Arabic", "German", "French", "Spanish",
    "Portuguese", "Indonesian", "Italian", "Korean", "Russian", "Thai",
    "Vietnamese", "Japanese", "Turkish", "Hindi", "Malay", "Dutch", "Swedish",
    "Danish", "Finnish", "Polish", "Czech", "Filipino", "Persian", "Greek",
    "Romanian", "Hungarian", "Macedonian",
)
ALIGNMENT_SUPPORTED_LANGUAGES = (
    "Chinese", "English", "Cantonese", "French", "German", "Italian",
    "Japanese", "Korean", "Portuguese", "Russian", "Spanish",
)
_LANGUAGES = {name.casefold(): name for name in SUPPORTED_LANGUAGES}
VAD_OPTIONS = {"threshold": 0.55, "min_speech_duration_ms": 250,
               "min_silence_duration_ms": 180, "speech_pad_ms": 80}


def normalize_language(value):
    """None/auto means model language detection, never a Chinese fallback."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Expected a supported language or auto")
    value = value.strip().casefold()
    if value in {"", "auto"}:
        return None
    if value not in _LANGUAGES:
        raise ValueError("Expected a supported language or auto")
    return _LANGUAGES[value]


def detected_language(value):
    """Use only the recognizer's language field, never infer it from its text."""
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    parts = [part.strip().casefold() for part in value.split(",")]
    if any(part not in _LANGUAGES for part in parts):
        return "unknown"
    languages = {_LANGUAGES[part] for part in parts}
    return next(iter(languages)) if len(languages) == 1 else "mixed"


def aggregate_language(segments):
    languages = {segment.get("language", "unknown") for segment in segments if segment.get("text")}
    if not languages or "unknown" in languages:
        return "unknown"
    return next(iter(languages)) if len(languages) == 1 else "mixed"


def policy_metadata(language):
    language = normalize_language(language)
    return {"language_policy": "auto" if language is None else "fixed",
            "requested_language": language or "auto",
            "language_policy_version": LANGUAGE_POLICY_VERSION}

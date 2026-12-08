import math

import pytest

from clipper.asr_metadata import compose_window_metadata, validated_metadata


def window(language="Chinese", text="你好"):
    return {"duration": 4., "language_policy": "auto", "requested_language": "auto",
            "language": language, "text": text,
            "language_segments": [{"start": .2, "end": 2., "language": language, "text": text}],
            "speech_intervals": [[.2, 2.]]}


@pytest.mark.parametrize("mutation", [
    {"requested_language": "Chinese"}, {"language_policy": "fixed"},
    {"language": ["Chinese"]},
    {"language_segments": [{"start": 0, "end": 8, "language": "Japanese"}]},
    {"language_segments": [{"start": 0, "end": 2, "language": []}]},
    {"speech_intervals": [[0, math.nan]]}, {"speech_intervals": [[False, 2]]},
    {"speech_intervals": [[2, 3], [0, 1]]},
])
def test_invalid_or_contradictory_observations_are_rejected(mutation):
    with pytest.raises(ValueError):
        validated_metadata({**window(), **mutation}, 4)


def test_windows_keep_detected_languages_and_translate_both_observation_clocks():
    result = compose_window_metadata([(0, window()), (4, window("Japanese", "こんにちは"))], 8)
    assert result["language"] == "mixed" and result["requested_language"] == "auto"
    assert result["speech_intervals"] == [[.2, 2.], [4.2, 6.]]
    assert result["language_segments"][1] == {"start": 4.2, "end": 6., "language": "Japanese", "text": "こんにちは"}


def test_unknown_speech_cannot_be_mislabeled_as_neighbor_language():
    result = compose_window_metadata([(0, window()), (4, window("unknown", "uncertain"))], 8)
    assert result["language"] == "unknown"
    assert compose_window_metadata([(0, window()), (4, window("unknown", ""))], 8)["language"] == "Chinese"


def test_historical_missing_observations_are_not_invented():
    assert validated_metadata({"text": "旧字幕"}, 4) == {}


def test_window_policies_cannot_be_mixed_into_an_auto_result():
    fixed = {**window(), "language_policy": "fixed", "requested_language": "Chinese"}
    with pytest.raises(ValueError, match="inconsistent_language_policy"):
        compose_window_metadata([(0, window()), (4, fixed)], 8)

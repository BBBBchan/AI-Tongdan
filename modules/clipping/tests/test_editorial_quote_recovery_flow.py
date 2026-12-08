from copy import deepcopy
import json
from types import SimpleNamespace
import wave

import pytest

from clipper.config import Settings
from clipper.live_publishing import LivePublicationController, VALIDATION_VERSION


@pytest.fixture
def flow(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path)
    settings.model_config = lambda: {"base_url": "http://model.example/v1", "model": "Qwen-test", "api_key": "test-key"}
    folder = tmp_path / "exports/0123456789abcdef"
    folder.mkdir(parents=True)
    with wave.open(str(folder / "review.wav"), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(bytes(90 * 16000 * 2))
    words = [{"start": index * 2 + 1, "end": index * 2 + 2, "text": text}
             for index, text in enumerate(("先把话说完，", "中间不能跳过，", "然后再接下一句。"))]
    report = {"status": "complete", "applied": True, "model": "Qwen3-ASR-1.7B",
              "aligner": "Qwen3-ForcedAligner-0.6B", "timing_basis": "forced_alignment", "duration": 90,
              "text": "".join(word["text"] for word in words), "words": words,
              "reviewed_subtitles": deepcopy(words), "original_subtitles": deepcopy(words)}
    (folder / "subtitle-review.json").write_text(json.dumps(report, ensure_ascii=False))

    async def probe(*_):
        return {"width": 1920, "height": 1080, "duration": 90, "audio": True}
    async def command(args):
        args[-1].write_bytes(b"frame placeholder for mocked model")
    monkeypatch.setattr("clipper.live_publishing.probe", probe)
    monkeypatch.setattr("clipper.live_publishing.command", command)
    validated = []
    async def categories(): return [{"id": 21}]
    async def validate(metadata):
        validated.append(deepcopy(metadata))
        return metadata
    publisher = SimpleNamespace(categories=categories, validate=validate)
    controller = LivePublicationController(settings, None, publisher)
    session = {"id": "s", "mode": "live", "created_at": 1700000000,
               "streamer": "测试主播", "streamer_uid": 123,
               "room": {"owner_uid": 123, "room_id": 456}}
    job = {"id": folder.name, "session_id": "s", "anchor": {"start": 10, "end": 100}}
    answers, calls = [], []
    async def request(payload, config, url, profile):
        calls.append(deepcopy(payload))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return deepcopy(answer)
    controller._request_editorial = request
    complete_quote = "".join(word["text"] for word in words)
    result = {"ready": True, "reason": "有完整可理解的观点", "title_body": "这句话原来这样",
              "cover_text": "完整原话", "caption_ids": [0, 1, 2], "evidence_quote": complete_quote,
              "tags": [], "tag_evidence": [], "tid": 21,
              "subtitle_assessment": {"severity": "none", "core_meaning_clear": True, "issues": []},
              "language_claim": {"depends_on_unusual_wording": False, "claims": []},
              "content_focus": {"format": "other", "watchpoint": "前后原话连读才能完整理解",
                                "essential_facts": [{"fact": "两句话之间不能跳过中间一句",
                                                     "caption_ids": [0, 1, 2], "frame_indices": []}]}}
    spliced = {**result, "caption_ids": [0, 2], "evidence_quote": words[0]["text"] + words[2]["text"]}
    corrected = {**result, "caption_ids": [2], "evidence_quote": words[2]["text"]}
    return SimpleNamespace(controller=controller, session=session, job=job, result=result,
                           spliced=spliced, corrected=corrected, answers=answers, calls=calls,
                           validated=validated, folder=folder, report=report)


async def test_missing_ids_are_filled_without_another_model_call_and_original_is_logged(flow):
    raw = {**flow.result, "caption_ids": [0, 2]}
    flow.answers.append(raw)
    metadata, review = await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 1 and len(flow.validated) == 1
    assert review["decision"]["caption_ids"] == [0, 1, 2]
    assert review["quote_repair"]["added_caption_ids"] == [1]
    assert review["attempts"][0]["decision"] == raw
    assert review["attempts"][0]["validated_decision"]["caption_ids"] == [0, 1, 2]
    saved = json.loads((flow.folder / "publication-review.json").read_text())
    assert saved == review and saved["status"] == "ready" and saved["validation_version"] == VALIDATION_VERSION
    assert metadata["title"].endswith(flow.result["title_body"])


async def test_noncontinuous_quote_gets_one_full_context_model_retry(flow):
    flow.answers.extend([flow.spliced, flow.corrected])
    _, review = await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and len(flow.validated) == 1
    assert flow.calls[0]["messages"] == flow.calls[1]["messages"][:2]
    assert len(flow.calls[1]["messages"]) == 4
    feedback = json.loads(flow.calls[1]["messages"][-1]["content"])
    assert feedback["diagnosis"] == "quote_skips_intervening_captions"
    assert feedback["requires_complete_validation"] is True
    assert review["attempts"][0]["decision"] == flow.spliced
    assert review["attempts"][0]["reason"] == "editorial_evidence_invalid"
    assert review["attempts"][1]["decision"] == flow.corrected
    assert review["decision"] == flow.corrected


@pytest.mark.parametrize("replacement,error", [
    ("spliced", "editorial_evidence_invalid"),
    ("rejected", "editorial_review_requires_changes"),
    ("numeric", "editorial_numeric_claim_without_evidence"),
    ("category", "editorial_category_invalid"),
    ("tags", "editorial_tag_without_evidence"),
])
async def test_retry_is_bounded_and_must_pass_every_validator(flow, replacement, error):
    second = {"spliced": flow.spliced, "rejected": {**flow.corrected, "ready": False},
              "numeric": {**flow.corrected, "title_body": "猜出密码254"},
              "category": {**flow.corrected, "tid": 999},
              "tags": {**flow.corrected, "tags": ["没有依据的标签"]}}[replacement]
    flow.answers.extend([flow.spliced, second])
    with pytest.raises(ValueError, match=error):
        await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == 2 and not flow.validated
    saved = json.loads((flow.folder / "publication-review.json").read_text())
    assert len(saved["attempts"]) == 2 and saved["status"] == "held"
    assert saved["reason"] == error and saved["decision"] == second


@pytest.mark.parametrize("changes,error", [
    ({"ready": False}, "editorial_review_requires_changes"),
    ({"title_body": "猜出密码254"}, "editorial_numeric_claim_without_evidence"),
    ({"tid": 999}, "editorial_category_invalid"),
])
async def test_copy_validation_errors_do_not_retry_but_content_refusal_gets_one_review(flow, changes, error):
    raw = {**flow.result, **changes}
    expected_calls = 2 if changes.get("ready") is False else 1
    flow.answers.extend([raw] * expected_calls)
    with pytest.raises(ValueError, match=error):
        await flow.controller.review(flow.job, flow.session)
    assert len(flow.calls) == expected_calls and not flow.validated
    saved = json.loads((flow.folder / "publication-review.json").read_text())
    assert saved["decision"] == raw and len(saved["attempts"]) == expected_calls


async def test_retry_network_failure_preserves_original_and_redacts_exception(flow):
    flow.answers.extend([flow.spliced, RuntimeError("http://private.example secret-token")])
    with pytest.raises(RuntimeError):
        await flow.controller.review(flow.job, flow.session)
    text = (flow.folder / "publication-review.json").read_text()
    saved = json.loads(text)
    assert len(flow.calls) == 2 and len(saved["attempts"]) == 2
    assert saved["attempts"][0]["decision"] == flow.spliced
    assert saved["attempts"][1]["reason"] == "RuntimeError"
    assert "secret-token" not in text and "private.example" not in text


async def test_subtitle_source_cannot_supply_its_own_caption_ids(flow):
    flow.report["reviewed_subtitles"][0]["id"] = 999
    (flow.folder / "subtitle-review.json").write_text(json.dumps(flow.report, ensure_ascii=False))
    flow.answers.append(flow.result)
    await flow.controller.review(flow.job, flow.session)
    info = json.loads(flow.calls[0]["messages"][1]["content"][0]["text"])
    assert info["final_aligned_captions"][0]["id"] == 0


async def test_earlier_asr_error_is_not_presented_as_final_caption_or_ground_truth(flow):
    flow.report["words"][0]["text"] = "这里是保加利亚玫瑰，"
    flow.report["reviewed_subtitles"][0]["text"] = "这里是保加利亚玫瑰，"
    flow.report["text"] = "".join(word["text"] for word in flow.report["words"])
    flow.report["original_subtitles"][0]["text"] = "这里是保价澳大利亚玫瑰，"
    (flow.folder / "subtitle-review.json").write_text(json.dumps(flow.report, ensure_ascii=False))
    flow.answers.append(flow.corrected)
    await flow.controller.review(flow.job, flow.session)
    info = json.loads(flow.calls[0]["messages"][1]["content"][0]["text"])
    assert "original_subtitles" not in info and "captions" not in info
    assert info["final_aligned_captions"][0]["text"] == "这里是保加利亚玫瑰，"
    assert info["earlier_live_asr_unverified"][0]["text"] == "这里是保价澳大利亚玫瑰，"
    assert info["transcript_roles"]["review_target"] == "final_aligned_captions"
    assert info["transcript_roles"]["ground_truth_audio_provided"] is False
    assert info["transcript_roles"]["earlier_live_asr_unverified_is_ground_truth"] is False

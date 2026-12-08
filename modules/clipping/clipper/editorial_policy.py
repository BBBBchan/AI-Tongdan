"""Auditable tolerance for small, nonessential subtitle imperfections.

This policy never changes a model's editorial decision to ready. It validates
the stated severity against concrete final-caption evidence. At most one
fresh reconsideration shares the quotation repair budget; a refusal, including
a material label, is never changed to approval by deterministic code.
"""
from __future__ import annotations

from copy import deepcopy
import re


EDITORIAL_POLICY_VERSION = 3
MAX_MINOR_ISSUES = 3
MAX_ISSUE_CUES = 6
MINOR_KINDS = {"homophone", "typo", "peripheral_name", "punctuation", "line_break", "tail_filler"}
MATERIAL_KINDS = {"core_number", "core_identity", "core_relationship", "negation", "conclusion",
                  "major_omission", "garbled", "substantive_truncation", "uncertain_core_fact"}

SUBTITLE_POLICY_PROMPT = """字幕容错策略版本3：先连读相邻字幕，再区分瑕疵是否改变本片核心事实。至多3处孤立的同音字、别字、非关键昵称、标点分行，核心意思明确时是minor，允许ready=true；不要因为这些小瑕疵否决。末尾只有一两个无关语气词未收完是tail_filler，不是实质性截断。核心数字、人物主体或关系、否定、结论有误或无法确定，以及大片漏词、乱码、实质性结尾截断属于material，必须ready=false。超过3处错误、反复错误或大片错误也不属于minor。不能把不同机器转写的差异本身当作错误。
必须输出subtitle_assessment：severity为none/minor/material，core_meaning_clear为布尔值，issues列具体问题（minor最多3项，material最多8项）。每项包括caption_ids（问题实际所在的1-6个相邻字幕id）、observed_text（这些当前最终字幕内逐字连续存在的短片段）、kind、impact（minor/material）、reason（为何影响或不影响核心事实）。none时issues为空且core_meaning_clear=true。minor每项kind只能是homophone/typo/peripheral_name/punctuation/line_break/tail_filler且impact=minor；material可使用core_number/core_identity/core_relationship/negation/conclusion/major_omission/garbled/substantive_truncation/uncertain_core_fact。字幕读不通不等于你知道正确台词，不能虚构纠正或声称听过音频。拒绝所依据的问题必须明确落到真实字幕；没有问题用none，不要为了填表找错。reason只写最主要依据，issues每项reason保持简短。"""


def _observed_in_cues(ids, observed, lookup):
    """Require exact text that actually touches every cited adjacent cue."""
    if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_ISSUE_CUES
            or any(type(i) is not int or i not in lookup for i in ids)
            or ids != list(range(ids[0], ids[0] + len(ids)))
            or not isinstance(observed, str) or not observed.strip() or len(observed) > 300):
        return False
    rows = [lookup[i].get("text") for i in ids]
    if any(not isinstance(text, str) or not text for text in rows):
        return False
    for separator in ("", " ", "\n"):
        text = separator.join(rows)
        start = text.find(observed)
        while start >= 0:
            # The selected fragment must include text from the first and last
            # cue; otherwise the extra IDs would invent issue locations.
            last_start = len(text) - len(rows[-1])
            if start < len(rows[0]) and start + len(observed) > last_start:
                return True
            start = text.find(observed, start + 1)
    return False


def subtitle_assessment(result, captions):
    """Normalize optional assessment metadata; do not break legacy responses.

    Existing model responses without the new field retain all previous checks.
    A supplied assessment must be grounded and internally consistent. Declared
    core damage cannot be disguised by setting the outer severity to minor.
    """
    value = result.get("subtitle_assessment") if isinstance(result, dict) else None
    if isinstance(result, dict) and "subtitle_assessment" not in result:
        return {"status": "not_provided", "severity": "unassessed", "core_meaning_clear": None, "issues": []}
    invalid = ValueError("editorial_subtitle_assessment_invalid")
    if not isinstance(value, dict):
        raise invalid
    severity, clear, issues = value.get("severity"), value.get("core_meaning_clear"), value.get("issues")
    if (not isinstance(severity, str) or severity not in {"none", "minor", "material"} or type(clear) is not bool
            or not isinstance(issues, list) or len(issues) > 8):
        raise invalid
    if severity == "none" and (issues or not clear) or severity == "minor" and (not issues or not clear):
        raise invalid
    if severity == "material" and not issues:
        raise invalid
    lookup = {row["id"]: row for row in captions}
    normalized, material = [], severity == "material" or not clear
    for issue in issues:
        if not isinstance(issue, dict):
            raise invalid
        ids, observed = issue.get("caption_ids"), issue.get("observed_text")
        kind, impact, reason = issue.get("kind"), issue.get("impact"), issue.get("reason")
        if (not isinstance(kind, str) or kind not in MINOR_KINDS | MATERIAL_KINDS
                or not isinstance(impact, str) or impact not in {"minor", "material"}
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 500
                or not _observed_in_cues(ids, observed, lookup)):
            raise invalid
        material = material or kind in MATERIAL_KINDS or impact == "material"
        normalized.append({"caption_ids": list(ids), "observed_text": observed,
                           "kind": kind, "impact": impact, "reason": reason.strip()})
    # More than three localized issues is outside the user's very-small-error
    # allowance, even if a model labels every individual item minor.
    material = material or severity == "minor" and len(issues) > MAX_MINOR_ISSUES
    return {"status": "assessed", "severity": "material" if material else severity,
            "core_meaning_clear": clear, "issues": normalized}


def assessment_for_audit(result, captions):
    try:
        return subtitle_assessment(result, captions)
    except ValueError:
        return {"status": "invalid", "severity": "unassessed", "core_meaning_clear": None, "issues": []}


def repair_issue_caption_ids(result, captions):
    """Repair unique exact locations only; preserve all words and judgments."""
    receipt = {"status": "unchanged", "repairs": []}
    if not isinstance(result, dict) or not isinstance(result.get("subtitle_assessment"), dict):
        return result, receipt
    issues = result["subtitle_assessment"].get("issues")
    if not isinstance(issues, list) or len(issues) > 8:
        return result, receipt
    fixed, lookup = deepcopy(result), {row["id"]: row for row in captions}
    for index, issue in enumerate(issues):
        if not isinstance(issue, dict):
            continue
        observed = issue.get("observed_text")
        if (not isinstance(observed, str) or not 2 <= len(observed.strip()) <= 300
                or _observed_in_cues(issue.get("caption_ids"), observed, lookup)):
            continue
        matches = []
        for start in range(len(captions)):
            for size in range(1, min(MAX_ISSUE_CUES, len(captions) - start) + 1):
                ids = [row["id"] for row in captions[start:start + size]]
                if _observed_in_cues(ids, observed, lookup):
                    matches.append(ids)
                    if len(matches) > 1:
                        break
            if len(matches) > 1:
                break
        if len(matches) == 1:
            fixed["subtitle_assessment"]["issues"][index]["caption_ids"] = matches[0]
            receipt["repairs"].append({"issue_index": index, "before": issue.get("caption_ids"),
                                       "after": matches[0], "observed_text": observed})
    if receipt["repairs"]:
        receipt["status"] = "repaired_unique_exact_locations"
    return fixed, receipt


def questioned_caption_rows(result, captions):
    """Return current cue text, never a previous editor's proposed correction."""
    if not isinstance(result, dict) or not isinstance(result.get("subtitle_assessment"), dict):
        return []
    issues = result["subtitle_assessment"].get("issues")
    if not isinstance(issues, list):
        return []
    lookup = {row["id"]: row for row in captions}
    ids = set()
    for issue in issues[:8]:
        if isinstance(issue, dict) and _observed_in_cues(issue.get("caption_ids"), issue.get("observed_text"), lookup):
            ids.update(issue["caption_ids"])
    return [lookup[index] for index in sorted(ids)]


def _compact(value):
    return "".join(re.findall(r"[\w]", value, re.UNICODE)).casefold()


def validate_language_claim(result, captions, frame_times, questioned=()):
    """A suspected wording may remain minor; it cannot invent the selling point.

    The model must declare whether unusual wording is itself the hook. If so,
    require corroboration outside that same ASR cue. A retry also cannot simply
    recycle a questioned cue into its title without that corroboration.
    """
    claim = result.get("language_claim")
    if (not isinstance(claim, dict) or type(claim.get("depends_on_unusual_wording")) is not bool
            or not isinstance(claim.get("claims"), list) or len(claim["claims"]) > 3):
        raise ValueError("editorial_language_claim_invalid")
    claims = claim["claims"]
    if claim["depends_on_unusual_wording"] != bool(claims):
        raise ValueError("editorial_language_claim_invalid")
    lookup = {row["id"]: row for row in captions}
    confirmed = set()
    for item in claims:
        if not isinstance(item, dict):
            raise ValueError("editorial_language_claim_invalid")
        ids, expression, support = item.get("caption_ids"), item.get("expression"), item.get("confirmation")
        if (not _observed_in_cues(ids, expression, lookup) or not isinstance(support, dict)):
            raise ValueError("editorial_language_claim_invalid")
        kind, quote = support.get("kind"), support.get("quote")
        if not isinstance(quote, str) or not 2 <= len(quote) <= 300 or _compact(expression) not in _compact(quote):
            raise ValueError("editorial_language_claim_unconfirmed")
        if kind == "explicit_contextual_response":
            other = support.get("caption_ids")
            if (not _observed_in_cues(other, quote, lookup) or set(other) & set(ids)
                    or _compact(quote) == _compact(expression)
                    or min(abs(lookup[i]["start"] - lookup[j]["start"]) for i in ids for j in other) > 15):
                raise ValueError("editorial_language_claim_unconfirmed")
        elif kind == "original_screen_text":
            fi = support.get("frame_indices")
            if (not isinstance(fi, list) or not fi
                    or any(type(i) is not int or not 0 <= i < len(frame_times) for i in fi)
                    or any(not any(lookup[j]["start"] - 2 <= frame_times[i] <= lookup[j]["end"] + 2
                                   for j in ids) for i in fi)):
                raise ValueError("editorial_language_claim_unconfirmed")
        else:
            raise ValueError("editorial_language_claim_unconfirmed")
        confirmed.update(ids)
    focus = result.get("content_focus") or {}
    focus_text = str(focus.get("watchpoint", "")) if isinstance(focus, dict) else ""
    copy = _compact(str(result.get("title_body", "")) + " " + str(result.get("cover_text", "")) + " " + focus_text)
    for row in questioned:
        text = _compact(row["text"])
        if len(text) >= 4 and text in copy and row["id"] not in confirmed:
            raise ValueError("editorial_language_claim_unconfirmed")
    return claim


def minor_reconsideration_feedback(result, captions):
    """Request fresh validation, never turn a false decision into approval."""
    if not isinstance(result, dict) or result.get("ready") is not False:
        return None
    assessment = assessment_for_audit(result, captions)
    if assessment.get("severity") != "minor" or assessment.get("core_meaning_clear") is not True:
        return None
    return {"error": "editorial_minor_subtitle_reconsideration", "editorial_policy_version": EDITORIAL_POLICY_VERSION,
            "subtitle_assessment": assessment, "requires_complete_validation": True,
            "instruction": "你把字幕问题判为少量minor且核心意思清楚，却选择拒绝。按当前策略，这些瑕疵不能单独否决。重新完整阅读相邻字幕和全部上下文、画面，并重新核验标题事实、引用、人物主体、数字、起止和看点。若没有其他实质性问题应ready=true；若仍有其他问题可继续ready=false并给出准确依据。输出完整审稿JSON，不要只修改ready字段。"}


FOCUS_POLICY_PROMPT = """先定义本片具体看点，再判断理解这个看点必需的事实。输出content_focus：format为reaction或other，watchpoint为一句具体看点，essential_facts为1-4项，每项包含fact、caption_ids、frame_indices，至少引用一条真实字幕或一张实际收到的帧。fact应描述证据支持的事实而不是重复看点标签。candidate_anchor_unverified只是未经核验的选片草稿，旧标题、理由和peak都不是事实；发现草稿虚构AI、主体、情绪、成功结果或数字，应主动重新拟定有证据的标题与封面，不能保留错误标题放行。
每项essential_fact须通过必要性反事实检验，并在necessity中简述：将该细节从标题和对话中省去（不是篡改），观众还能理解此片看点吗？若仍能理解，它就是外围细节，不能因出现了数字、人名、品牌或型号就自动列为核心。不要先发现一个疑点，再人为扩张看点或把它塞入封面，使它变成“核心”。相反，如果具体数量、人物关系、否定或结论本身决定了笑点或标题含义，省去就破坏看点，则必须核验，无法确定仍应拒绝；多处/大片识别错误的门槛不因此放松。看点可以准确改写，但不能借改标题掩盖成片里仍然影响理解的核心错误。
观影/reaction须分清被观看视频的内容、主播的反应、背景音及归属未知的声音。对笑声、停顿、表情的判断只能依据实际提供的证据，不要求主播长篇解说、完整复述剧情或与弹幕互动；只有几张抽帧时不能声称看过连续动作或听过笑声。可以保留看点所需的前情和等待，不把正常观看停顿判为故事不完整。未知说话人不等于主播，播放人物的动作、经历或观点不能归给主播。若主播反应无法确认，可以准确描述画面中明确的对象与事件，不能编造反应，也不能把播放视频的剧情完整当成主播反应已经确认。
严格按字幕start/end与frame_times对应时间。frame_context列出每张图前后2秒内的字幕id，只是定位线索，不代表画面能证明说了什么。不得拿后面时段的一张图去证明前面另一话题的字幕错误；没有同时间画面时，不得以“与画面不符”当作拒绝依据。人在做一件事时可以聊别的话题；聊天对象与画面物体不同、前后发生转场或换话题，本身不证明ASR错认。只有存在正面证据的矛盾才能说“字幕将A识别为B”；单纯陌生、不知道专名或没有对应截图只是不确定，须先做必要性检验，不能编造正确台词。
外围英文专名、影片次要人名或无关科普细节不自动成为本片核心事实。将字幕问题判为material时，每项reason须明确指出它改变了哪项essential_fact、标题事实或本片理解；先连读相邻句并排除正常口语省略。不要因一句话省略主语却仍能理解而判严重漏词，不把完全相同的文字或等价数字表达描述为互相冲突。依旧保留至多3处孤立小错的上限；不得把多处乱码或大面积错误隐去，也不能仅靠改变watchpoint掩盖真实的核心数字、主体、关系、否定、结论错误。"""


def independent_reconsideration_feedback(error):
    """Ask for one fresh assessment, never turn a refusal into approval.

    A material label may itself be wrong, and invalid output is not a valid
    content judgment. Both receive the same bounded second look. The rejected
    answer is deliberately omitted from that new request to reduce anchoring.
    """
    if error not in {"editorial_material_subtitle_error", "editorial_review_requires_changes", "editorial_subtitle_assessment_invalid",
                     "editorial_response_invalid", "editorial_review_truncated",
                     "editorial_content_focus_invalid", "editorial_language_claim_invalid",
                     "editorial_language_claim_unconfirmed"}:
        return None
    return {"error": error, "editorial_policy_version": EDITORIAL_POLICY_VERSION,
            "independent_review": True, "requires_complete_validation": True,
            "requires_content_focus": True,
            "instruction": "这是唯一一次完整独立复核。请根据全部原始审稿输入重新确定看点、必要事实、说话人归属、当前字幕和画面，不沿用上一轮结论。输出完整JSON及有真实字幕/画面引用的content_focus；若要通过，必须重新给出准确标题、封面、引用和标签并说明依据，不能只翻转ready。核心错误确实存在时继续拒绝。字幕问题的observed_text必须逐字来自实际引用的1-6个连续id；若格式有误应修正报告，格式错误本身不是内容错误。不得假称听过原音，不将旧ASR差异当作事实错误，也不以不影响看点的外围疑点单独否决。"}


LANGUAGE_CLAIM_PROMPT = """区分“允许保留不影响理解的小错”和“允许拿这个可疑词造梗”：前者不证明后者。不得仅因某句ASR看似通顺、反复识别一致或形成荒诞反差，就把疑似错字、谐音、语义不通的表达写成口误、原话梗、搞笑比分或人物观点。字幕中出现某个词，不证明当事人有意这样说，更不证明是谁说的。尤其不能从“字幕可能错了”转成“错的这句话正好就是笑点”。
每个通过结果都须输出language_claim：depends_on_unusual_wording为布尔值，claims为数组。若标题、封面或content_focus以异常措辞本身为卖点，布尔值必须true且claims至少一项，每项提供expression（字幕中逐字短语）、caption_ids及confirmation。confirmation只接受explicit_contextual_response（15秒内另一组字幕明确围绕同一短语进行解释、纠正或接话；提供caption_ids和包含该短语的逐字quote）或original_screen_text（同时间原画面中独立文字确证该短语；提供frame_indices及quote）。单纯重复、我认真说/哈哈哈等泛泛回应、题材相关截图、两路ASR一致、后加烧录字幕均不是独立确认。没有这类佐证时，不得写该语言梗：改用不依赖可疑字词的明确事实标题和看点；若这样没有独立看点则暂缓。正常行为/画面反差而非字词异常，可以false并claims=[]。
若复核输入含questioned_caption_rows，它仅列出本轮有待核验的真实最终字幕，不提供正确台词或旧结论。不得直接将其中原句复制进标题/封面；确要使用，必须在language_claim中为对应caption_ids给出上述独立确认。可以在核心仍明确、满足少量字幕容错的前提下改拟准确标题，不能用伪造纠正来通过。"""


def review_outcome(reason):
    """Distinguish an unfinished reviewer from a valid editorial rejection."""
    if reason in {"editorial_material_subtitle_error", "editorial_review_requires_changes"}:
        return "content_held"
    if reason in {"source_overlap", "duplicate_video", "duplicate_anchor", "duplicate_job",
                  "live_identity_unverified", "source_range_unverified", "live_room_unverified",
                  "media_not_publishable", "publication_account_changed", "live_media_changed_during_review"}:
        return "publication_held"
    return "review_incomplete"

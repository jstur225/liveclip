from pathlib import Path

from pipeline import subtitle_adjudication as adjudication
from pipeline.core.utils import read_json, write_json


class Recognizer:
    configuration = {"backend": "test-paraformer"}

    def __init__(self):
        self.calls = []

    def __call__(self, source, output, start, end):
        self.calls.append((start, end))
        return [{"startMs": start, "endMs": end, "text": "关于保险和金融，我们有家办合作。"}]


def decision(line, *, before="加办", suggestion="家办", action="repair", source="secondary", quote="家办", **extra):
    return {"u": line["u"], "action": action, "before": before, "suggestion": suggestion,
            "source": source, "source_quote": quote, "reason": "行业列表及原音支持这个写法", **extra}


def receipt(material, decisions):
    return {"result": {"reviewed": [item["u"] for item in material["current"]], "decisions": decisions}}


def test_oversize_window_splits_current_and_prior_without_losing_sentences(tmp_path):
    rows = [{"text": "咨询", "start_time": i*1000, "end_time": i*1000+900} for i in range(4)]
    current = adjudication._source_rows(rows)
    segments = [{"text": "咨询", "startMs": x["startMs"], "endMs": x["endMs"]} for x in current]
    windows = [{"startMs": 0, "endMs": 5000, "coreStartMs": 0, "coreEndMs": 5000,
                "recognition": {"segments": segments}}]
    prior_targeted = [{"u": i, "recognition": {"segments": [{"text": "证" * 1800}]}} for i in range(4)]
    calls = []

    def execute(directory, task_id, instructions, material):
        assert adjudication.input_bytes(instructions, material) <= adjudication.MAX_INPUT_BYTES
        assert material["secondary"] == segments
        assert len(material["prior_targeted"]) == len(material["current"])
        calls.append([x["u"] for x in material["current"]])
        return receipt(material, [])

    adjudication.adjudicate(tmp_path, "topic", current, rows, {"windows": windows}, rows, {},
                            prior_targeted=prior_targeted, execute=execute)
    assert len(calls) > 1 and [u for part in calls for u in part] == list(range(4))


def test_punctuation_evidence_uses_contiguous_context_and_the_aligned_audio():
    line = {"u": 10, "startMs": 1000, "endMs": 2000, "text": "只内，找，不外招。"}
    material = {"prior": [], "context": [
        {"u": 10, "text": line["text"]}, {"u": 11, "text": "都是老学员。"},
    ], "secondary": [
        {"startMs": 500, "endMs": 1010, "text": "这是前一句。"},
        {"startMs": 1010, "endMs": 1950, "text": "只内招不外招，"},
    ]}
    proposed = decision(line, before="只内，找，不外招", suggestion="只内招，不外招", quote="只内招不外招，")
    assert adjudication._supports(proposed, material, line)
    assert adjudication._context_contains("不外招，都是老学员。", material)
    material["context"][1]["u"] = 12
    assert not adjudication._context_contains("不外招，都是老学员。", material)
    assert adjudication._secondary_quote(material, line) == "只内招不外招，"


def test_adjudication_masks_a_nickname_only_with_independent_role_confirmation(tmp_path):
    line = {"u": 0, "startMs": 1000, "endMs": 2000, "text": "感谢石非十2同学。"}
    material = {"current": [line], "context": [line], "secondary": [line], "prior": [], "lexicon": {}}

    def run(allow):
        def execute(_, task, rules, evidence):
            if task.endswith("-names-verify"):
                assert evidence["proposedCorrections"][0]["evidenceType"] == "person_name"
                return {"sessionId": "independent", "result": {
                    "approved": [0] if allow else [],
                    "unresolved": [] if allow else [{"correctionId": 0, "reason": "角色不明确"}]}}
            return {**receipt(evidence, [decision(line, before="石非十2", suggestion="xx",
                                                  source="person_name", quote=line["text"])]),
                    "sessionId": "producer"}

        proposed, = adjudication._request(tmp_path, "topic", material, execute)
        return adjudication._supports(proposed, material, line)

    assert run(True)
    assert not run(False)


def test_topic_refinement_updates_only_the_matching_highlight_line(tmp_path):
    from pipeline.subtitle_resolution import _highlight

    row = {"index": 7, "highlightContent": "[00:00:10] 充满。信心\n[00:00:12] 充满。信心"}
    candidate = {"hook": {"startUtteranceIndex": 3, "endUtteranceIndex": 4}}
    changes = {4: {"before": "充满。信心", "after": "充满，信心", "timestamp": "00:00:12"}}
    assert _highlight(row, candidate, changes) == "[00:00:10] 充满。信心\n[00:00:12] 充满，信心"


def test_mother_adjudicates_full_audio_and_reuses_complete_receipts(tmp_path):
    media = tmp_path / "source.mp4"
    media.write_bytes(b"source")
    recognizer = Recognizer()
    utterance = {"start_time": 4000, "end_time": 5500, "text": "我们有加办合作。", "words": []}
    source = {"result": {"utterances": [utterance]}}
    manifest = {"sourcePath": str(media), "artifacts": {"mediaDurationMs": 35000}}

    def execute(directory, task, rules, material):
        return receipt(material, [decision(material["current"][0])])

    report = adjudication.mother(tmp_path, manifest, source, source, {}, recognizer=recognizer, execute=execute)
    assert recognizer.calls == [(0, 32000), (28000, 35000)]
    assert report["corrections"][0]["after"] == "家办"
    decided = read_json(tmp_path / adjudication.MOTHER_SOURCE)["result"]["utterances"][0]
    assert decided["text"] == "我们有家办合作。"
    assert (decided["start_time"], decided["end_time"]) == (4000, 5500)
    assert source["result"]["utterances"][0]["text"] == "我们有加办合作。"

    def no_second_adjudication(*args):
        raise AssertionError("valid completed mother result should be reused")

    assert adjudication.mother(tmp_path, manifest, source, source, {}, recognizer=recognizer,
                                execute=no_second_adjudication) == report
    assert len(recognizer.calls) == 2


def test_topic_does_not_overturn_mother_by_repeating_old_asr(tmp_path):
    row = {"start_time": 10000, "end_time": 12000, "text": "我们有家办合作。", "words": []}
    first = {"result": {"utterances": [{**row, "text": "我们有加办合作。"}]}}
    write_json(tmp_path / adjudication.SOURCE_BACKUP, first)
    write_json(tmp_path / adjudication.MOTHER_SOURCE, {"result": {"utterances": [row]}})
    write_json(tmp_path / adjudication.MOTHER_REPORT, {"issues": [], "corrections": [
        {"u": 0, "action": "repair", "after": "家办", "source_quote": "保险和金融", "reason": "语境指向家办"}]})
    write_json(tmp_path / adjudication.SECONDARY, {"durationMs": 30000, "source": "media", "windows": [
        {"startMs": 0, "endMs": 30000, "coreStartMs": 0, "coreEndMs": 30000,
         "recognition": {"segments": [{"startMs": 10000, "endMs": 12000, "text": "我们有加班合作。"}]}}]})

    def execute(directory, task, rules, material):
        return receipt(material, [decision(material["current"][0], before="家办", suggestion="加班", quote="加班")])

    current = {"index": 2, "content": "[00:00:10] 我们有家办合作。"}
    candidate = {"startUtteranceIndex": 0, "endUtteranceIndex": 0}
    report = adjudication.refine_topic(tmp_path, {"sourcePath": str(tmp_path / "video.mp4")}, candidate,
                                      current, execute=execute)
    assert report["afterContent"] == current["content"]
    assert not report["corrections"] and len(report["issues"]) == 1


def test_targeted_recognition_must_answer_question_before_repair(tmp_path):
    recognizer = Recognizer()
    row = {"start_time": 10000, "end_time": 12000, "text": "我们有加办合作。"}
    current = [{"u": 0, "startMs": 10000, "endMs": 12000, "text": row["text"]}]
    secondary = {"source": "media", "durationMs": 30000, "windows": [
        {"startMs": 0, "endMs": 30000, "coreStartMs": 0, "coreEndMs": 30000,
         "recognition": {"segments": [{"startMs": 10000, "endMs": 12000, "text": "我们有加班合作。"}]}}]}

    def execute(directory, task, rules, material):
        line = material["current"][0]
        if "targeted" in material:
            assert material["openQuestion"]["before"] == "加办"
            return receipt(material, [decision(line, source="targeted")])
        return receipt(material, [decision(line, action="retry", source="", quote="")])

    report = adjudication.adjudicate(tmp_path, "topic", current, [row], secondary, [row], {},
                                     source=Path("source.mp4"), recognizer=recognizer, execute=execute)
    assert recognizer.calls == [(5000, 17000)]
    assert len(report["targeted"]) == 1
    assert report["corrections"][0]["after"] == "家办" and not report["issues"]


def test_homophone_context_spans_adjacent_windows(tmp_path):
    utterances = [
        {"start_time": 24000, "end_time": 26000, "text": "或者你做的是保险金融加办等等。"},
        {"start_time": 48000, "end_time": 50000, "text": "比如说加办，我们是有合作的。"},
    ]
    secondary = {"durationMs": 60000, "windows": [
        {"coreStartMs": 0, "coreEndMs": 30000, "startMs": 0, "endMs": 32000,
         "recognition": {"segments": [{"startMs": 24000, "endMs": 26000, "text": utterances[0]["text"]}]}},
        {"coreStartMs": 30000, "coreEndMs": 60000, "startMs": 28000, "endMs": 60000,
         "recognition": {"segments": [{"startMs": 48000, "endMs": 50000, "text": "比如说加班，我们是有合作的。"}]}},
    ]}

    def execute(directory, task, rules, material):
        assert [line["u"] for line in material["context"]] == [0, 1]
        return receipt(material, [decision(material["current"][0], source="context", quote="保险金融加办")])

    current = adjudication._source_rows(utterances)
    report = adjudication.adjudicate(tmp_path, "mother", current, utterances, secondary, utterances, {}, execute=execute)
    assert [(edit["u"], edit["after"]) for edit in report["corrections"]] == [(0, "家办"), (1, "家办")]
    assert not report["issues"]


def test_existing_targeted_evidence_can_close_unresolved_connector(tmp_path):
    utterances = [{"start_time": 41000, "end_time": 45000, "text": "以下我花了几百万。"}]
    segments = [{"startMs": 39500, "endMs": 41400, "text": "等等等等一下。"},
                {"startMs": 41500, "endMs": 45000, "text": "我花了几百万。"}]
    secondary = {"durationMs": 60000, "windows": [
        {"coreStartMs": 30000, "coreEndMs": 60000, "startMs": 28000, "endMs": 60000,
         "recognition": {"segments": segments}},
    ]}

    def execute(directory, task, rules, material):
        assert material["prior_targeted"] == segments
        line = material["current"][0]
        return receipt(material, [decision(line, before="以下", suggestion="一下", source="prior_targeted", quote="一下。")])

    current = adjudication._source_rows(utterances)
    report = adjudication.adjudicate(tmp_path, "topic", current, utterances, secondary, utterances, {},
                                     prior_targeted=[{"u": 0, "recognition": {"segments": segments}}], execute=execute)
    assert report["corrections"][0]["after"] == "一下"
    assert not report["issues"] and not report["targeted"]


def test_approved_terms_are_applied_without_model_proposal_and_clear_style_doubts(tmp_path):
    utterances = [{"start_time": 1000, "end_time": 3000, "text": "他最近问她，Ta也听到了。"}]
    secondary = {"durationMs": 30000, "windows": [{"coreStartMs": 0, "coreEndMs": 30000,
        "startMs": 0, "endMs": 30000, "recognition": {"segments": [{"startMs": 1000, "endMs": 3000,
            "text": "他最近问她，它也听到了。"}]}}]}

    def execute(directory, task, rules, material):
        line = material["current"][0]
        return receipt(material, [decision(line, before="Ta", suggestion="它", action="listen", quote="它")])

    current = adjudication._source_rows(utterances)
    lexicon = {"他": "Ta", "她": "Ta", "它": "Ta", "最": "zui"}
    report = adjudication.adjudicate(tmp_path, "mother", current, utterances, secondary, utterances, lexicon,
                                     execute=execute)
    assert [item["source"] for item in report["corrections"]] == ["lexicon"] * 3
    assert adjudication._replace(current[0]["text"], report["corrections"]) == "Tazui近问Ta，Ta也听到了。"
    assert not report["issues"]

    current[0]["humanEdited"] = True
    protected = adjudication.adjudicate(tmp_path, "topic", current, utterances, secondary, utterances, lexicon,
                                        execute=execute)
    assert not protected["corrections"] and not protected["issues"]


def test_missed_aligned_term_cannot_disappear_into_reviewed(tmp_path):
    current = [{"u": 0, "startMs": 5390, "endMs": 7850, "text": "我自己本人是私刑克户啊。"}]
    first = [{"start_time": 5390, "end_time": 7850, "text": "我自己本人是私航客户啊。"}]
    utterances = [{**first[0], "text": current[0]["text"]}]
    quote = "我讲了我自己本人是私行客户啊，"
    secondary = {"durationMs": 30000, "windows": [{"coreStartMs": 0, "coreEndMs": 30000,
        "startMs": 0, "endMs": 30000, "recognition": {"segments": [{"startMs": 4870, "endMs": 8090,
            "text": quote}]}}]}

    def silent(directory, task, rules, material):
        assert material["evidenceCandidates"][0]["before"] == "私刑克户"
        assert material["evidenceCandidates"][0]["suggestion"] == "私行客户"
        return receipt(material, [])

    protected = {"行客": "刑克", "私行客户": "私行客户"}
    missed = adjudication.adjudicate(tmp_path, "topic", current, first, secondary, utterances, protected,
                                     execute=silent)
    assert not missed["corrections"] and missed["issues"][0]["suggestion"] == "私行客户"

    def resolve(directory, task, rules, material):
        if "sameTextQuestions" not in material:
            return receipt(material, [])
        assert task.startswith("subtitle-topic-coverage-")
        assert len(material["evidenceCandidates"]) == 1
        return receipt(material, [decision(current[0], before="私刑克户", suggestion="私行客户", quote=quote)])

    fixed = adjudication.adjudicate(tmp_path, "topic", current, first, secondary, utterances, protected,
                                    execute=resolve)
    assert fixed["corrections"][0]["after"] == "私行客户" and not fixed["issues"]

    def follow_dictionary(directory, task, rules, material):
        assert "evidenceCandidates" not in material
        return receipt(material, [])

    conflict = adjudication.adjudicate(tmp_path, "mother", current, first, secondary, utterances, {"行客": "刑克"},
                                       execute=follow_dictionary)
    assert not conflict["corrections"] and not conflict["issues"]
    assert conflict["lexiconConflicts"][0]["lexiconConflict"][0]["recognizedTerm"] == "行客"


def test_same_text_review_closes_confirmed_term_but_preserves_real_audio_dispute(tmp_path):
    utterances = [
        {"start_time": 2000, "end_time": 3000, "text": "年轻人已经开始断亲了。"},
        {"start_time": 3100, "end_time": 4500, "text": "他们选择不再跟亲戚往来。"},
        {"start_time": 5000, "end_time": 6000, "text": "然后按这个价格拍一下。"},
        {"start_time": 7000, "end_time": 8000, "text": "我们继续。"},
    ]
    secondary = {"durationMs": 30000, "windows": [{"coreStartMs": 0, "coreEndMs": 30000,
        "startMs": 0, "endMs": 30000, "recognition": {"segments": [
            {"startMs": 2000, "endMs": 3000, "text": "年轻人已经开始断清了。"},
            {"startMs": 5000, "endMs": 6000, "text": "然后按这个价格拍下。"},
        ]}}]}
    current = adjudication._source_rows(utterances)
    confirmed = decision(current[0], action="listen", before="断亲", suggestion="断亲", source="context",
                         quote="不再跟亲戚往来")
    ambiguous = decision(current[2], action="listen", before="拍一下", suggestion="拍一下", quote="价格拍下")
    ambiguous["reason"] = "两种写法都符合下单语境，无法确定是否说了“一”。"

    def execute(directory, task, rules, material):
        if "sameTextQuestions" not in material:
            return receipt(material, [confirmed, ambiguous])
        assert [item["u"] for item in material["current"]] == [0, 2]
        assert material["sameTextQuestions"] == [confirmed, ambiguous]
        return receipt(material, [{**confirmed, "action": "keep"}, ambiguous])

    report = adjudication.adjudicate(tmp_path, "topic", current, utterances, secondary, utterances, {},
                                     execute=execute)
    assert [(item["u"], item["after"]) for item in report["retained"]] == [(0, "断亲")]
    assert [(item["u"], item["reason"]) for item in report["issues"]] == [(2, ambiguous["reason"])]
    assert not report["corrections"]


def test_same_text_keep_without_verified_evidence_does_not_clear_doubt(tmp_path):
    utterances = [{"start_time": 1000, "end_time": 3000, "text": "年轻人开始断亲。"}]
    secondary = {"durationMs": 30000, "windows": [{"coreStartMs": 0, "coreEndMs": 30000,
        "startMs": 0, "endMs": 30000, "recognition": {"segments": [
            {"startMs": 1000, "endMs": 3000, "text": "年轻人开始断清。"}]}}]}
    current = adjudication._source_rows(utterances)
    original = decision(current[0], action="listen", before="断亲", suggestion="断亲", quote="断清")

    def execute(directory, task, rules, material):
        if "sameTextQuestions" in material:
            return receipt(material, [{**original, "action": "keep", "source_quote": "断亲"}])
        return receipt(material, [original])

    report = adjudication.adjudicate(tmp_path, "mother", current, utterances, secondary, utterances, {},
                                     execute=execute)
    assert not report["retained"]
    assert len(report["issues"]) == 1 and report["issues"][0]["reason"] == original["reason"]

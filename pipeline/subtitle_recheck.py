"""Selected audio re-recognition and a separate, resumable subtitle doubt column."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import copy
import os
from pathlib import Path
import time
import uuid

from .core.asr_surface import suspicious_internal_stop_fragments
from .core.job import job_dir, read_manifest, update_manifest
from .core.utils import ms_to_clock, read_json, write_json
from .correction_lexicon import CorrectionLexiconClient
from .isolated_agent import IsolatedAgentError, fingerprint, run_task
from .speech_activity import _fingerprint_path
from .subtitle_asr import ParaformerRecognizer, SubtitleAsrError, file_signature, normalize_recognition
from .subtitle_reader import align_content, parse_approved_content
from .topic_agent import source_fingerprint
from .topic_review import load_report

POLICY = {"version": 1, "enabled": True, "backend": "local-paraformer-v1",
          "windowMs": 30000, "contextMs": 2000}
REPORT_JSON = "subtitle-recheck-report.json"
COL_DOUBTS = "ai字幕疑点"
ROW_KEY = "aiSubtitleDoubts"
PENDING_TEXT = "尚未执行音频二次识别"
PUNCTUATION_EVIDENCE = "subtitle_surface"
INSTRUCTIONS = """核对直播切片字幕。本任务只找字词疑点，不改写正文，不改变选题和时间轴。
original是当前字幕，secondary是独立Paraformer音频识别，后者也可能识别错误。
逐句检查同音近音、专业术语、人名昵称、数字、否定、漏字和语义角色。
两份转写相同仍要检查不合理词义。纯标点或空格变化不列为疑点。
不要把口吃、重复、口头禅或人工删除的句子当作错字补回。
confirmedTerms仅为已确认词表，不得据此虚构未听到的内容。
confirmedTerms的纠正词是用户批准的展示规范；得八ji、七脉lun、gong、Ta和xx等写法不能因拼音或数字形式报疑点。
整项差异仅涉及已批准词对时交给程序按词表处理，不反复要求核听字形。
能确定为学员、来访者、助教或评论区昵称的人物称呼统一匿名xx；只定位姓名，不猜正确用字。
固定老师/IP称呼遵循词表；不能确认是姓名还是普通衔接词时保留疑点。
audioWindow标明本次核听范围，original里的长句可能延续到窗口之外，不能把窗口外的内容当漏字。
intentionalOmissions是人工已经删除的源字幕，不能建议补回这些内容。
只为original列出的U编号返回疑点。originalQuote必须是该句连续原话，
secondaryQuote必须是secondary某段连续原话，segmentIndex填对应段的编号。
同稿疑点也给出二次转写中的相关引语。无法确认建议词时suggestion填空字符串。
reason解释差异或可疑原因，始终作为待核听建议，不能宣称已经人工确认。
返回JSON，reviewedIndexes逐项列出所有original编号且顺序一致：
{"reviewedIndexes":[编号],"issues":[{"utteranceIndex":编号,"originalQuote":"当前稿引语",
"secondaryQuote":"二次识别引语","segmentIndex":段编号,"suggestion":"建议写法或空",
"reason":"具体原因"}]}。逐句检查后确无疑点才返回空issues数组。"""


class SubtitleRecheckError(RuntimeError):
    pass


def enabled(manifest: dict) -> bool:
    policy = manifest.get("subtitleRecheck") or {}
    if not policy.get("enabled"):
        return False
    if policy != POLICY:
        raise SubtitleRecheckError("字幕二次识别契约不支持，请使用已登记的v1配置")
    return True


@contextmanager
def _lock(directory: Path, *, name=".subtitle-recheck.lock"):
    path = directory / name
    token = uuid.uuid4().hex
    if path.exists() and time.time() - path.stat().st_mtime > 7200:
        path.unlink(missing_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise SubtitleRecheckError("字幕二次识别已有任务执行，请稍后重试") from None
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token)
    try:
        yield
    finally:
        if path.exists() and path.read_text(encoding="utf-8") == token:
            path.unlink()


def _source_signature(source: Path) -> list[dict]:
    if source.is_file():
        return [file_signature(source)]
    files = sorted(path for path in source.rglob("*") if path.is_file())
    if not files:
        raise SubtitleRecheckError("字幕二次识别源素材不存在或为空")
    return [file_signature(path) for path in files]


def _selected_rows(rows: list[dict], report: dict, *, include_pending: bool = False) -> list[dict]:
    from .topic_review import eligible_topic_indexes
    indexes = eligible_topic_indexes(report.get("batchId"), report)
    statuses = {"待选", "选中"} if include_pending else {"选中"}
    selected = [row for row in rows if int(row["index"]) in indexes and row.get("status") in statuses]
    if len({int(row["index"]) for row in rows}) != len(rows):
        raise SubtitleRecheckError("字幕二次识别的选题序号重复")
    if not indexes <= {int(row["index"]) for row in rows}:
        raise SubtitleRecheckError("字幕二次识别缺少审核通过项")
    return selected


def _content_fingerprint(rows: list[dict], report: dict, *, include_pending: bool = False) -> str:
    return fingerprint([{"index": int(row["index"]), "content": row.get("content"), "uRange": row.get("uRange")}
                        for row in _selected_rows(rows, report, include_pending=include_pending)])


def _row_fingerprints(rows: list[dict], indexes: set[int]) -> dict:
    return {str(int(row["index"])): fingerprint({"content": row.get("content"), "uRange": row.get("uRange")})
            for row in rows if int(row["index"]) in indexes}


def _runtime_settings() -> dict:
    return {key: os.environ.get(key, "") for key in (
        "LIVECLIP_SUBTITLE_RECHECK_MODEL_DIR", "LIVECLIP_SUBTITLE_RECHECK_DEVICE",
        "SENSEVOICE_VAD_MODEL_DIR", "SENSEVOICE_PUNC_MODEL_DIR")}


def audio_windows(utterances: list[dict], duration_ms: int) -> list[dict]:
    """Fixed source windows cover ASR gaps and are shared by overlapping topics."""
    windows = []
    first = int(utterances[0]["start_time"]) // POLICY["windowMs"] * POLICY["windowMs"]
    for start in range(first, duration_ms, POLICY["windowMs"]):
        end = min(duration_ms, start + POLICY["windowMs"])
        windows.append({"coreStartMs": start, "coreEndMs": end,
                        "startMs": max(0, start - POLICY["contextMs"]),
                        "endMs": min(duration_ms, end + POLICY["contextMs"])})
    return windows


def validate_comparison(result: dict, original: list[dict], secondary: list[dict]) -> list[dict]:
    expected = [row["index"] for row in original]
    if result.get("reviewedIndexes") != expected or not isinstance(result.get("issues"), list):
        raise SubtitleRecheckError("字幕比对没有逐句覆盖当前窗口")
    by_index = {row["index"]: row for row in original}
    issues = []
    for raw in result["issues"]:
        if not isinstance(raw, dict):
            raise SubtitleRecheckError("字幕疑点必须是对象")
        index, segment = raw.get("utteranceIndex"), raw.get("segmentIndex")
        if (type(index) is not int or index not in by_index or type(segment) is not int
                or not 0 <= segment < len(secondary)):
            raise SubtitleRecheckError("字幕疑点引用越界")
        fields = ("originalQuote", "secondaryQuote", "suggestion", "reason")
        if any(not isinstance(raw.get(key), str) for key in fields):
            raise SubtitleRecheckError("字幕疑点文字字段无效")
        before, after = raw["originalQuote"].strip(), raw["secondaryQuote"].strip()
        if (not before or before not in by_index[index]["text"]
                or not after or after not in secondary[segment]["text"]
                or len(raw["reason"].strip()) < 4):
            raise SubtitleRecheckError("字幕疑点引语不在原稿或二次识别中")
        issues.append({"utteranceIndex": index, "startMs": by_index[index]["startMs"],
                       "endMs": by_index[index]["endMs"],
                       **{key: raw[key].strip() for key in fields},
                       "audioEvidence": secondary[segment]})
    return issues


def recognize_window(directory, source, source_id, window, recognizer):
    """Share source/model/window audio evidence between formal and draft work."""
    folder = directory / "subtitle-recheck"
    folder.mkdir(parents=True, exist_ok=True)
    material = {"source": source_id, "window": window, "recognizer": recognizer.configuration}
    key = fingerprint(material)
    cache = folder / (key + ".json")
    if cache.exists():
        saved = read_json(cache)
        if saved.get("inputFingerprint") == key and all(saved.get(k) == v for k, v in material.items()):
            return normalize_recognition(saved["recognition"], window["startMs"], window["endMs"]), cache
    # A new-style batch may already have a valid full-mother secondary pass.
    full_path = directory / "secondary-full-transcript.json"
    if full_path.exists():
        full = read_json(full_path)
        if full.get("source") == source_id and full.get("recognizer") == recognizer.configuration:
            for item in full.get("windows", []):
                if all(item.get(k) == v for k, v in window.items()):
                    result = normalize_recognition(item["recognition"], window["startMs"], window["endMs"])
                    write_json(cache, {"inputFingerprint": key, **material, "recognition": result})
                    return result, cache
    audio = folder / (key + ".wav")
    try:
        result = normalize_recognition(recognizer(source, audio, window["startMs"], window["endMs"]),
                                       window["startMs"], window["endMs"])
    finally:
        audio.unlink(missing_ok=True)
    write_json(cache, {"inputFingerprint": key, **material, "recognition": result})
    return result, cache


def doubt_text(item: dict) -> str:
    if item["status"] == "failed":
        return ("音频二次识别或比对失败，尚未完成。请重试本批次字幕二次识别。\n原因："
                + item.get("errorReason", "任务未完成"))
    issues = item["issues"]
    blocked = sum(bool(issue.get("reviewBlock")) for issue in issues)
    references = sum(issue.get("reviewKind") == "reference" and not issue.get("reviewBlock")
                     for issue in issues)
    listen = len(issues) - blocked - references
    corrected = len(item.get("automaticCorrections", []))
    prefix = f"自动修正{corrected}项｜" if corrected else ""
    reviewed = len(item.get("manualCorrections", []))
    if reviewed:
        prefix += f"复核修正{reviewed}项｜"
    count = "".join(digit + "\ufe0f\u20e3" for digit in str(listen))
    summary = prefix + (f"待核听 {count} 处" if listen else "无待核听项")
    if references:
        summary += f"｜待查资料 {references} 处"
    if blocked:
        summary += f"｜待校验 {blocked} 处"
    if not issues:
        return summary
    lines = [summary]
    for issue in issues:
        stamp = ms_to_clock(issue["startMs"], with_ms=False)
        quote = f"[{stamp}] 原稿“{issue['originalQuote']}”"
        if issue["secondaryQuote"]:
            quote += f"｜二次识别“{issue['secondaryQuote']}”"
        lines.extend(["", quote,
                      "建议：" + (issue["suggestion"] or "无法确认，需核听"), "原因：" + issue["reason"]])
        if issue.get("reviewBlock"):
            lines[-2] = "待校验：" + issue["reviewBlock"]
        elif issue.get("reviewKind") == "reference":
            lines[-2] = "待查资料"
    return "\n".join(lines)


def _failure(error: Exception) -> dict:
    safe = isinstance(error, (SubtitleRecheckError, SubtitleAsrError, IsolatedAgentError))
    return {"status": "failed", "errorType": type(error).__name__,
            "errorReason": str(error) if safe else type(error).__name__}


def _controller_issues(batch_id: str, review: dict) -> dict:
    from .topic_review import controller_selection
    decision = controller_selection(batch_id, review)
    if not decision or not decision.get("listeningIssues"):
        return {}
    directory = job_dir(batch_id)
    source = read_json(directory / "semantic-source.json")["result"]["utterances"]
    candidate = review["items"][0]["effectiveCandidate"]
    issues = []
    for issue in decision["listeningIssues"]:
        index = issue["utteranceIndex"]
        if (not candidate["startUtteranceIndex"] <= index <= candidate["endUtteranceIndex"]
                or issue["originalQuote"] not in source[index]["text"]):
            raise SubtitleRecheckError("总控核听疑点与原字幕不匹配")
        issues.append({**issue, "startMs": source[index]["start_time"], "evidenceSource": "controller"})
    return {decision["topicIndex"]: issues}


def artifact_is_current(batch_id: str, rows: list[dict] | None = None, *, require_resolution: bool = True) -> bool:
    directory = job_dir(batch_id)
    path = directory / REPORT_JSON
    if not path.exists():
        return False
    try:
        manifest = read_manifest(batch_id)
        report = read_json(path)
        review = load_report(batch_id)
        rows = rows if rows is not None else read_json(directory / "feishu-rows.json")["rows"]
        from .isolated_topics import human_review_required
        include_pending = human_review_required(manifest)
        expected = {int(row["index"]) for row in _selected_rows(rows, review, include_pending=include_pending)}
        covered = {item["index"] for item in report["items"]}
        controller_issues = _controller_issues(batch_id, review)
        if any([issue for issue in item["issues"] if issue.get("evidenceSource") == "controller"]
               != controller_issues.get(item["index"], []) for item in report["items"]):
            return False
        current_content = report.get("contentFingerprint") == _content_fingerprint(rows, review)
        coverage_current = covered == expected
        if include_pending:
            current_content = all(report.get("rowFingerprints", {}).get(key) == value
                                  for key, value in _row_fingerprints(rows, expected).items())
            from .topic_review import eligible_topic_indexes
            approved = eligible_topic_indexes(batch_id, review)
            coverage_current = expected <= covered <= approved
        from .subtitle_resolution import RULES_FP as resolution_fp
        from .subtitle_adjudication import enabled as adjudication_enabled, refinement_fingerprint
        if adjudication_enabled(manifest):
            highlights = {int(row["index"]): row.get("highlightContent", "") for row in rows}
            if (report.get("refinementFingerprint") != refinement_fingerprint(directory)
                    or any(item.get("afterHighlightContent", item.get("beforeHighlightContent")) != highlights.get(item["index"])
                           for item in report["items"] if item["index"] in expected)
                    or report.get("resolutionRulesFingerprint") != resolution_fp):
                return False
        return (report.get("version") == 1 and report.get("status") == "complete"
                and report.get("policy") == manifest.get("subtitleRecheck") == POLICY
                and report.get("includePending", False) == include_pending
                and current_content and coverage_current
                and report.get("reviewFingerprint") == fingerprint(review)
                and report.get("sourceSignature") == _source_signature(Path(manifest["sourcePath"]))
                and report.get("semanticFingerprint") == source_fingerprint(
                    read_json(directory / "semantic-source.json")["result"]["utterances"])
                and report.get("comparisonRulesFingerprint") == fingerprint(INSTRUCTIONS)
                and report.get("runtimeSettings") == _runtime_settings()
                and (not require_resolution or report.get("resolutionRulesFingerprint") == resolution_fp)
                and all(file_signature(Path(entry["path"])) == entry
                        for entry in report.get("recognizer", {}).get("files", []))
                and len(report["items"]) == len(covered)
                and all(item["status"] == "complete" for item in report["items"]))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def publication_is_current(batch_id: str) -> bool:
    directory = job_dir(batch_id)
    path = directory / "subtitle-recheck-publish-audit.json"
    if not path.exists():
        return False
    try:
        audit = read_json(path)
        report = read_json(directory / REPORT_JSON)
        return audit.get("reportFingerprint") == fingerprint(report)
    except (OSError, ValueError):
        return False


def run(batch_id: str, *, rows: list[dict] | None = None, recognizer=None,
        execute=run_task, lexicon_client=None) -> dict:
    directory = job_dir(batch_id)
    with _lock(directory):
        return _run(batch_id, rows=rows, recognizer=recognizer, execute=execute,
                    lexicon_client=lexicon_client)


def _run(batch_id: str, *, rows, recognizer, execute, lexicon_client) -> dict:
    directory = job_dir(batch_id)
    manifest = read_manifest(batch_id)
    if not enabled(manifest):
        raise SubtitleRecheckError("本批次未登记字幕二次识别契约")
    rows = copy.deepcopy(rows if rows is not None else read_json(directory / "feishu-rows.json")["rows"])
    if recognizer is None and artifact_is_current(batch_id, rows, require_resolution=False):
        report = read_json(directory / REPORT_JSON)
        if artifact_is_current(batch_id, rows):
            return report
        return _resolve_saved(batch_id, rows=rows, execute=execute, lexicon_client=lexicon_client)
    local_path = directory / "feishu-rows.json"
    local_before = local_path.read_bytes() if local_path.exists() else None
    review = load_report(batch_id)
    from .isolated_topics import human_review_required
    include_pending = human_review_required(manifest)
    selected = _selected_rows(rows, review, include_pending=include_pending)
    utterances = read_json(directory / "semantic-source.json")["result"]["utterances"]
    source = Path(manifest["sourcePath"])
    candidates = {item["topicIndex"]: item["effectiveCandidate"] for item in review["items"]}
    report = {"version": 1, "batchId": batch_id, "policy": POLICY,
              "contentFingerprint": _content_fingerprint(rows, review, include_pending=include_pending),
              "includePending": include_pending,
              "rowFingerprints": _row_fingerprints(selected, {int(row["index"]) for row in selected}),
              "reviewFingerprint": fingerprint(review), "semanticFingerprint": source_fingerprint(utterances),
              "sourceSignature": _source_signature(source), "items": [], "status": "running"}
    report.update(comparisonRulesFingerprint=fingerprint(INSTRUCTIONS), runtimeSettings=_runtime_settings())
    previous_report = read_json(directory / REPORT_JSON) if (directory / REPORT_JSON).exists() else {}
    if previous_report.get("semanticFingerprint") == report["semanticFingerprint"]:
        report["autoCorrectionHistory"] = previous_report.get("autoCorrectionHistory", [])
    from .subtitle_adjudication import enabled as adjudication_enabled
    if adjudication_enabled(manifest):
        _refine_adjudicated_topics(directory, manifest, candidates, selected, report, previous_report,
                                  recognizer, execute)
        return _save_result(batch_id, report, rows, local_before, utterances, review)
    folder = directory / "subtitle-recheck"
    folder.mkdir(exist_ok=True)
    lexicon = None
    reused_indexes = set()
    try:
        recognizer = recognizer if recognizer is not None else ParaformerRecognizer()
        lexicon = (lexicon_client or CorrectionLexiconClient.from_config()).fetch()
        report["recognizer"] = recognizer.configuration
        report["lexiconFingerprint"] = lexicon.fingerprint
        source_id = _fingerprint_path(source)
        report["sourceIdentity"] = source_id
        from .subtitle_resolution import RULES_FP as resolution_fp
        can_resume = (previous_report.get("status") == "failed"
                      and previous_report.get("includePending", False) == include_pending
                      and previous_report.get("resolutionRulesFingerprint") == resolution_fp
                      and all(previous_report.get(key) == report.get(key) for key in (
                          "policy", "contentFingerprint", "reviewFingerprint", "semanticFingerprint",
                          "sourceSignature", "comparisonRulesFingerprint", "runtimeSettings",
                          "recognizer", "lexiconFingerprint", "sourceIdentity")))
        completed = {item["index"]: item for item in previous_report.get("items", [])
                     if item["status"] == "complete"} if can_resume else {}
        duration = int(manifest.get("artifacts", {}).get("mediaDurationMs")
                       or manifest.get("artifacts", {}).get("durationMs") or utterances[-1]["end_time"])
        windows = audio_windows(utterances, duration)
        for row in selected:
            index = int(row["index"])
            if index in completed and completed[index].get("afterContent") == row["content"]:
                report["items"].append(copy.deepcopy(completed[index]))
                reused_indexes.add(index)
                print(f"[字幕二次识别] D{index}，复用已完成复核", flush=True)
                continue
            from .review_draft_handoff import formal_item
            draft_item = formal_item(directory, row, utterances, recognizer, lexicon.fingerprint)
            if draft_item is not None:
                report["items"].append(draft_item)
                print(f"[字幕二次识别] D{index}复用人工认可草稿的逐句比对证据，直接修正字幕", flush=True)
                continue
            print(f"[字幕二次识别] D{index}，共{len(selected)}条", flush=True)
            item = {"index": index, "status": "running", "issues": [], "windows": []}
            report["items"].append(item)
            try:
                candidate = candidates[index]
                aligned = align_content(parse_approved_content(row["content"], clip_index=index), utterances,
                    start=candidate["startUtteranceIndex"], end=candidate["endUtteranceIndex"], clip_index=index)
                reviewed = []
                clip_start = utterances[candidate["startUtteranceIndex"]]["start_time"]
                clip_end = utterances[candidate["endUtteranceIndex"]]["end_time"]
                retained = {part["utteranceIndex"] for part in aligned}
                for window in windows:
                    if window["coreEndMs"] <= clip_start or window["coreStartMs"] >= clip_end:
                        continue
                    (directory / ".subtitle-recheck.lock").touch()
                    parts = [part for part in aligned
                             if part["startMs"] < window["coreEndMs"] and part["endMs"] > window["coreStartMs"]]
                    has_subtitles = bool(parts)
                    if not parts:
                        # ASR can omit speech between its known lines. Give the
                        # comparison an adjacent retained line to locate such a doubt.
                        parts = [min(aligned, key=lambda part: abs(part["startMs"] - window["coreStartMs"]))]
                    original = [{"index": part["utteranceIndex"], "text": part["approvedText"],
                                 "startMs": part["startMs"], "endMs": part["endMs"]}
                                for part in parts]
                    recognition, cache = recognize_window(directory, source, source_id, window, recognizer)
                    secondary = recognition["segments"]
                    if recognition["silenceConfirmed"]:
                        if has_subtitles:
                            for part in original:
                                item["issues"].append({"utteranceIndex": part["index"], "startMs": part["startMs"],
                                    "endMs": part["endMs"], "originalQuote": part["text"],
                                    "secondaryQuote": "FSMN-VAD未检出人声", "suggestion": "",
                                    "reason": "原稿时间范围包含字幕，但独立核查未检出人声，请核听或检查定位。",
                                    "audioEvidence": {**window, **recognition}})
                        reviewed.extend(part["index"] for part in original)
                        item["windows"].append({**window, "asrCache": cache.name, "silenceConfirmed": True,
                                                "reviewedIndexes": [part["index"] for part in original]})
                        continue
                    relevant = "".join(part["text"] for part in [*original, *secondary])
                    omitted = [{"index": number, "text": utterances[number]["text"]}
                               for number in range(candidate["startUtteranceIndex"], candidate["endUtteranceIndex"] + 1)
                               if number not in retained and utterances[number]["start_time"] < window["endMs"]
                               and utterances[number]["end_time"] > window["startMs"]]
                    material = {"original": original, "secondary": secondary, "audioWindow": window,
                                "intentionalOmissions": omitted,
                                "confirmedTerms": {k: v for k, v in lexicon.known.items() if k in relevant or v in relevant}}
                    task = "subtitle-compare-" + fingerprint(material)[:32]
                    receipt = execute(directory, task, INSTRUCTIONS, material)
                    try:
                        issues = validate_comparison(receipt["result"], original, secondary)
                    except SubtitleRecheckError as error:
                        receipt = execute(directory, task + "-schema2", INSTRUCTIONS,
                            {**material, "previousResult": receipt["result"], "validationError": str(error)})
                        issues = validate_comparison(receipt["result"], original, secondary)
                    item["issues"].extend(issues)
                    reviewed.extend(part["index"] for part in original)
                    item["windows"].append({**window, "asrCache": cache.name,
                                            "sessionId": receipt["sessionId"], "reviewedIndexes": [part["index"] for part in original]})
                    write_json(directory / REPORT_JSON, report)
                if set(reviewed) != retained or not item["windows"] or item["windows"][-1]["endMs"] < clip_end:
                    raise SubtitleRecheckError("字幕二次识别未覆盖全部字幕句子")
                item["status"] = "complete"
                unique = {}
                for issue in item["issues"]:
                    unique[(issue["utteranceIndex"], issue["originalQuote"], issue["secondaryQuote"], issue["suggestion"])] = issue
                item["issues"] = sorted(unique.values(), key=lambda issue: issue["startMs"])
            except Exception as error:
                item.update(_failure(error))
    except Exception as error:
        report["items"] = [{"index": int(row["index"]), "issues": [], **_failure(error)} for row in selected]
    from .subtitle_resolution import resolve_report
    report["status"] = "complete" if all(item["status"] == "complete" for item in report["items"]) else "failed"
    write_json(directory / REPORT_JSON, report)
    if lexicon is not None:
        resolve_report(directory, report, rows, utterances, review, lexicon, execute,
                       skip_indexes=reused_indexes)
    return _save_result(batch_id, report, rows, local_before, utterances, review)


def _refine_adjudicated_topics(directory, manifest, candidates, selected, report, previous, recognizer, execute):
    from .subtitle_adjudication import refine_topic, refinement_fingerprint
    from .subtitle_resolution import RULES_FP

    recognizer = recognizer or ParaformerRecognizer()
    controller_issues = _controller_issues(manifest["batchId"], load_report(manifest["batchId"]))
    report.update(refinementFingerprint=refinement_fingerprint(directory), resolutionRulesFingerprint=RULES_FP,
                  recognizer=recognizer.configuration)
    saved = {}
    if all(previous.get(key) == report[key] for key in (
            "refinementFingerprint", "sourceSignature", "reviewFingerprint", "runtimeSettings", "recognizer")):
        saved = {item["index"]: item for item in previous.get("items", []) if item["status"] == "complete"}
    for row in selected:
        index = int(row["index"])
        old = saved.get(index, {})
        if (old.get("afterContent") == row["content"]
                and old.get("afterHighlightContent", old.get("beforeHighlightContent")) == row.get("highlightContent", "")):
            item = old
        else:
            item = {"index": index, "beforeContent": row["content"],
                    "beforeHighlightContent": row.get("highlightContent", ""), "issues": []}
            try:
                from .review_draft_handoff import formal_item
                handoff = directory / "review-draft-recheck" / "handoff" / f"{row.get('recordId')}.json"
                draft_item = None
                if handoff.exists():
                    from .subtitle_resolution import resolve_report
                    live_lexicon = CorrectionLexiconClient.from_config().fetch()
                    source = read_json(directory / "semantic-source.json")["result"]["utterances"]
                    draft_item = formal_item(directory, row, source, recognizer, live_lexicon.fingerprint)
                if draft_item is not None:
                    mini = {"batchId": manifest["batchId"], "items": [draft_item]}
                    resolve_report(directory, mini, [row], source,
                                   {"items": [{"topicIndex": index, "effectiveCandidate": candidates[index]}]},
                                   live_lexicon, execute)
                    item = mini["items"][0]
                    report.setdefault("autoCorrectionHistory", []).extend(mini.get("autoCorrectionHistory", []))
                    item["issues"].extend(controller_issues.get(index, []))
                    report["items"].append(item)
                    continue
                result = refine_topic(directory, manifest, candidates[index], row,
                                      execute=execute, recognizer=recognizer)
                item.update(status="complete", afterContent=result["afterContent"],
                            afterHighlightContent=result["afterHighlightContent"],
                            automaticCorrections=result["corrections"], targeted=result["targeted"],
                            lexiconConflicts=result.get("lexiconConflicts", []),
                            issues=[{"startMs": issue["startMs"], "utteranceIndex": issue["u"],
                                     "originalQuote": issue["before"], "secondaryQuote": issue["secondaryQuote"],
                                     "suggestion": issue["suggestion"], "reason": issue["reason"],
                                     "evidenceSource": issue.get("source"), "sourceQuote": issue.get("source_quote"),
                                     "reviewBlock": issue.get("reviewBlock"),
                                     "reviewKind": issue.get("reviewKind")}
                                    for issue in result["issues"]])
                row["content"] = item["afterContent"]
                row["highlightContent"] = item["afterHighlightContent"]
                if result["correctedLines"]:
                    report.setdefault("autoCorrectionHistory", []).append({
                        "index": index, "correctedLines": result["correctedLines"],
                        "beforeHighlightContent": item["beforeHighlightContent"],
                        "afterHighlightContent": item["afterHighlightContent"],
                    })
            except Exception as error:
                item.update(_failure(error))
        if item["status"] == "complete":
            item["issues"] = [issue for issue in item["issues"] if issue.get("evidenceSource") != "controller"]
            item["issues"].extend(controller_issues.get(index, []))
        report["items"].append(item)


def _punctuation_issues(row, candidate, utterances, *, before_content=None):
    index = int(row["index"])
    parsed = parse_approved_content(row["content"], clip_index=index)
    flagged = {line["lineNo"]: line["text"] for line in parsed
               if suspicious_internal_stop_fragments(line["text"])}
    if not flagged:
        return []
    # Use the already checked draft for same-second matching. Recheck edits
    # change text in place and preserve line numbers and time labels.
    if before_content is not None and before_content != row["content"]:
        parsed = parse_approved_content(before_content, clip_index=index)
    aligned = align_content(parsed, utterances, start=candidate["startUtteranceIndex"],
                            end=candidate["endUtteranceIndex"], clip_index=index)
    return [
        {"utteranceIndex": line["utteranceIndex"], "startMs": line["startMs"], "endMs": line["endMs"],
         "originalQuote": flagged[line["lineNo"]], "secondaryQuote": "", "suggestion": "",
         "reason": "疑似句中错断，请结合前后句和原音复核标点。",
         "evidenceSource": PUNCTUATION_EVIDENCE}
        for line in aligned if line["lineNo"] in flagged
    ]


def _save_result(batch_id, report, rows, local_before, utterances, review):
    directory = job_dir(batch_id)
    local_path = directory / "feishu-rows.json"
    report["contentFingerprint"] = _content_fingerprint(rows, review,
                                                       include_pending=report.get("includePending", False))
    report["rowFingerprints"] = _row_fingerprints(rows, {item["index"] for item in report["items"]})
    rows_by_index = {int(row["index"]): row for row in rows}
    candidates = {item["topicIndex"]: item["effectiveCandidate"] for item in review["items"]}
    listening = {}
    for item in report["items"]:
        index = item["index"]
        row = rows_by_index[index]
        if item["status"] == "complete":
            item["issues"] = [issue for issue in item["issues"]
                              if issue.get("evidenceSource") != PUNCTUATION_EVIDENCE]
            existing = {(issue["utteranceIndex"], issue["originalQuote"]) for issue in item["issues"]
                        if not issue.get("reviewBlock") and issue.get("reviewKind") != "reference"}
            warnings = _punctuation_issues(row, candidates[index], utterances,
                                          before_content=item.get("beforeContent"))
            item["issues"].extend(issue for issue in warnings
                                  if (issue["utteranceIndex"], issue["originalQuote"]) not in existing)
        row[ROW_KEY] = doubt_text(item)
        for issue in item["issues"]:
            if issue.get("reviewBlock") or issue.get("reviewKind") == "reference":
                continue
            key = issue.get("listenGroup") or (issue["utteranceIndex"], issue["startMs"], issue["originalQuote"])
            task = listening.setdefault(key, {**issue, "affectedIndexes": []})
            if issue.get("listenGroup"):
                positions = task.setdefault("relatedUtteranceIndexes", [])
                if issue["utteranceIndex"] not in positions:
                    positions.append(issue["utteranceIndex"])
            if item["index"] not in task["affectedIndexes"]:
                task["affectedIndexes"].append(item["index"])
    report["listeningTasks"] = sorted(listening.values(), key=lambda task: task["startMs"])
    report["status"] = "complete" if all(item["status"] == "complete" for item in report["items"]) else "failed"
    report["completedAt"] = int(time.time())
    write_json(directory / REPORT_JSON, report)
    if (local_path.read_bytes() if local_path.exists() else None) != local_before:
        raise SubtitleRecheckError("本地选题稿在二次识别期间被修改，请重新读取后比对")
    write_json(local_path, {"batchId": batch_id, "rows": rows})
    update_manifest(batch_id, artifacts={"subtitleRecheckReport": REPORT_JSON,
                    "subtitleRecheckStatus": report["status"],
                    "subtitleDoubtCount": sum(len(item["issues"]) for item in report["items"]),
                    "subtitleAutoCorrectionCount": sum(len(item.get("automaticCorrections", [])) for item in report["items"])})
    return report


def resolve_saved(batch_id, *, rows=None, execute=run_task, lexicon_client=None):
    """Resolve a completed discovery report without repeating audio recognition."""
    with _lock(job_dir(batch_id)):
        return _resolve_saved(batch_id, rows=rows, execute=execute, lexicon_client=lexicon_client)


def _resolve_saved(batch_id, *, rows, execute, lexicon_client):
    directory = job_dir(batch_id)
    report = copy.deepcopy(read_json(directory / REPORT_JSON))
    if report.get("status") != "complete":
        raise SubtitleRecheckError("已有音频比对尚未完成，请先恢复二次识别")
    source = read_json(directory / "semantic-source.json")["result"]["utterances"]
    if report.get("semanticFingerprint") != source_fingerprint(source):
        raise SubtitleRecheckError("字幕源已变化，不能复用旧识别证据")
    review = load_report(batch_id)
    if (report.get("reviewFingerprint") != fingerprint(review)
            or report.get("sourceSignature") != _source_signature(Path(read_manifest(batch_id)["sourcePath"]))):
        raise SubtitleRecheckError("选题或原素材已变化，不能复用旧识别证据")
    rows = copy.deepcopy(rows if rows is not None else read_json(directory / "feishu-rows.json")["rows"])
    local_path = directory / "feishu-rows.json"
    local_before = local_path.read_bytes()
    backup = directory / "subtitle-recheck-before-auto-correction.json"
    if not backup.exists():
        write_json(backup, report)
    from .subtitle_resolution import resolve_report
    lexicon = (lexicon_client or CorrectionLexiconClient.from_config()).fetch()
    for item in report["items"]:
        item["issues"] = [issue for issue in item["issues"]
                          if issue.get("evidenceSource") != PUNCTUATION_EVIDENCE]
    resolve_report(directory, report, rows, source, review, lexicon, execute)
    return _save_result(batch_id, report, rows, local_before, source, review)


def publish(batch_id: str, before: list[dict]) -> None:
    """Patch audited text corrections and remaining doubts after draft checks."""
    with _lock(job_dir(batch_id)):
        _publish(batch_id, before)


def _publish(batch_id: str, before: list[dict]) -> None:
    from . import feishu_sync as f
    base, table, _ = f._target(batch_id)
    f.require_subtitle_doubt_field(base, table)
    report = read_json(job_dir(batch_id) / REPORT_JSON)
    if report.get("status") not in {"complete", "failed"}:
        raise SubtitleRecheckError("字幕二次识别尚未结束，暂不能回写")
    local = read_json(job_dir(batch_id) / "feishu-rows.json")["rows"]
    wanted = {item["index"]: item for item in report["items"]}
    audit_path = job_dir(batch_id) / "subtitle-recheck-publish-audit.json"
    last_values = read_json(audit_path).get("values", {}) if audit_path.exists() else {}
    snapshots = {int(row["index"]): row for row in before}
    current = f.fetch_remote_rows(batch_id)
    by_index = {int(row["index"]): row for row in current}
    if len(by_index) != len(current) or not set(wanted) <= set(by_index):
        raise SubtitleRecheckError("字幕疑点回写缺少记录或存在重复序号")
    updates = []
    for row in local:
        index = int(row["index"])
        if index not in wanted:
            continue
        previous, now = snapshots[index], by_index[index]
        for key in ("recordId", "content", "highlightContent", "uRange", "status", ROW_KEY):
            if (key == "status" and report.get("includePending")
                    and previous.get(key) in f.STATUSES
                    and now.get(key) in f.STATUSES):
                continue
            if previous.get(key) != now.get(key):
                raise SubtitleRecheckError(f"D{index} 的{key}已被修改，请读取当前表格后重新比对")
        if previous.get(ROW_KEY) not in (None, "", PENDING_TEXT, row[ROW_KEY], last_values.get(str(index))):
            raise SubtitleRecheckError(f"D{index} 疑点字段包含人工修改，请先保留并处理")
        item = wanted[index]
        expected_before = item.get("beforeContent", row["content"])
        if now["content"] not in (expected_before, row["content"]) or now["uRange"] != row["uRange"]:
            raise SubtitleRecheckError(f"D{index} 当前字幕与二次识别稿不同，请重新比对")
        fields = {}
        if now.get(ROW_KEY) != row[ROW_KEY]:
            fields[COL_DOUBTS] = row[ROW_KEY]
        if now["content"] != row["content"]:
            fields[f.COL_CONTENT] = row["content"]
        before_hook = item.get("beforeHighlightContent", row.get("highlightContent"))
        if now.get("highlightContent") not in (before_hook, row.get("highlightContent")):
            raise SubtitleRecheckError(f"D{index} 高光已被修改，请重新核对")
        if now.get("highlightContent") != row.get("highlightContent"):
            fields[f.COL_HIGHLIGHT] = row["highlightContent"]
        if fields:
            updates.append({"record_id": now["recordId"], "fields": fields})
    write_json(job_dir(batch_id) / "subtitle-recheck-write-request.json", updates)
    f._batch_update_for_job(updates, batch_id)
    after = f.fetch_remote_rows(batch_id)
    found = {int(row["index"]): row for row in after}
    for row in local:
        if int(row["index"]) in wanted:
            for key in (ROW_KEY, "content", "highlightContent"):
                if found[int(row["index"])].get(key) != row.get(key):
                    raise SubtitleRecheckError(f"字幕自动修正写后回读不一致：{key}")
    write_json(job_dir(batch_id) / "subtitle-recheck-publish-audit.json", {
        "reportFingerprint": fingerprint(report), "updatedCount": len(updates),
        "values": {str(row["index"]): row[ROW_KEY] for row in local if int(row["index"]) in wanted},
        "contentValues": {str(row["index"]): row["content"] for row in local if int(row["index"]) in wanted},
        "records": {str(index): by_index[index]["recordId"] for index in wanted}})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    from .config import ensure_utf8_stdout
    ensure_utf8_stdout()
    if args.publish:
        from . import feishu_sync as f
        base, table, _ = f._target(args.job)
        f.require_subtitle_doubt_field(base, table)
        before = f.fetch_remote_rows(args.job)
        write_json(job_dir(args.job) / "subtitle-recheck-remote-before.json", before)
        report = run(args.job, rows=before)
        publish(args.job, before)
    else:
        report = run(args.job)
    print(f"字幕二次识别状态：{report['status']}", flush=True)
    return 0 if report["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())

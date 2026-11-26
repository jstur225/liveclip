"""Route correction doubts to the batch report or the existing Feishu queue."""

import hashlib
import re
from pathlib import Path

from .core.chinese import is_simplified_or_protected, to_simplified
from .core.utils import read_json


CANDIDATE_INSTRUCTIONS = (
    "不确定的原词或句子写入 unknownTerms，仅记录本批并保留原文。"
    "能拆出可复用的 2–6 字词时单独填写 "
    '{"term":"识别词","suggestion":"可能正词","utteranceIndex":0,"kind":"term"}；'
    "kind 可用 term、brand、product、idiom、acronym。人名、数字、残句用 "
    "kind=local，长句可填在本批但不得充当词条。已有词表匹配只处理其对应词段。"
    "同一候选在两份不同源素材中独立出现且建议一致，才进入飞书人工确认。"
)

_REUSABLE_KINDS = {"term", "brand", "product", "idiom", "acronym"}
_SHORT_TERM = re.compile(r"[\u3400-\u9fffA-Za-z]{2,6}")
_CLAUSE_MARKERS = re.compile(r"^(这个|那个|我们|你们|他们)|[的了嘛吧呀啊呢]$")
_REPORTS = ("correction-report.json", "correction-audit-report.json")


def _historical_sources(directory: Path, source: str, terms: set[str]) -> dict:
    evidence = {}
    if not terms:
        return evidence
    for name in _REPORTS:
        for path in directory.parent.glob(f"*/{name}"):
            try:
                report = read_json(path)
            except (ValueError, OSError):
                continue
            if not isinstance(report, dict) or not isinstance(report.get("lexiconCandidates"), list):
                continue
            for item in report.get("lexiconCandidates") or []:
                if not isinstance(item, dict):
                    continue
                item_source = item.get("source")
                term = item.get("term")
                suggestion = item.get("suggestion")
                occurrence = item.get("occurrenceFingerprint")
                if (all(isinstance(value, str) for value in
                        (term, suggestion, item_source, occurrence))
                        and term in terms and item.get("eligible") and item_source
                        and (path.parent != directory or item_source == source)):
                    evidence.setdefault((term, suggestion), {}).setdefault(
                        item_source, {})[occurrence] = path.parent.name
    return evidence


def _occurrence_fingerprint(texts: list[str], index: int) -> str:
    normalized = "".join(char for char in texts[index].casefold() if char.isalnum())
    if len(normalized) <= 12:
        nearby = texts[max(0, index - 1):index + 2]
        normalized = "".join(char for char in "".join(nearby).casefold() if char.isalnum())
    return hashlib.sha256(normalized.encode()).hexdigest()


def route_candidates(raw_terms, utterances, lexicon, manifest, directory: Path):
    if not isinstance(raw_terms, list):
        raise ValueError("unknownTerms 必须是数组")

    source = ((manifest.get("orchestration") or {}).get("sourceFingerprint") or {}).get("sha256")
    source = source if isinstance(source, str) else None
    texts = [row["text"] for row in utterances]
    entries = []
    seen = set()
    known = lexicon.known | lexicon.scoped
    for raw in raw_terms:
        data = raw if isinstance(raw, dict) else {"term": raw}
        term = data.get("term")
        suggestion = data.get("suggestion")
        index = data.get("utteranceIndex")
        kind = data.get("kind")
        kind = kind if isinstance(kind, str) else ""
        term = term.strip() if isinstance(term, str) else ""
        suggestion = suggestion.strip() if isinstance(suggestion, str) else ""
        anchored = type(index) is int and 0 <= index < len(texts)
        if index is None and term:
            index = next((i for i, sentence in enumerate(texts) if term in sentence), None)
        matched = type(index) is int and 0 <= index < len(texts) and term and term in texts[index]
        embedded = sorted(
            (word for word in known if matched and len(word) >= 2 and word in term
             and word != term),
            key=lambda word: (-len(word), word))
        key = (term, suggestion, index if matched else None, str(kind))
        if key in seen:
            continue
        seen.add(key)
        reason = "awaiting_independent_source"
        if not matched:
            reason = "invalid_source_span"
        elif term in known:
            reason = "active_rule_exists"
        elif embedded:
            reason = "split_known_word_from_batch_doubt"
        elif term in lexicon.pending:
            reason = "already_pending"
        elif (not anchored or kind not in _REUSABLE_KINDS or not suggestion
              or term == suggestion
              or any(not _SHORT_TERM.fullmatch(word) or _CLAUSE_MARKERS.search(word)
                     for word in (term, suggestion))
              or term != to_simplified(term) or not is_simplified_or_protected(suggestion)):
            reason = "batch_only"
        elif not source:
            reason = "missing_source_identity"
        item = {
            "term": term,
            "suggestion": suggestion,
            "kind": kind,
            "eligible": reason == "awaiting_independent_source",
            "reason": reason,
            "source": source,
            "utteranceIndex": index if matched else None,
        }
        if matched:
            item["startTime"] = utterances[index]["start_time"]
            item["originalText"] = texts[index]
        if item["eligible"]:
            item["occurrenceFingerprint"] = _occurrence_fingerprint(texts, index)
        if embedded:
            item["existingMatches"] = [
                {"term": word, "correction": known[word]} for word in embedded]
            item["remainingText"] = re.sub("|".join(map(re.escape, embedded)), "", term).strip()
        if not matched:
            item["submitted"] = raw
        entries.append(item)

    eligible = [item for item in entries if item["eligible"]]
    history = _historical_sources(directory, source, {item["term"] for item in eligible})
    suggestions = {}
    for item in eligible:
        term, suggestion = item["term"], item["suggestion"]
        history.setdefault((term, suggestion), {})
    for term, suggestion in history:
        suggestions.setdefault(term, set()).add(suggestion)

    new_terms = set()
    for item in eligible:
        term, suggestion = item["term"], item["suggestion"]
        sources = history[(term, suggestion)]
        other_sources = {sha: anchors for sha, anchors in sources.items() if sha != source}
        other_batches = {min(anchors.values()) for anchors in other_sources.values()}
        item["evidenceBatches"] = sorted({directory.name} | other_batches)
        if len(suggestions[term]) > 1:
            item["reason"] = "conflicting_suggestions"
        elif any(item["occurrenceFingerprint"] in anchors for anchors in other_sources.values()):
            item["reason"] = "overlapping_source_excerpt"
        elif other_sources:
            item["reason"] = "queued_for_review"
            new_terms.add(term)
    existing = {item["term"] for item in entries if item["reason"] == "already_pending"}
    return entries, {"new": sorted(new_terms), "existing": sorted(existing)}

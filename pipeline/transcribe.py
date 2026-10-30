#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""转录环节：SenseVoice 本地 ASR。

用法：
  python -m pipeline.transcribe <视频路径> --job auto
  python -m pipeline.transcribe <视频路径> --job b20260820_162818_0a45 --skip-asr
"""
import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from .config import FFMPEG_BIN, FFPROBE_BIN, ensure_utf8_stdout
from .core.job import (
    advance_stage,
    create_job,
    job_dir,
    read_manifest,
    update_manifest,
)
from .core.asr_surface import (
    analyze_asr_surface,
    normalize_utterance_surface,
)
from .core.chinese import normalize_utterances_simplified
from .core.utils import is_punct, ms_to_clock, write_json, run_cmd


VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".avi", ".mkv", ".webm", ".ts", ".flv", ".wmv", ".mpg", ".mpeg"}
SOURCE_DURATION_TOLERANCE_MS = 2000
MIN_FULL_TRANSCRIPT_COVERAGE = 0.90


def _resolve_source_path(value: str | Path) -> Path:
    try:
        path = Path(value).expanduser().resolve(strict=True)
    except FileNotFoundError:
        raise SystemExit(f"源素材不存在：{value}") from None
    if not path.is_file() and not path.is_dir():
        raise SystemExit(f"源素材既不是文件也不是目录：{path}")
    return path


def _source_fingerprint(path: Path) -> dict:
    """Fingerprint source media using the same contract as workflow ingest."""
    if path.is_file():
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return {
            "kind": "file",
            "sizeBytes": path.stat().st_size,
            "sha256": digest.hexdigest(),
        }
    files = sorted(item for item in path.rglob("*") if item.is_file())
    digest = hashlib.sha256()
    for item in files:
        digest.update(item.relative_to(path).as_posix().encode("utf-8"))
        digest.update(str(item.stat().st_size).encode("ascii"))
    return {"kind": "directory", "files": len(files), "sha256": digest.hexdigest()}


def _same_resolved_path(left: Path, right: Path) -> bool:
    return os.path.normcase(str(left)) == os.path.normcase(str(right))


def validate_job_source(manifest: dict, requested_video: str | Path) -> tuple[Path, dict]:
    """Fail closed when an existing batch is invoked with another source."""
    expected_value = str(manifest.get("sourcePath") or "").strip()
    if not expected_value:
        raise SystemExit("批次 manifest 缺少 sourcePath，拒绝转录")
    expected = _resolve_source_path(expected_value)
    requested = _resolve_source_path(requested_video)
    if not _same_resolved_path(expected, requested):
        raise SystemExit(
            "转录源与批次绑定不一致，已拒绝执行："
            f"\n  批次源：{expected}\n  请求源：{requested}\n"
            "如需更换素材，请新建批次。")

    actual = _source_fingerprint(requested)
    recorded = ((manifest.get("orchestration") or {}).get("sourceFingerprint") or {})
    for key in ("kind", "sizeBytes", "files", "sha256"):
        if recorded.get(key) is not None and recorded.get(key) != actual.get(key):
            raise SystemExit(
                "源素材指纹与批次登记不一致，已拒绝执行："
                f"{key} recorded={recorded.get(key)} actual={actual.get(key)}")
    return requested, actual


def _probe_one_duration_ms(path: Path, ffprobe: str) -> int:
    proc = run_cmd([
        ffprobe, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ], capture=True)
    try:
        return round(float(proc.stdout.decode("utf-8").strip()) * 1000)
    except (AttributeError, UnicodeDecodeError, ValueError):
        raise RuntimeError(f"无法解析素材时长：{path}") from None


def probe_media_duration_ms(source: Path, ffprobe: str) -> int:
    if source.is_file():
        return _probe_one_duration_ms(source, ffprobe)
    files = sorted(
        item for item in source.iterdir()
        if item.is_file() and item.suffix.lower() in VIDEO_EXTS)
    if not files:
        raise SystemExit(f"目录 {source} 下没有视频文件（支持 {sorted(VIDEO_EXTS)}）")
    return sum(_probe_one_duration_ms(item, ffprobe) for item in files)


def validate_transcript_duration(utterances: list[dict], media_duration_ms: int,
                                 *, targeted: bool = False,
                                 allow_mismatch: bool = False) -> dict:
    transcript_end_ms = max(
        (int(item.get("end_time") or 0) for item in utterances), default=0)
    coverage = transcript_end_ms / media_duration_ms if media_duration_ms else 0.0
    reasons = []
    hard_reasons = []
    if transcript_end_ms > media_duration_ms + SOURCE_DURATION_TOLERANCE_MS:
        hard_reasons.append("转录时间戳超过素材时长")
    if not targeted and coverage < MIN_FULL_TRANSCRIPT_COVERAGE:
        reasons.append(
            f"全量转录覆盖率 {coverage:.1%} 低于 {MIN_FULL_TRANSCRIPT_COVERAGE:.0%}")
    all_reasons = hard_reasons + reasons
    report = {
        "status": "warning" if all_reasons else "ok",
        "mediaDurationMs": media_duration_ms,
        "transcriptEndMs": transcript_end_ms,
        "coverageRatio": round(coverage, 6),
        "targeted": targeted,
        "reasons": all_reasons,
        "overrideApplied": bool(reasons and allow_mismatch and not hard_reasons),
    }
    if hard_reasons or (reasons and not allow_mismatch):
        hint = (
            "确认素材含大段静音时可使用 --allow-duration-mismatch。"
            if reasons and not hard_reasons else
            "转录时间轴不能超出素材边界，请核对源文件绑定。"
        )
        raise SystemExit(
            "素材时长与转录时间轴不一致，已停止写入："
            + "；".join(all_reasons)
            + f"（素材 {media_duration_ms / 1000:.3f}s，"
              f"转录终点 {transcript_end_ms / 1000:.3f}s）。"
            + hint)
    return report


def require_transcribable_stage(manifest: dict) -> None:
    stage = str(manifest.get("stage") or "created")
    if stage != "created":
        raise SystemExit(
            f"批次阶段已到 {stage}，拒绝覆盖既有转录产物；请为重转新建批次。")


def _resolve_modelscope_snapshot(model_id: str, env_name: str) -> str:
    """Resolve an approved local snapshot; never fall back to a hub model ID."""
    required = ("config.yaml", "model.pt")

    def complete(path: Path) -> bool:
        return all((path / name).is_file() for name in required)

    explicit = os.environ.get(env_name, "").strip()
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not complete(path):
            raise SystemExit(f"{env_name} 不是完整模型目录：{path}")
        return str(path)

    cache = Path(os.environ.get(
        "MODELSCOPE_CACHE", Path.home() / ".cache" / "modelscope"))
    namespace, name = model_id.split("/", 1)
    candidates = [
        cache / "models" / f"{namespace}--{name}" / "snapshots" / "master",
        cache / "hub" / "models" / namespace / name,
        cache / "hub" / namespace / name,
    ]
    for path in candidates:
        if complete(path):
            return str(path.resolve())
    raise SystemExit(
        f"缺少已批准的本地模型 {model_id}；拒绝联网解析或下载。"
        f"请设置 {env_name} 指向包含 config.yaml 和 model.pt 的目录。")


def extract_audio(video: str, ffmpeg: str, audio: str, limit: int = None,
                  start: float | None = None, log_file: str | None = None) -> None:
    """抽音频。video 可以是单个视频文件或目录。"""
    p = Path(video)
    if p.is_dir():
        if start:
            raise SystemExit("目录素材暂不支持 --audio-start，请指定单个视频文件")
        files = sorted(
            f for f in p.iterdir()
            if f.is_file() and f.suffix.lower() in VIDEO_EXTS)
        if not files:
            raise SystemExit(f"目录 {p} 下没有视频文件（支持 {sorted(VIDEO_EXTS)}）")
        tmp_dir = Path(audio).parent / "audio_parts"
        tmp_dir.mkdir(exist_ok=True)
        parts = []
        lst = None
        try:
            for i, f in enumerate(files):
                part = tmp_dir / f"part_{i:03d}.wav"
                cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(f)]
                if limit:
                    cmd += ["-t", str(limit)]
                cmd += ["-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(part)]
                print(f"[1] 抽音频 [{i + 1}/{len(files)}] {f.name} → {part.name}")
                run_cmd(cmd, log_file=log_file)
                parts.append(part)
            lst = tmp_dir / "list.txt"
            lst.write_text(
                "".join(f"file '{q.as_posix()}'\n" for q in parts),
                encoding="utf-8")
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                   "-f", "concat", "-safe", "0", "-i", str(lst),
                   "-c:a", "pcm_s16le", "-f", "wav", audio]
            print(f"[1] 合并 {len(parts)} 段音频 → {audio}")
            run_cmd(cmd, log_file=log_file)
        finally:
            for part in parts:
                part.unlink(missing_ok=True)
            if lst is not None:
                lst.unlink(missing_ok=True)
            try:
                tmp_dir.rmdir()
            except OSError:
                pass
        return
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", video]
    if limit:
        cmd += ["-t", str(limit)]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-f", "wav", audio]
    scope = ""
    if start or limit:
        scope = f"（起点 {start or 0}s" + (f"，时长 {limit}s" if limit else "") + "）"
    print(f"[1] 抽取音频 → {audio}{scope}")
    run_cmd(cmd, log_file=log_file)


def offset_utterance_timestamps(utterances: list[dict], offset_ms: int) -> None:
    """Convert a targeted ASR window back to absolute source-media time."""
    if not offset_ms:
        return
    for utterance in utterances:
        utterance["start_time"] = int(utterance["start_time"]) + offset_ms
        utterance["end_time"] = int(utterance["end_time"]) + offset_ms
        for word in utterance.get("words") or []:
            word["start_time"] = int(word["start_time"]) + offset_ms
            word["end_time"] = int(word["end_time"]) + offset_ms


def _extract_tags(raw_text: str) -> dict:
    """从 SenseVoice 原始输出中提取情绪和音频事件标签。

    SenseVoice 输出格式示例：
    <|zh|><|NEUTRAL|><|Speech|><|withitn|>文本内容
    <|zh|><|HAPPY|><|Speech|><|Applause|><|withitn|>文本内容

    注意：raw_text 可能包含多个句子，每个句子有独立的标签。
    本函数只提取第一个句子的标签。

    返回：
    - text: 纯文本（已移除标签）
    - emotion: 情绪标签（NEUTRAL/HAPPY/SAD/ANGRY/UNKNOWN/SURPRISED）
    - has_applause: 是否有掌声
    - has_laughter: 是否有笑声
    - has_music: 是否有音乐/BGM
    """
    import re

    # 只提取第一个句子的标签
    # 匹配第一个 <|...|> 序列
    first_sentence_match = re.match(r'(<\|[^|]+\|>)+', raw_text)
    if first_sentence_match:
        first_sentence_tags = first_sentence_match.group(0)
    else:
        first_sentence_tags = raw_text

    # 提取第一个句子的情绪标签
    emotion_pattern = r'<\|(NEUTRAL|HAPPY|SAD|ANGRY|UNKNOWN|SURPRISED|EMO_UNKNOWN)\|>'
    emotions_found = re.findall(emotion_pattern, first_sentence_tags)

    # 选择第一个非NEUTRAL的情绪
    emotion = "NEUTRAL"  # 默认中性
    for e in emotions_found:
        if e in ("HAPPY", "SAD", "ANGRY", "SURPRISED"):
            emotion = e
            break
        elif e == "EMO_UNKNOWN":
            emotion = "UNKNOWN"

    # 音频事件也只属于当前句，不能扫描整个段落后继承给所有句子。
    has_applause = "<|Applause|>" in first_sentence_tags
    has_laughter = "<|Laughter|>" in first_sentence_tags
    has_music = "<|Music|>" in first_sentence_tags or "<|BGM|>" in first_sentence_tags

    # 移除所有标签，提取纯文本
    text = re.sub(r'<\|[^|]+\|>', '', raw_text).strip()

    return {
        "text": text,
        "emotion": emotion,
        "has_applause": has_applause,
        "has_laughter": has_laughter,
        "has_music": has_music,
    }


def _extract_tagged_segments(raw_text: str) -> list[dict]:
    """把 SenseVoice 合并返回的多句标签文本拆成逐句元数据。"""
    import re

    starts = list(re.finditer(
        r"<\|(?:zh|yue|en|ja|ko|auto)\|>", raw_text,
        flags=re.IGNORECASE))
    if not starts:
        return [_extract_tags(raw_text)] if raw_text.strip() else []

    segments = []
    for i, match in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(raw_text)
        parsed = _extract_tags(raw_text[match.start():end].strip())
        if parsed["text"]:
            segments.append(parsed)
    return segments


def _merge_cross_token_sentences(sentence_info: list[dict],
                                 real_words: list[dict]) -> tuple[list[dict], list[dict]]:
    """合并被同一个真实有声 token 横跨的相邻标点句，绝不拆分 token 时间。"""
    boundaries = sorted({
        int(sentence_info[index].get("end", 0))
        for index in range(len(sentence_info) - 1)
    })
    crossing = {}
    word_index = 0
    for boundary in boundaries:
        while (word_index < len(real_words)
               and real_words[word_index]["end_time"] <= boundary):
            word_index += 1
        if word_index >= len(real_words):
            break
        word = real_words[word_index]
        spoken = any(not is_punct(char) for char in word["text"])
        if (spoken and word["start_time"] < boundary < word["end_time"]):
            crossing[boundary] = word

    merged, audit = [], []
    for raw in sentence_info:
        current = dict(raw)
        current["timestamp"] = list(raw.get("timestamp") or [])
        if merged and int(merged[-1].get("end", 0)) in crossing:
            previous = merged[-1]
            boundary = int(previous["end"])
            token = crossing[boundary]
            audit.append({
                "boundaryMs": boundary,
                "token": token["text"],
                "tokenStartMs": token["start_time"],
                "tokenEndMs": token["end_time"],
            })
            previous["text"] = (
                str(previous.get("text") or previous.get("sentence") or "")
                + str(current.get("text") or current.get("sentence") or "")
            )
            previous["end"] = int(current.get("end", previous["end"]))
            previous["timestamp"].extend(current["timestamp"])
            continue
        merged.append(current)
    return merged, audit


def transcribe_sensevoice(audio: str) -> list:
    """SenseVoice 转写，返回 newcut 格式的 utterances 列表（句子级时间戳）。

    每个 utterance 包含：
    - start_time / end_time: 时间戳（毫秒）
    - text: 纯文本
    - words: 字级时间戳
    - emotion: 情绪标签（NEUTRAL/HAPPY/SAD/ANGRY/UNKNOWN）
    - has_applause: 是否有掌声
    - has_laughter: 是否有笑声
    - has_music: 是否有音乐/BGM
    """
    print("[2] SenseVoice 中文转写...")
    from funasr import AutoModel
    import re

    sensevoice_model = _resolve_modelscope_snapshot(
        "iic/SenseVoiceSmall", "SENSEVOICE_MODEL_DIR")
    vad_model = _resolve_modelscope_snapshot(
        "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch",
        "SENSEVOICE_VAD_MODEL_DIR")
    punc_model = _resolve_modelscope_snapshot(
        "iic/punc_ct-transformer_cn-en-common-vocab471067-large",
        "SENSEVOICE_PUNC_MODEL_DIR")
    print(f"[模型] SenseVoice: {sensevoice_model}")
    print(f"[模型] FSMN-VAD: {vad_model}")
    print(f"[模型] 标点: {punc_model}")

    # 加载模型
    model = AutoModel(
        model=sensevoice_model,
        vad_model=vad_model,
        punc_model=punc_model,
        vad_kwargs={"max_single_segment_time": 30000},
        disable_update=True,
    )

    raw_cache_value = os.environ.get("SENSEVOICE_RAW_RESULT_CACHE", "").strip()
    raw_cache = Path(raw_cache_value) if raw_cache_value else None
    reuse_raw = os.environ.get("SENSEVOICE_REUSE_RAW_RESULT", "") == "1"
    if reuse_raw:
        if not raw_cache or not raw_cache.is_file():
            raise RuntimeError("请求复用SenseVoice原始结果，但审计缓存不存在")
        print(f"[模型] 复用本轮原始时间结果：{raw_cache}")
        res = json.loads(raw_cache.read_text(encoding="utf-8"))
    else:
        # 转写（sentence_timestamp=True 用 VAD 分段时间作为句子级时间轴）
        res = model.generate(
            input=audio,
            cache={},
            language="zh",
            use_itn=True,
            batch_size_s=60,
            sentence_timestamp=True,
            output_timestamp=True,
            disable_pbar=True,
        )
        if raw_cache:
            write_json(raw_cache, res)

    # 转换为 utterances 格式
    utterances = []
    if res and len(res) > 0:
        for idx, item in enumerate(res):
            raw_text = item.get("text", "")
            if not raw_text:
                continue

            # DEBUG 只打印预览，长音频通常会被 FunASR 合并成一个超长 item。
            if idx < 5:
                preview = raw_text[:500]
                print(f"[DEBUG] Raw #{idx}: {repr(preview)}"
                      f"{'…' if len(raw_text) > len(preview) else ''}")

            # 同时保留无 sentence_info 时使用的段落首句标签。
            tags = _extract_tags(raw_text)
            tagged_segments = _extract_tagged_segments(raw_text)

            # DEBUG: 打印前5条的标签提取结果
            if idx < 5:
                print(f"[DEBUG] Tags #{idx}: emotion={tags['emotion']}, applause={tags['has_applause']}, laughter={tags['has_laughter']}, music={tags['has_music']}")

            text = tags["text"]
            if not text:
                continue

            aligned_words = item.get("words") or []
            aligned_timestamps = item.get("timestamp") or []
            if (not aligned_words or len(aligned_words) != len(aligned_timestamps)):
                raise RuntimeError(
                    "SenseVoice 未返回完整真实字级时间戳："
                    f"words={len(aligned_words)}, timestamp={len(aligned_timestamps)}")
            real_words = []
            for word, stamp in zip(aligned_words, aligned_timestamps):
                if not isinstance(stamp, (list, tuple)) or len(stamp) < 2:
                    raise RuntimeError(f"SenseVoice 字级时间戳格式错误：{stamp!r}")
                start_ms, end_ms = int(stamp[0]), int(stamp[1])
                if end_ms <= start_ms:
                    raise RuntimeError(
                        f"SenseVoice 字级时间戳非正区间：{word!r} {stamp!r}")
                real_words.append({
                    "text": str(word),
                    "start_time": start_ms,
                    "end_time": end_ms,
                })

            # sentence_timestamp=True 会在 sentence_info 中返回句子级时间戳。
            # 每句 timestamp 必须能从顶层真实 timestamp 中顺序切出；不再做线性均分。
            sentence_info = item.get("sentence_info", [])
            if sentence_info:
                sentence_info, boundary_merges = _merge_cross_token_sentences(
                    sentence_info, real_words)
                if boundary_merges:
                    print("[时间戳] 合并被同一有声token横跨的相邻标点句："
                          f"{len(boundary_merges)}处")
                word_cursor = 0
                # sentence_info 的句子与 raw_text 中逐句标签按顺序一一对应。
                if len(tagged_segments) != len(sentence_info):
                    print("[警告] 逐句标签数与时间戳句数不一致："
                          f"{len(tagged_segments)} != {len(sentence_info)}；"
                          "无法对应的句子按中性处理")
                for sent_idx, sent in enumerate(sentence_info):
                    sent_raw = sent.get("text", "").strip()
                    if not sent_raw:
                        continue

                    sent_text = sent_raw
                    if not sent_text:
                        continue

                    sent_tags = (tagged_segments[sent_idx]
                                 if sent_idx < len(tagged_segments)
                                 else _extract_tags(""))

                    start_ms = int(sent.get("start", 0))
                    end_ms = int(sent.get("end", 0))
                    sent_timestamps = sent.get("timestamp") or []
                    if not sent_timestamps:
                        raise RuntimeError(
                            f"SenseVoice 第{sent_idx + 1}句缺少真实字级时间戳")
                    expected_start = int(sent_timestamps[0][0])
                    expected_end = int(sent_timestamps[-1][1])
                    if (start_ms, end_ms) != (expected_start, expected_end):
                        raise RuntimeError(
                            f"SenseVoice 第{sent_idx + 1}句边界与真实时间戳不一致")
                    skipped = []
                    while (word_cursor < len(real_words)
                           and real_words[word_cursor]["end_time"] <= start_ms):
                        skipped.append(real_words[word_cursor])
                        word_cursor += 1
                    if any(not all(is_punct(char) for char in word["text"])
                           for word in skipped):
                        raise RuntimeError(
                            f"SenseVoice 第{sent_idx + 1}句之前存在未归属的有声字词")
                    words = []
                    while (word_cursor < len(real_words)
                           and real_words[word_cursor]["start_time"] < end_ms):
                        word = real_words[word_cursor]
                        if (word["start_time"] < start_ms
                                or word["end_time"] > end_ms):
                            if all(is_punct(char) for char in word["text"]):
                                word_cursor += 1
                                continue
                            raise RuntimeError(
                                f"SenseVoice 第{sent_idx + 1}句存在跨边界有声字词："
                                f"{word!r}，句界=[{start_ms}, {end_ms}]")
                        words.append(word)
                        word_cursor += 1
                    if not words:
                        if all(is_punct(char) for char in sent_text):
                            # 标点模型偶尔返回没有任何有声字词的边界碎片。
                            # 它不对应音频内容，不能成为下游 U 句段。
                            continue
                        raise RuntimeError(
                            f"SenseVoice 第{sent_idx + 1}句没有可唯一归属的真实字词")

                    utterances.append({
                        "start_time": start_ms,
                        "end_time": end_ms,
                        "text": sent_text,
                        "words": words,
                        "emotion": sent_tags["emotion"],
                        "has_applause": sent_tags["has_applause"],
                        "has_laughter": sent_tags["has_laughter"],
                        "has_music": sent_tags["has_music"],
                    })
                trailing = real_words[word_cursor:]
                if any(not all(is_punct(char) for char in word["text"])
                       for word in trailing):
                    raise RuntimeError("SenseVoice 句级切分后仍有未归属的有声字词")
            else:
                # 无句级切分时仍只接受模型返回的真实字级时间戳。
                start_ms = real_words[0]["start_time"]
                end_ms = real_words[-1]["end_time"]
                words = real_words

                utterances.append({
                    "start_time": start_ms,
                    "end_time": end_ms,
                    "text": text,
                    "words": words,
                    "emotion": tags["emotion"],
                    "has_applause": tags["has_applause"],
                    "has_laughter": tags["has_laughter"],
                    "has_music": tags["has_music"],
                })

    print(f"      转写出 {len(utterances)} 句")

    # 统计情绪分布
    emotions = [u["emotion"] for u in utterances]
    emotion_counts = {}
    for e in emotions:
        emotion_counts[e] = emotion_counts.get(e, 0) + 1
    print(f"      情绪分布：{emotion_counts}")

    # 统计音频事件
    applause_count = sum(1 for u in utterances if u["has_applause"])
    laughter_count = sum(1 for u in utterances if u["has_laughter"])
    if applause_count or laughter_count:
        print(f"      音频事件：掌声 {applause_count} 次，笑声 {laughter_count} 次")

    return utterances


def build_semantic_source(utterances: list, *,
                          word_timestamp_provenance: str | None = None,
                          source_range: dict | None = None,
                          source_provenance: dict | None = None,
                          duration_validation: dict | None = None) -> dict:
    """构建语义源文件，包含情绪和音频事件数据。

    输出格式：
    {
        "result": {
            "utterances": [
                {
                    "start_time": ms,
                    "end_time": ms,
                    "text": "纯文本",
                    "words": [...],
                    "emotion": "NEUTRAL/HAPPY/SAD/ANGRY/UNKNOWN",
                    "has_applause": bool,
                    "has_laughter": bool,
                    "has_music": bool
                },
                ...
            ],
            "emotion_stats": {
                "NEUTRAL": 100,
                "HAPPY": 20,
                ...
            },
            "event_stats": {
                "applause": 5,
                "laughter": 3,
                "music": 2
            }
        }
    }
    """
    # 统计情绪分布
    emotion_stats = {}
    for u in utterances:
        e = u.get("emotion", "NEUTRAL")
        emotion_stats[e] = emotion_stats.get(e, 0) + 1

    # 统计音频事件
    event_stats = {
        "applause": sum(1 for u in utterances if u.get("has_applause")),
        "laughter": sum(1 for u in utterances if u.get("has_laughter")),
        "music": sum(1 for u in utterances if u.get("has_music")),
    }

    payload = {
        "result": {
            "utterances": utterances,
            "emotion_stats": emotion_stats,
            "event_stats": event_stats,
        }
    }
    if word_timestamp_provenance:
        payload["result"]["wordTimestampProvenance"] = word_timestamp_provenance
    if source_range:
        payload["result"]["sourceRange"] = source_range
    if source_provenance:
        payload["result"]["sourceProvenance"] = source_provenance
    if duration_validation:
        payload["result"]["durationValidation"] = duration_validation
    return payload


def write_review_md(utterances, video_name: str, duration_ms: float, path: str) -> str:
    """生成语义审阅稿，包含情绪标注。

    格式：
    - [U0000] [00:00:00 - 00:00:05] 文本内容 {HAPPY} {掌声}
    - [U0001] [00:00:05 - 00:00:10] 文本内容 {NEUTRAL}

    情绪标签说明：
    - {HAPPY} = 开心/积极
    - {SAD} = 悲伤
    - {ANGRY} = 生气/愤怒
    - {NEUTRAL} = 中性（默认，不标注）
    - {UNKNOWN} = 未知情绪

    音频事件标注：
    - {掌声} = 有掌声
    - {笑声} = 有笑声
    - {音乐} = 有音乐/BGM
    """
    lines = [
        "# 全量语义审阅稿",
        "",
        f"- 源视频：{video_name}",
        f"- 视频时长：{ms_to_clock(duration_ms)}",
        f"- 原始句段：{len(utterances)}",
        "- U 编号是最终计划唯一允许引用的边界标识（0 基，U0000 = 第 0 句）。",
        "- 情绪标注：{{HAPPY}} = 开心，{{SAD}} = 悲伤，{{ANGRY}} = 生气，{{UNKNOWN}} = 未知",
        "- 音频事件：{{掌声}} = 有掌声，{{笑声}} = 有笑声，{{音乐}} = 有音乐/BGM",
        "",
    ]

    # 统计情绪分布
    emotion_stats = {}
    for u in utterances:
        e = u.get("emotion", "NEUTRAL")
        emotion_stats[e] = emotion_stats.get(e, 0) + 1
    lines.append(f"- 情绪分布：{emotion_stats}")
    lines.append("")

    for i, u in enumerate(utterances):
        # 构建标注
        tags = []
        emotion = u.get("emotion", "NEUTRAL")
        if emotion != "NEUTRAL":
            tags.append(f"{{{emotion}}}")
        if u.get("has_applause"):
            tags.append("{掌声}")
        if u.get("has_laughter"):
            tags.append("{笑声}")
        if u.get("has_music"):
            tags.append("{音乐}")

        tag_str = " ".join(tags) if tags else ""
        line = (
            f"- [U{str(i).zfill(4)}] "
            f"[{ms_to_clock(u['start_time'])} - {ms_to_clock(u['end_time'])}] "
            f"{u['text']}"
        )
        if tag_str:
            line += f" {tag_str}"
        lines.append(line)

    lines.append("")
    text = "\n".join(lines)
    Path(path).write_text(text, encoding="utf-8")
    return text


def main() -> int:
    ensure_utf8_stdout()
    ap = argparse.ArgumentParser(description="转录环节（SenseVoice）")
    ap.add_argument("video", help="源视频路径或目录")
    ap.add_argument("--job", default="auto", help="batch-id（auto=新建批次）")
    ap.add_argument("--audio-limit", type=int, default=None, help="只转写每个视频前 N 秒")
    ap.add_argument("--audio-start", type=float, default=None,
                    help="只转写单个视频从该秒开始的区间；产物时间戳仍使用源视频绝对时间")
    ap.add_argument("--skip-asr", action="store_true", help="跳过 ASR，复用已有语义源")
    ap.add_argument(
        "--preserve-asr-surface", action="store_true",
        help="保留ASR原始字面，不做简繁转换或二次规范化")
    ap.add_argument(
        "--allow-duration-mismatch", action="store_true",
        help="确认素材含大段静音时，允许全量转录覆盖率低于90%")
    args = ap.parse_args()
    if args.audio_start is not None and args.audio_start < 0:
        raise SystemExit("--audio-start 不能小于0")
    if args.audio_limit is not None and args.audio_limit <= 0:
        raise SystemExit("--audio-limit 必须大于0")

    requested_source = _resolve_source_path(args.video)
    if args.job == "auto":
        source_fingerprint = _source_fingerprint(requested_source)
        manifest = create_job(str(requested_source))
        batch_id = manifest["batchId"]
        orchestration = dict(manifest.get("orchestration") or {})
        orchestration["sourceFingerprint"] = source_fingerprint
        manifest = update_manifest(batch_id, orchestration=orchestration)
        print(f"[0] 新建批次 {batch_id}")
    else:
        batch_id = args.job
        manifest = read_manifest(batch_id)
        require_transcribable_stage(manifest)
        requested_source, source_fingerprint = validate_job_source(
            manifest, requested_source)
        if not ((manifest.get("orchestration") or {}).get("sourceFingerprint")):
            orchestration = dict(manifest.get("orchestration") or {})
            orchestration["sourceFingerprint"] = source_fingerprint
            manifest = update_manifest(batch_id, orchestration=orchestration)
        print(f"[0] 续跑批次 {batch_id}")

    d = job_dir(batch_id)
    source_path = d / "semantic-source.json"
    media_duration_ms = probe_media_duration_ms(
        requested_source, str(FFPROBE_BIN))
    source_provenance = {
        "path": str(requested_source),
        **source_fingerprint,
        "mediaDurationMs": media_duration_ms,
    }

    if args.skip_asr:
        print("[1-2] 跳过 ASR，读取已有语义源：", source_path)
        existing_source = json.loads(source_path.read_text(encoding="utf-8"))
        utterances = existing_source["result"]["utterances"]
        timestamp_provenance = existing_source["result"].get(
            "wordTimestampProvenance")
    else:
        wav = d / "audio_tmp.wav"
        try:
            extract_audio(
                str(requested_source), str(FFMPEG_BIN), str(wav),
                args.audio_limit, args.audio_start,
                str(d / "logs" / "ffmpeg-extract.log"))
            utterances = transcribe_sensevoice(str(wav))
            offset_utterance_timestamps(
                utterances, round((args.audio_start or 0) * 1000))
            timestamp_provenance = "sensevoice-output-timestamp-v1"
        finally:
            if wav.exists():
                wav.unlink(missing_ok=True)

    if args.preserve_asr_surface:
        print("[字面] 保留ASR原始字面与真实字级时间戳")
        surface_quality = analyze_asr_surface(utterances)
        surface_report = {
            "version": 1,
            "normalizationSkipped": True,
            "before": surface_quality,
            "after": surface_quality,
            "changedUtterances": 0,
            "droppedPunctuationOnly": [],
            "changes": [],
        }
    else:
        simplified = normalize_utterances_simplified(utterances)
        print(f"[简体] 转换 {simplified['changedUtterances']} 句"
              f"，重建时间轴 {simplified['rebuiltWordTimelines']} 句")
        if simplified["rebuiltWordTimelines"]:
            timestamp_provenance = "normalized-linear-rebuilt"
        utterances, surface_report = normalize_utterance_surface(utterances)
        print(
            f"[标点] 规范 {surface_report['changedUtterances']} 句，"
            f"删除纯标点句段 {len(surface_report['droppedPunctuationOnly'])} 条，"
            f"待纠错句中标点 "
            f"{len(surface_report['after']['suspiciousInternalStops'])} 句，"
            f"待复核相邻复述 "
            f"{len(surface_report['after']['exactAdjacentRepeats'])} 处")

    surface_report_path = d / "asr-surface-report.json"
    write_json(surface_report_path, surface_report)
    if not surface_report["after"]["passed"]:
        quality = surface_report["after"]
        raise SystemExit(
            "字幕表面质量未通过，已停止进入纠错/选题："
            f"行首标点 {len(quality['leadingPunctuation'])}，"
            f"连续异常标点 {len(quality['repeatedPunctuation'])}，"
            f"纯标点句段 {len(quality['punctuationOnly'])}，"
            f"文字/时间轴不一致 {len(quality['textWordMismatches'])}。"
            f"详见 {surface_report_path}")
    source_range = None
    if args.audio_start is not None or args.audio_limit is not None:
        start_ms = round((args.audio_start or 0) * 1000)
        source_range = {
            "startMs": start_ms,
            "endMs": (start_ms + args.audio_limit * 1000
                      if args.audio_limit is not None else None),
            "targeted": True,
        }
    duration_validation = validate_transcript_duration(
        utterances, media_duration_ms,
        targeted=source_range is not None,
        allow_mismatch=args.allow_duration_mismatch)
    write_json(source_path, build_semantic_source(
        utterances, word_timestamp_provenance=timestamp_provenance,
        source_range=source_range,
        source_provenance=source_provenance,
        duration_validation=duration_validation))

    # 写 transcript.json（包含情绪数据）；--skip-asr 也同步修复历史产物。
    rows = [{
        "start": u["start_time"] / 1000.0,
        "end": u["end_time"] / 1000.0,
        "text": u["text"],
        "emotion": u.get("emotion", "NEUTRAL"),
        "has_applause": u.get("has_applause", False),
        "has_laughter": u.get("has_laughter", False),
        "has_music": u.get("has_music", False),
    } for u in utterances]
    (d / "transcript.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")

    dur_ms = max((u["end_time"] for u in utterances), default=0)
    write_review_md(
        utterances, requested_source.name, media_duration_ms,
        str(d / "语义审阅稿.md"))
    advance_stage(batch_id, "transcribed", artifacts={
        "semanticSource": "semantic-source.json",
        "transcript": "transcript.json",
        "review": "语义审阅稿.md",
        "utterances": len(utterances),
        "durationMs": dur_ms,
        "mediaDurationMs": media_duration_ms,
        "durationValidation": duration_validation,
        "sourceProvenance": source_provenance,
        "sourceRange": source_range,
        "asrSurfaceReport": "asr-surface-report.json",
        "asrSurfaceChanged": surface_report["changedUtterances"],
        "asrSurfaceDroppedPunctuationOnly": len(
            surface_report["droppedPunctuationOnly"]),
        "asrSurfacePunctuationReview": len(
            surface_report["after"]["suspiciousInternalStops"]),
        "asrSurfaceRepeatReview": len(
            surface_report["after"]["exactAdjacentRepeats"]),
    })
    print(f"[完成] {batch_id}：{len(utterances)} 句，时长 {ms_to_clock(dur_ms)}")
    print(f"      产物：{d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

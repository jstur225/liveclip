#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Detect speech with FSMN-VAD and audit removable no-speech intervals.

This is deliberately separate from subtitle text and ASR word timestamps.
The production rule is: a continuous interval with no detected speech that is
strictly longer than one second is removed in full, together with its video.
"""
from __future__ import annotations

import argparse
from array import array
import hashlib
import json
import math
import sys
import time
import wave
from pathlib import Path

from .config import FFMPEG_BIN, ensure_utf8_stdout
from .core.job import job_dir, read_manifest, update_manifest
from .core.utils import read_json, write_json
from .transcribe import _resolve_modelscope_snapshot, extract_audio


SCHEMA_VERSION = 2
MODEL_ID = "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch"
MIN_NO_SPEECH_MS = 1000
KEEP_NO_SPEECH_MS = 0
VAD_MAX_END_SILENCE_MS = 500
WAVEFORM_NOISE_DBFS = -35.0
WAVEFORM_FRAME_MS = 10
WAVEFORM_MAX_BRIDGE_MS = 100
WAVEFORM_MIN_RANGE_MS = 80
MIN_VAD_CORROBORATION_MS = 200
WAVEFORM_BOUNDARY_EXPANSION_MS = 400
ARTIFACT_NAME = "speech-activity.json"


class SpeechActivityError(RuntimeError):
    """The VAD result cannot be trusted for production editing."""


def _fingerprint_path(path: Path) -> dict:
    digest = hashlib.sha256()
    if path.is_file():
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return {
            "kind": "file",
            "sizeBytes": path.stat().st_size,
            "sha256": digest.hexdigest(),
        }
    if not path.is_dir():
        raise SpeechActivityError(f"素材路径不存在：{path}")
    files = sorted(item for item in path.rglob("*") if item.is_file())
    if not files:
        raise SpeechActivityError(f"素材目录为空：{path}")
    for item in files:
        digest.update(item.relative_to(path).as_posix().encode("utf-8"))
        digest.update(str(item.stat().st_size).encode("ascii"))
        with item.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    return {"kind": "directory", "files": len(files), "sha256": digest.hexdigest()}


def _audio_duration_ms(path: Path) -> int:
    try:
        with wave.open(str(path), "rb") as handle:
            frames = handle.getnframes()
            rate = handle.getframerate()
    except (OSError, wave.Error) as error:
        raise SpeechActivityError(f"无法读取 VAD 临时音频：{error}") from None
    if frames <= 0 or rate <= 0:
        raise SpeechActivityError("VAD 临时音频为空")
    return round(frames * 1000 / rate)


def normalize_speech_segments(raw_segments: object, duration_ms: int) -> list[dict]:
    """Validate and merge the model's millisecond speech intervals."""
    if not isinstance(raw_segments, list):
        raise SpeechActivityError("FSMN-VAD 没有返回语音区间列表")
    normalized = []
    for index, raw in enumerate(raw_segments):
        if isinstance(raw, dict):
            start = raw.get("startMs", raw.get("start"))
            end = raw.get("endMs", raw.get("end"))
        elif isinstance(raw, (list, tuple)) and len(raw) >= 2:
            start, end = raw[0], raw[1]
        else:
            raise SpeechActivityError(f"FSMN-VAD 第 {index + 1} 个语音区间格式错误")
        try:
            start_ms = max(0, int(round(float(start))))
            end_ms = min(duration_ms, int(round(float(end))))
        except (TypeError, ValueError):
            raise SpeechActivityError(
                f"FSMN-VAD 第 {index + 1} 个语音区间不是有效毫秒数") from None
        if end_ms <= start_ms:
            raise SpeechActivityError(f"FSMN-VAD 第 {index + 1} 个语音区间倒置或为空")
        normalized.append({"startMs": start_ms, "endMs": end_ms})

    normalized.sort(key=lambda item: (item["startMs"], item["endMs"]))
    merged = []
    for item in normalized:
        previous = merged[-1] if merged else None
        if previous and item["startMs"] <= previous["endMs"]:
            previous["endMs"] = max(previous["endMs"], item["endMs"])
        else:
            merged.append(dict(item))
    return merged


def derive_no_speech_ranges(speech_segments: list[dict], duration_ms: int,
                            min_no_speech_ms: int = MIN_NO_SPEECH_MS) -> list[dict]:
    """Return full no-speech gaps strictly longer than the configured threshold."""
    if duration_ms <= 0:
        raise SpeechActivityError("音频时长必须大于 0")
    if min_no_speech_ms < 0:
        raise SpeechActivityError("无语音阈值不能为负数")
    cursor = 0
    ranges = []
    for segment in speech_segments:
        start_ms = int(segment["startMs"])
        end_ms = int(segment["endMs"])
        gap_ms = start_ms - cursor
        if gap_ms > min_no_speech_ms:
            ranges.append({
                "startMs": cursor,
                "endMs": start_ms,
                "durationMs": gap_ms,
                "reason": f"FSMN-VAD 检出无语音停顿 {gap_ms}ms（>{min_no_speech_ms}ms），整段删除",
            })
        cursor = max(cursor, end_ms)
    tail_ms = duration_ms - cursor
    if tail_ms > min_no_speech_ms:
        ranges.append({
            "startMs": cursor,
            "endMs": duration_ms,
            "durationMs": tail_ms,
            "reason": f"FSMN-VAD 检出无语音停顿 {tail_ms}ms（>{min_no_speech_ms}ms），整段删除",
        })
    return ranges


def _all_no_speech_gaps(speech_segments: list[dict], duration_ms: int) -> list[dict]:
    """Return every VAD gap, including sub-threshold gaps used as evidence."""
    cursor = 0
    gaps = []
    for segment in speech_segments:
        start_ms = int(segment["startMs"])
        end_ms = int(segment["endMs"])
        if start_ms > cursor:
            gaps.append({"startMs": cursor, "endMs": start_ms})
        cursor = max(cursor, end_ms)
    if duration_ms > cursor:
        gaps.append({"startMs": cursor, "endMs": duration_ms})
    return gaps


def _merge_low_energy_ranges(ranges: list[dict], *, max_bridge_ms: int) -> list[dict]:
    """Cluster low-energy runs separated only by very short incidental noises."""
    merged = []
    for item in sorted(ranges, key=lambda value: (value["startMs"], value["endMs"])):
        current = {
            "startMs": int(item["startMs"]),
            "endMs": int(item["endMs"]),
            "bridgedNoiseMs": int(item.get("bridgedNoiseMs", 0)),
        }
        previous = merged[-1] if merged else None
        gap_ms = current["startMs"] - previous["endMs"] if previous else None
        if previous and gap_ms <= max_bridge_ms:
            previous["endMs"] = max(previous["endMs"], current["endMs"])
            previous["bridgedNoiseMs"] += max(0, gap_ms) + current["bridgedNoiseMs"]
        else:
            merged.append(current)
    for item in merged:
        item["durationMs"] = item["endMs"] - item["startMs"]
    return merged


def detect_waveform_low_energy(audio_path: Path,
                               *, noise_dbfs: float = WAVEFORM_NOISE_DBFS,
                               frame_ms: int = WAVEFORM_FRAME_MS,
                               max_bridge_ms: int = WAVEFORM_MAX_BRIDGE_MS,
                               min_range_ms: int = WAVEFORM_MIN_RANGE_MS) -> list[dict]:
    """Detect low-energy clusters from the extracted PCM WAV.

    FSMN-VAD deliberately keeps endpoint padding and can split one visual pause
    around tiny clicks/breaths. The waveform layer only refines VAD evidence; it
    never authorizes a deletion by itself.
    """
    try:
        handle = wave.open(str(audio_path), "rb")
    except (OSError, wave.Error) as error:
        raise SpeechActivityError(f"无法读取波形检测音频：{error}") from None
    with handle:
        channels = handle.getnchannels()
        sample_width = handle.getsampwidth()
        sample_rate = handle.getframerate()
        total_frames = handle.getnframes()
        if channels <= 0 or sample_width != 2 or sample_rate <= 0 or total_frames <= 0:
            raise SpeechActivityError("波形检测只接受非空的 16-bit PCM WAV")
        frames_per_window = max(1, round(sample_rate * frame_ms / 1000))
        threshold = 32767 * math.pow(10.0, noise_dbfs / 20.0)
        low_runs = []
        run_start = None
        frame_cursor = 0
        while frame_cursor < total_frames:
            wanted = min(frames_per_window, total_frames - frame_cursor)
            raw = handle.readframes(wanted)
            samples = array("h")
            samples.frombytes(raw)
            if sys.byteorder != "little":
                samples.byteswap()
            rms = math.sqrt(sum(value * value for value in samples) / max(1, len(samples)))
            start_ms = round(frame_cursor * 1000 / sample_rate)
            frame_cursor += wanted
            end_ms = round(frame_cursor * 1000 / sample_rate)
            is_low = rms <= threshold
            if is_low and run_start is None:
                run_start = start_ms
            if not is_low and run_start is not None:
                low_runs.append({"startMs": run_start, "endMs": start_ms})
                run_start = None
            if frame_cursor >= total_frames and run_start is not None:
                low_runs.append({"startMs": run_start, "endMs": end_ms})
                run_start = None
    return [
        item for item in _merge_low_energy_ranges(
            low_runs, max_bridge_ms=max_bridge_ms)
        if item["durationMs"] >= min_range_ms
    ]


def derive_hybrid_no_speech_ranges(speech_segments: list[dict],
                                   waveform_ranges: list[dict],
                                   duration_ms: int,
                                   min_no_speech_ms: int = MIN_NO_SPEECH_MS) -> list[dict]:
    """Combine semantic VAD evidence with waveform boundary/cluster evidence."""
    vad_gaps = _all_no_speech_gaps(speech_segments, duration_ms)
    accepted = []
    for waveform in waveform_ranges:
        duration = int(waveform["endMs"]) - int(waveform["startMs"])
        if duration <= min_no_speech_ms:
            continue
        corroborating_gap = None
        for gap in vad_gaps:
            overlap = max(0, min(int(waveform["endMs"]), int(gap["endMs"]))
                          - max(int(waveform["startMs"]), int(gap["startMs"])))
            gap_duration = int(gap["endMs"]) - int(gap["startMs"])
            required = min(MIN_VAD_CORROBORATION_MS, max(1, gap_duration))
            if overlap >= required and overlap >= gap_duration * 0.5:
                corroborating_gap = gap
                break
        if corroborating_gap:
            refined_start = max(
                int(waveform["startMs"]),
                int(corroborating_gap["startMs"]) - WAVEFORM_BOUNDARY_EXPANSION_MS,
            )
            refined_end = min(
                int(waveform["endMs"]),
                int(corroborating_gap["endMs"]) + WAVEFORM_BOUNDARY_EXPANSION_MS,
            )
            duration = refined_end - refined_start
            if duration <= min_no_speech_ms:
                continue
            accepted.append({
                "startMs": refined_start,
                "endMs": refined_end,
                "durationMs": duration,
                "reason": (
                    f"FSMN-VAD 与波形共同确认无语音停顿 {duration}ms"
                    f"（>{min_no_speech_ms}ms），整段删除"
                ),
                "detectorEvidence": {
                    "vadCorroborated": True,
                    "waveformBridgedNoiseMs": int(waveform.get("bridgedNoiseMs", 0)),
                },
            })

    # Preserve a conservative VAD-only fallback when no waveform cluster can
    # refine a genuinely >1s model gap.
    for gap in vad_gaps:
        gap_duration = int(gap["endMs"]) - int(gap["startMs"])
        if gap_duration <= min_no_speech_ms:
            continue
        if any(item["startMs"] <= gap["startMs"] and item["endMs"] >= gap["endMs"]
               for item in accepted):
            continue
        accepted.append({
            "startMs": int(gap["startMs"]),
            "endMs": int(gap["endMs"]),
            "durationMs": gap_duration,
            "reason": (
                f"FSMN-VAD 检出无语音停顿 {gap_duration}ms"
                f"（>{min_no_speech_ms}ms），整段删除"
            ),
            "detectorEvidence": {"vadCorroborated": True, "waveformRefined": False},
        })

    merged = []
    for item in sorted(accepted, key=lambda value: (value["startMs"], value["endMs"])):
        previous = merged[-1] if merged else None
        if previous and item["startMs"] <= previous["endMs"]:
            previous["endMs"] = max(previous["endMs"], item["endMs"])
            previous["durationMs"] = previous["endMs"] - previous["startMs"]
        else:
            merged.append(dict(item))
    return merged


def _extract_raw_segments(result: object) -> object:
    if isinstance(result, list) and result:
        result = result[0]
    if not isinstance(result, dict):
        raise SpeechActivityError("FSMN-VAD 返回结构错误")
    for key in ("value", "segments", "timestamp"):
        value = result.get(key)
        if isinstance(value, list):
            return value
    raise SpeechActivityError("FSMN-VAD 返回结果缺少语音区间")


def detect_speech(audio_path: Path) -> tuple[list[dict], str]:
    """Run the approved local FSMN-VAD model and return raw speech intervals."""
    from funasr import AutoModel

    resolved_model = _resolve_modelscope_snapshot(MODEL_ID, "SENSEVOICE_VAD_MODEL_DIR")
    model = AutoModel(model=resolved_model, disable_update=True)
    # The model default (800ms) can bridge short non-speech actions into one
    # continuous segment. 500ms is the documented safe minimum and makes the
    # later >1000ms business threshold meaningful without clipping speech.
    result = model.generate(
        input=str(audio_path), disable_pbar=True,
        max_end_silence_time=VAD_MAX_END_SILENCE_MS)
    return _extract_raw_segments(result), str(resolved_model)


def artifact_fingerprint(payload: dict) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def artifact_is_current(batch_id: str, manifest: dict | None = None) -> bool:
    manifest = manifest or read_manifest(batch_id)
    path = job_dir(batch_id) / ARTIFACT_NAME
    if not path.is_file():
        return False
    try:
        payload = read_json(path)
        expected_source = _fingerprint_path(Path(manifest["sourcePath"]).resolve())
    except (OSError, KeyError, json.JSONDecodeError, SpeechActivityError):
        return False
    policy = payload.get("policy") or {}
    valid = (
        payload.get("schemaVersion") == SCHEMA_VERSION
        and payload.get("batchId") == batch_id
        and payload.get("detector") == "fsmn-vad"
        and payload.get("sourceFingerprint") == expected_source
        and policy.get("minNoSpeechMs") == MIN_NO_SPEECH_MS
        and policy.get("comparison") == "strictly_greater"
        and policy.get("keepNoSpeechMs") == KEEP_NO_SPEECH_MS
        and (payload.get("detectorConfig") or {}).get(
            "maxEndSilenceMs") == VAD_MAX_END_SILENCE_MS
        and (payload.get("detectorConfig") or {}).get(
            "waveformNoiseDbfs") == WAVEFORM_NOISE_DBFS
        and (payload.get("detectorConfig") or {}).get(
            "waveformMaxBridgeMs") == WAVEFORM_MAX_BRIDGE_MS
        and (payload.get("detectorConfig") or {}).get(
            "waveformBoundaryExpansionMs") == WAVEFORM_BOUNDARY_EXPANSION_MS
        and isinstance(payload.get("speechSegments"), list)
        and isinstance(payload.get("waveformLowEnergyRanges"), list)
        and isinstance(payload.get("noSpeechRanges"), list)
    )
    if not valid:
        return False
    expected_fp = (manifest.get("artifacts") or {}).get("speechActivityFingerprint")
    return expected_fp == artifact_fingerprint(payload)


def build_for_job(batch_id: str, *, force: bool = False) -> dict:
    manifest = read_manifest(batch_id)
    if not force and artifact_is_current(batch_id, manifest):
        return read_json(job_dir(batch_id) / ARTIFACT_NAME)
    source = Path(manifest["sourcePath"]).resolve()
    if not source.exists():
        raise SpeechActivityError(f"素材路径不存在：{source}")
    directory = job_dir(batch_id)
    wav_path = directory / ".speech-activity.tmp.wav"
    try:
        extract_audio(str(source), str(FFMPEG_BIN), str(wav_path))
        duration_ms = _audio_duration_ms(wav_path)
        raw_segments, resolved_model = detect_speech(wav_path)
        speech_segments = normalize_speech_segments(raw_segments, duration_ms)
        if not speech_segments:
            raise SpeechActivityError("FSMN-VAD 未检出任何人声，拒绝把整段素材当作可删除停顿")
        waveform_ranges = detect_waveform_low_energy(wav_path)
    finally:
        wav_path.unlink(missing_ok=True)
    no_speech = derive_hybrid_no_speech_ranges(
        speech_segments, waveform_ranges, duration_ms)
    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "batchId": batch_id,
        "detector": "fsmn-vad",
        "modelId": MODEL_ID,
        "resolvedModel": resolved_model,
        "detectorConfig": {
            "maxEndSilenceMs": VAD_MAX_END_SILENCE_MS,
            "waveformNoiseDbfs": WAVEFORM_NOISE_DBFS,
            "waveformFrameMs": WAVEFORM_FRAME_MS,
            "waveformMaxBridgeMs": WAVEFORM_MAX_BRIDGE_MS,
            "waveformMinRangeMs": WAVEFORM_MIN_RANGE_MS,
            "waveformBoundaryExpansionMs": WAVEFORM_BOUNDARY_EXPANSION_MS,
        },
        "sourceFingerprint": _fingerprint_path(source),
        "audioDurationMs": duration_ms,
        "policy": {
            "meaning": "连续无人讲话的区间",
            "minNoSpeechMs": MIN_NO_SPEECH_MS,
            "comparison": "strictly_greater",
            "keepNoSpeechMs": KEEP_NO_SPEECH_MS,
            "removeAudioAndVideo": True,
        },
        "speechSegments": speech_segments,
        "waveformLowEnergyRanges": waveform_ranges,
        "noSpeechRanges": no_speech,
        "summary": {
            "speechSegments": len(speech_segments),
            "removedRanges": len(no_speech),
            "removedMs": sum(item["durationMs"] for item in no_speech),
        },
        "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    path = directory / ARTIFACT_NAME
    write_json(path, payload)
    update_manifest(batch_id, artifacts={
        "speechActivity": ARTIFACT_NAME,
        "speechActivityFingerprint": artifact_fingerprint(payload),
        "speechActivityRemovedRanges": len(no_speech),
        "speechActivityRemovedMs": payload["summary"]["removedMs"],
    })
    return payload


def main() -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="FSMN-VAD 无语音停顿检测")
    parser.add_argument("--job", required=True, help="batch-id")
    parser.add_argument("--force", action="store_true", help="忽略有效缓存并重新检测")
    args = parser.parse_args()
    from .production_events import progress
    with progress(args.job, "speech_activity"):
        payload = build_for_job(args.job, force=args.force)
    summary = payload["summary"]
    print(
        f"[无语音检测] {args.job}：{summary['removedRanges']} 段，"
        f"预计删除 {summary['removedMs'] / 1000:.3f} 秒；未执行渲染"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

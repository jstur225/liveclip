"""Independent local Paraformer transcription for selected-source windows."""
from __future__ import annotations

import os
from pathlib import Path
import wave

from . import config
from .core.chinese import to_simplified_preserving_terms
from .transcribe import _resolve_modelscope_snapshot, extract_audio

MODEL_ID = "iic/speech_paraformer-large-vad-punc_asr_nat-zh-cn-16k-common-vocab8404-pytorch"


class SubtitleAsrError(RuntimeError):
    pass


def file_signature(path: Path) -> dict:
    stat = path.stat()
    return {"path": str(path.resolve()), "size": stat.st_size, "mtimeNs": stat.st_mtime_ns}


def validate_segments(raw: object, start_ms: int, end_ms: int) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise SubtitleAsrError("二次识别未返回文字，不能标记为零疑点")
    result = []
    for segment in raw:
        try:
            start, end = int(segment["startMs"]), int(segment["endMs"])
            text = str(segment["text"]).strip()
        except (KeyError, TypeError, ValueError):
            raise SubtitleAsrError("二次识别时间或文字字段无效") from None
        if not start_ms <= start < end <= end_ms or not text:
            raise SubtitleAsrError("二次识别时间越界或文字为空")
        if result and start < result[-1]["startMs"]:
            raise SubtitleAsrError("二次识别时间倒序")
        result.append({"startMs": start, "endMs": end, "text": text})
    return result


def normalize_recognition(raw, start_ms: int, end_ms: int) -> dict:
    adjustments = raw.get("timestampAdjustments") if isinstance(raw, dict) else None
    if isinstance(raw, dict):
        if (raw.get("segments") == [] and raw.get("silenceConfirmed") is True
                and isinstance(raw.get("vadModel"), str) and raw["vadModel"]):
            return raw
        raw = raw.get("segments")
    result = {"segments": validate_segments(raw, start_ms, end_ms), "silenceConfirmed": False}
    if adjustments:
        result["timestampAdjustments"] = adjustments
    return result


def normalize_model_segments(segments: list[dict], start_ms: int, end_ms: int) -> dict:
    """Clamp only Paraformer's one-frame tail rounding; retain every word.

    The installed timestamp generator uses 10 ms * 6 / 3 = 20 ms frames.
    Cache validation remains strict. Larger overruns and collapsed spans fail.
    """
    normalized, adjustments = [], []
    for index, segment in enumerate(segments):
        part = dict(segment)
        if end_ms < part["endMs"] <= end_ms + 20:
            adjustments.append({"segmentIndex": index, "rawEndMs": part["endMs"], "endMs": end_ms})
            part["endMs"] = end_ms
        normalized.append(part)
    result = {"segments": validate_segments(normalized, start_ms, end_ms), "silenceConfirmed": False}
    if adjustments:
        result["timestampAdjustments"] = adjustments
    return result


class ParaformerRecognizer:
    """Load the installed model lazily and reuse it within one batch."""

    def __init__(self):
        try:
            self.model_dir = _resolve_modelscope_snapshot(
                MODEL_ID, "LIVECLIP_SUBTITLE_RECHECK_MODEL_DIR")
            self.vad_dir = _resolve_modelscope_snapshot(
                "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch", "SENSEVOICE_VAD_MODEL_DIR")
            self.punc_dir = _resolve_modelscope_snapshot(
                "iic/punc_ct-transformer_cn-en-common-vocab471067-large", "SENSEVOICE_PUNC_MODEL_DIR")
        except SystemExit as error:
            raise SubtitleAsrError(str(error)) from None
        import yaml
        model_config = yaml.safe_load((Path(self.model_dir) / "config.yaml").read_text(encoding="utf-8"))
        model_type = str((model_config or {}).get("model", ""))
        if not model_type.endswith("Paraformer"):
            raise SubtitleAsrError("字幕二次识别要求本地Paraformer模型，不能复用首轮SenseVoice")
        self.device = os.environ.get("LIVECLIP_SUBTITLE_RECHECK_DEVICE", "cpu")
        files = [file_signature(Path(folder) / name)
                 for folder in (self.model_dir, self.vad_dir, self.punc_dir)
                 for name in ("config.yaml", "model.pt")]
        self.configuration = {"backend": "local-paraformer-v1", "modelId": MODEL_ID,
                              "device": self.device, "files": files}
        self.model = None
        self.directory_audio = {}

    def __call__(self, source: Path, output: Path, start_ms: int, end_ms: int) -> list[dict] | dict:
        if self.model is None:
            os.environ["PATH"] = str(config.FFMPEG_BIN.parent) + os.pathsep + os.environ.get("PATH", "")
            from funasr import AutoModel
            self.model = AutoModel(
                model=self.model_dir, vad_model=self.vad_dir, punc_model=self.punc_dir,
                device=self.device, disable_update=True, disable_pbar=True)
        if source.is_dir():
            # Directory sources use the same ordered concatenation as the first ASR.
            combined = self.directory_audio.get(str(source))
            if combined is None:
                combined = output.parent / "source-audio.wav"
                extract_audio(str(source), str(config.FFMPEG_BIN), str(combined))
                self.directory_audio[str(source)] = combined
            source = combined
        extract_audio(str(source), str(config.FFMPEG_BIN), str(output),
                      start=start_ms / 1000, limit=(end_ms - start_ms) / 1000)
        with wave.open(str(output), "rb") as audio:
            actual_ms = audio.getnframes() * 1000 / audio.getframerate()
        if abs(actual_ms - (end_ms - start_ms)) > 100:
            raise SubtitleAsrError("抽取音频长度不足，未完成所需范围")
        raw = self.model.generate(input=str(output), cache={}, batch_size_s=60,
                                  sentence_timestamp=True, output_timestamp=True,
                                  disable_pbar=True)
        segments = []
        for item in raw or []:
            sentences = item.get("sentence_info") or []
            if not sentences:
                if not str(item.get("text", "")).strip():
                    continue
                raise SubtitleAsrError("Paraformer缺少句级时间戳，不能定位疑点")
            for sentence in sentences:
                text = to_simplified_preserving_terms(sentence.get("text", "")).strip()
                if text:
                    segments.append({"startMs": start_ms + int(sentence["start"]),
                                     "endMs": start_ms + int(sentence["end"]), "text": text})
        if not segments:
            from .speech_activity import detect_speech
            speech, vad_model = detect_speech(output)
            if speech:
                raise SubtitleAsrError("窗口有人声但未返回文字，需重试或人工核听")
            return {"segments": [], "silenceConfirmed": True, "vadModel": vad_model}
        return normalize_model_segments(segments, start_ms, end_ms)

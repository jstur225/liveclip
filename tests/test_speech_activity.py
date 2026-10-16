import wave

import pipeline.core.job as job_state
import pipeline.speech_activity as speech_activity
from pipeline.core.utils import read_json


def test_no_speech_rule_is_strictly_greater_than_one_second_and_removes_all():
    speech = speech_activity.normalize_speech_segments(
        [[0, 500], [1500, 2000], [3101, 4000]], 5001)

    ranges = speech_activity.derive_no_speech_ranges(speech, 5001)

    # 500->1500 and 4000->5001 prove the threshold is strict, not >=.
    assert [(item["startMs"], item["endMs"]) for item in ranges] == [
        (2000, 3101),
        (4000, 5001),
    ]
    assert all(item["durationMs"] == item["endMs"] - item["startMs"]
               for item in ranges)


def test_overlapping_vad_segments_are_merged_before_gap_detection():
    speech = speech_activity.normalize_speech_segments(
        [[100, 900], [800, 1400], [2600, 3000]], 3500)

    assert speech == [
        {"startMs": 100, "endMs": 1400},
        {"startMs": 2600, "endMs": 3000},
    ]
    ranges = speech_activity.derive_no_speech_ranges(speech, 3500)
    assert [(item["startMs"], item["endMs"]) for item in ranges] == [
        (1400, 2600),
    ]


def test_waveform_cluster_refines_vad_padding_to_real_silence_boundaries():
    speech = [{"startMs": 0, "endMs": 67040},
              {"startMs": 68540, "endMs": 90000}]
    waveform = [{
        "startMs": 66804, "endMs": 68556,
        "durationMs": 1752, "bridgedNoiseMs": 0,
    }]

    ranges = speech_activity.derive_hybrid_no_speech_ranges(
        speech, waveform, 90000)

    assert [(item["startMs"], item["endMs"]) for item in ranges] == [
        (66804, 68556),
    ]


def test_short_vad_gap_can_confirm_one_second_waveform_cluster():
    speech = [{"startMs": 0, "endMs": 82170},
              {"startMs": 82750, "endMs": 90000}]
    waveform = [{
        "startMs": 81858, "endMs": 83053,
        "durationMs": 1195, "bridgedNoiseMs": 108,
    }]

    ranges = speech_activity.derive_hybrid_no_speech_ranges(
        speech, waveform, 90000)

    assert [(item["startMs"], item["endMs"]) for item in ranges] == [
        (81858, 83053),
    ]
    assert ranges[0]["detectorEvidence"]["waveformBridgedNoiseMs"] == 108


def test_job_artifact_is_audited_cached_and_does_not_render(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    source_manifest = tmp_path / "workspace" / "raw" / "source-manifest.json"
    monkeypatch.setattr(job_state, "JOBS_DIR", jobs)
    monkeypatch.setattr(job_state, "SOURCE_MANIFEST", source_manifest)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source-media")
    manifest = job_state.create_job(str(source))
    batch_id = manifest["batchId"]

    def fake_extract(_source, _ffmpeg, target, _limit=None):
        with wave.open(str(target), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(b"\0\0" * 16000 * 4)

    calls = []

    def fake_detect(_audio):
        calls.append("vad")
        return [[0, 800], [2100, 4000]], "local-vad"

    monkeypatch.setattr(speech_activity, "extract_audio", fake_extract)
    monkeypatch.setattr(speech_activity, "detect_speech", fake_detect)
    monkeypatch.setattr(speech_activity, "detect_waveform_low_energy", lambda _audio: [{
        "startMs": 800, "endMs": 2100, "durationMs": 1300,
        "bridgedNoiseMs": 0,
    }])

    first = speech_activity.build_for_job(batch_id)
    second = speech_activity.build_for_job(batch_id)

    assert calls == ["vad"]
    assert first == second
    assert first["noSpeechRanges"] == [{
        "startMs": 800,
        "endMs": 2100,
        "durationMs": 1300,
        "reason": "FSMN-VAD 与波形共同确认无语音停顿 1300ms（>1000ms），整段删除",
        "detectorEvidence": {
            "vadCorroborated": True,
            "waveformBridgedNoiseMs": 0,
        },
    }]
    assert not list(job_state.job_dir(batch_id).glob("*.mp4"))
    stored = read_json(job_state.job_dir(batch_id) / "speech-activity.json")
    assert stored["policy"]["keepNoSpeechMs"] == 0
    assert stored["detectorConfig"]["maxEndSilenceMs"] == 500
    assert stored["detectorConfig"]["waveformMaxBridgeMs"] == 100
    assert speech_activity.artifact_is_current(batch_id)

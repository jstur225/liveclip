"""菲一月运本地配乐。15% 是响度校准后的增益上限。"""

import hashlib
import json
import re
import subprocess
from pathlib import Path

import numpy as np

from .config import FFMPEG_BIN, ROOT
from .monthly_story import ACTIONS, need

LIBRARY = ROOT / "素材" / "BGM背景音频素材" / "菲一月运-国风"
RATE = 44100
RAW = ["-f", "f32le", "-ar", str(RATE), "-ac", "2"]
LEVEL = 0.15


def library():
    return {
        p.name: p
        for p in sorted(LIBRARY.glob("*.mp3"))
        if p.is_file() and p.resolve().parent == LIBRARY.resolve()
    }


def check(sound, chapters):
    need(
        isinstance(sound, dict)
        and set(sound) == {"tracks", "foley"}
        and type(sound["foley"]) is bool
        and isinstance(sound["tracks"], list)
        and len(sound["tracks"]) in (0, 1, len(chapters))
        and all(
            isinstance(s, str) and Path(s).name == s and s.endswith(".mp3")
            for s in sound["tracks"]
        ),
        "曲目须来自月运曲库，整片一首、每章一首或空数组",
    )


def bind(design):
    sound = design.get("sound", {"tracks": [], "foley": False})
    check(sound, design["chapters"])
    paths = library()
    result = {}
    for name in sorted(set(sound["tracks"])):
        need(name in paths, "本地月运曲库缺少选曲，请重新选择或明确使用原声")
        with paths[name].open("rb") as f:
            result[name] = hashlib.file_digest(f, "sha256").hexdigest()
    return result


def decode(path, duration):
    data = subprocess.check_output(
        [
            FFMPEG_BIN,
            "-v",
            "error",
            "-xerror",
            "-i",
            path,
            "-map",
            "0:a:0",
            "-t",
            str(duration),
            *RAW,
            "-",
        ]
    )
    a = np.frombuffer(data, dtype="<f4").reshape(-1, 2)
    need(len(a) > 0 and np.isfinite(a).all(), "音频解码为空或异常")
    return a


def measure(path=None, pcm=None):
    source = [*RAW, "-i", "-"] if pcm is not None else ["-i", path]
    ret = subprocess.run(
        [
            FFMPEG_BIN,
            "-hide_banner",
            "-nostats",
            "-xerror",
            *source,
            "-map",
            "0:a:0",
            "-af",
            "loudnorm=I=-16:TP=-1.5:LRA=9:print_format=json",
            "-f",
            "null",
            "-",
        ],
        input=pcm.tobytes() if pcm is not None else None,
        capture_output=True,
        check=True,
    )
    report = json.loads(re.findall(rb'\{[^{}]*"input_i"[^{}]*\}', ret.stderr)[-1])
    lu, peak = float(report["input_i"]), float(report["input_tp"])
    need(np.isfinite(lu) and np.isfinite(peak), "音频无可测响度，请核听原片或配乐")
    return {"lufs": lu, "truePeakDb": peak}


def loop(track, n):
    need(len(track) >= RATE, "配乐不足一秒")
    if len(track) >= n:
        return track[:n]
    fade = min(RATE, len(track) // 4)
    ramp = np.linspace(0, 1, fade, dtype="f")[:, None]
    out = np.empty((n, 2), dtype="f")
    end = len(track)
    out[:end] = track
    while end < n:
        out[end - fade : end] = out[end - fade : end] * (1 - ramp) + track[:fade] * ramp
        size = min(n - end, len(track) - fade)
        out[end : end + size] = track[fade : fade + size]
        end += size
    return out


def envelope(voice):
    # 20ms windows with look-ahead and a slower release. Never boost a pause.
    step = RATE // 50
    rms = np.sqrt(
        np.add.reduceat(np.mean(voice**2, axis=1), np.arange(0, len(voice), step))
        / step
    )
    threshold = max(0.004, float(np.percentile(rms, 85)) * 0.23)
    activity = np.clip(rms / threshold, 0, 1)
    for i in range(len(activity) - 2, -1, -1):
        activity[i] = max(activity[i], activity[i + 1] - 0.19)
    for i in range(1, len(activity)):
        activity[i] = max(activity[i], activity[i - 1] - 0.045)
    return np.interp(
        np.arange(len(voice)), np.arange(len(activity)) * step, 1 - 0.34 * activity
    ).astype("f")


def effect(name):
    t = np.arange(int(0.46 * RATE)) / RATE
    rng = np.random.default_rng(318)
    noise = rng.standard_normal(len(t))
    if name == "paper":
        y = (
            (noise - np.roll(noise, 1))
            * np.sin(np.pi * t / 0.46) ** 2
            * (0.6 + 0.4 * np.cos(46 * t))
        )
    elif name == "water":
        y = np.sin(2 * np.pi * (420 * t + 740 * t * t)) * np.exp(-13 * t)
    elif name == "wood":
        y = (np.sin(2 * np.pi * 320 * t) + noise * 0.23) * np.exp(-32 * t)
    else:
        y = (
            np.sin(2 * np.pi * 1180 * t) + 0.44 * np.sin(2 * np.pi * 1890 * t)
        ) * np.exp(-10 * t)
    y *= np.minimum(1, t / 0.005) * np.minimum(1, (0.46 - t) / 0.04)
    return (y / np.max(np.abs(y))).astype("f")


def mix(source, plan, target):
    sound = plan["sound"]
    paths = library()
    n = round(plan["durationMs"] * RATE / 1000)
    voice = decode(source, n / RATE)
    need(abs(len(voice) - n) <= RATE * 0.12, "月运原片音画时长不符，请核对")
    voice = np.pad(voice[:n], ((0, max(0, n - len(voice))), (0, 0)))
    voice_level = measure(pcm=voice)["lufs"]
    bed = np.zeros_like(voice)
    tracks = sound["tracks"]
    runs = []
    for i, name in enumerate(tracks):
        if not runs or runs[-1][1] != name:
            runs.append((round(plan["chapters"][i]["startMs"] * RATE / 1000), name))
    log = []
    for i, (start, name) in enumerate(runs):
        stop = runs[i + 1][0] if i + 1 < len(runs) else n
        tail = min(RATE, ((runs[i + 2][0] if i + 2 < len(runs) else n) - stop) // 2)
        size = stop + tail - start
        need(size >= RATE // 2, "配乐段过短，请合并相邻曲目")
        need(name in paths, "月运选曲已丢失")
        pcm = loop(decode(paths[name], max(1, size / RATE)), size)
        lu = measure(pcm=pcm)["lufs"]
        gain = 10 ** ((min(-16, voice_level) - lu) / 20) * LEVEL
        if i:
            fade = min(RATE, (stop - start) // 2)
            ramp = np.sin(np.linspace(0, np.pi / 2, fade, dtype="f"))[:, None] ** 2
            bed[start : start + fade] *= 1 - ramp
            bed[start : start + fade] += pcm[:fade] * gain * ramp
        else:
            fade = 0
        bed[start + fade : stop + tail] = pcm[fade:] * gain
        log.append(
            {
                "name": name,
                "startMs": round(start * 1000 / RATE),
                "inputLufs": lu,
                "gain": round(gain, 5),
            }
        )
    attack = min(int(0.8 * RATE), n // 4)
    release = min(3 * RATE, n // 3)
    duck = envelope(voice)
    bed *= duck[:, None]
    bed[:attack] *= np.sin(np.linspace(0, np.pi / 2, attack))[:, None] ** 2
    bed[-release:] *= np.cos(np.linspace(0, np.pi / 2, release))[:, None] ** 2
    effects = []
    for e in plan["events"]:
        if "story" not in e or not sound["foley"]:
            continue
        s = e["story"]
        if s["kind"] == "original":
            continue
        name = ACTIONS[s["kind"]][-1]
        at = s["atMs"] if name == "paper" else s["finishMs"]
        offset = round(at * RATE / 1000)
        y = effect(name)
        bed[offset : offset + len(y)] += y[:, None] * min(
            0.032, 10 ** ((voice_level - 13) / 20)
        )
        effects.append({"atMs": at, "kind": name})
    bed += voice
    # One global attenuation only when needed, with AAC headroom.
    peak = measure(pcm=bed)["truePeakDb"]
    trim = min(0, -2 - peak)
    bed *= 10 ** (trim / 20)
    bed.astype("<f4", copy=False).tofile(target)
    return {
        "tracks": log,
        "volumeCap": LEVEL,
        "voiceLufs": voice_level,
        "trimDb": round(trim, 2),
        "duckRange": [round(float(duck.min()), 3), round(float(duck.max()), 3)],
        "effects": effects,
    }

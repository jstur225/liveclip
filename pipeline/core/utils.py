# -*- coding: utf-8 -*-
"""通用工具：时间格式化、标点判断、JSON/文本原子写、子进程执行（日志落文件）。

集中提供批次文件原子写入、时间格式化与本地子进程执行能力。
"""
import json
import os
import re
import subprocess
import tempfile
import unicodedata
from pathlib import Path

PUNCT = set("，。！？、；：,.!?;:…—~·\"'“”‘’（）()[]【】《》<>「」『』\n\r\t ")


def is_punct(ch: str) -> bool:
    if ch in PUNCT:
        return True
    cat = unicodedata.category(ch)
    return cat.startswith("P") or cat == "Zs" or ch.isspace()


def ms_to_clock(ms: float, with_ms: bool = True) -> str:
    """毫秒 → HH:MM:SS.mmm（与 newcut 的 secondsToClock 对齐）。"""
    sec = max(0.0, ms / 1000.0)
    whole = int(sec)
    h = whole // 3600
    m = (whole % 3600) // 60
    s = whole % 60
    base = f"{h:02d}:{m:02d}:{s:02d}"
    if not with_ms:
        return base
    millis = round((sec - whole) * 1000)
    return f"{base}.{millis:03d}"


def read_json(path) -> object:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, obj) -> None:
    atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2))


def atomic_write(path, text: str) -> None:
    """Write through a unique sibling temp file, then atomically replace.

    A fixed ``.tmp`` name is not concurrency-safe: two processes can overwrite
    or remove each other's temporary file even when the final replace is atomic.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="", delete=False,
                dir=p.parent, prefix=f".{p.name}.", suffix=".tmp") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            tmp = Path(handle.name)
        os.replace(tmp, p)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def run_cmd(cmd: list, *, cwd=None, log_file=None, timeout=7200, quiet=True,
            env=None, capture=False):
    """执行子进程；stdout/stderr 落日志文件。非零退出抛 RuntimeError（附日志尾部）。
    env 传入则完整覆盖子进程环境。
    capture 传入则捕获 stdout/stderr（proc.stdout 可用），互斥于 log_file。"""
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
    kwargs = dict(cwd=cwd, timeout=timeout)
    if env is not None:
        kwargs["env"] = env
    try:
        if capture:
            proc = subprocess.run(cmd, capture_output=True,
                                  stdin=subprocess.DEVNULL, **kwargs)
        elif log_file:
            with open(log_file, "wb") as fh:
                proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, **kwargs)
        elif quiet:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                  **kwargs)
        else:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, **kwargs)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"命令超时（>{timeout}s）：{cmd[0]}") from None
    except OSError as ex:
        raise RuntimeError(f"无法执行 {cmd[0]}：{ex}") from None
    if proc.returncode != 0:
        tail = ""
        if log_file and Path(log_file).exists():
            tail = "\n".join(Path(log_file).read_text(
                encoding="utf-8", errors="replace").splitlines()[-15:])
        elif capture:
            captured = b"\n".join(part for part in (
                proc.stdout or b"", proc.stderr or b"") if part)
            tail = "\n".join(captured.decode(
                "utf-8", errors="replace").splitlines()[-15:])
        raise RuntimeError(
            f"命令失败（exit {proc.returncode}）：{' '.join(cmd[:4])}…\n{tail}"
        )
    return proc


def log_tail(log_file) -> str:
    """读取日志最后 N 行（供 agent 汇报）。"""
    if not log_file or not Path(log_file).exists():
        return "(无日志)"
    lines = Path(log_file).read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-15:])

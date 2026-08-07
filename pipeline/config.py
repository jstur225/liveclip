# -*- coding: utf-8 -*-
"""liveclip 全局配置：路径、.env 加载、外部可执行文件。

凭据只从 .env 读取，任何环节不得打印密钥值。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JOBS_DIR = ROOT / "jobs"
WORKSPACE_DIR = ROOT / "workspace"
RAW_DIR = WORKSPACE_DIR / "raw"
SOURCE_MANIFEST = RAW_DIR / "source-manifest.json"
# 占位默认：load_dotenv() 会用 WHISPER_MODEL（.env 可覆盖）重算，默认 large-v3-turbo
MODEL_DIR = ROOT / "models" / "faster-whisper-large-v3-turbo"
FFMPEG_BIN = ROOT / "ffmpeg" / "bin" / "ffmpeg.exe"
FFPROBE_BIN = ROOT / "ffmpeg" / "bin" / "ffprobe.exe"
NODE_EXE = os.environ.get(
    "NODE_EXE",
    r"C:\Users\Win11\.workbuddy\binaries\node\versions\22.22.2\node.exe",
)

DEEPSEEK_API_KEY = ""
DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEEPSEEK_MODEL = "deepseek-chat"

FEISHU_APP_ID = ""
FEISHU_APP_SECRET = ""
FEISHU_BASE_TOKEN = ""
FEISHU_TABLE_ID = ""
FEISHU_BATCH_TABLE_ID = ""


def load_env_file(path) -> None:
    """从 .env 文件加载键值到环境变量（已存在的环境变量优先，不覆盖）。"""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def write_env_file(path, pairs) -> None:
    """把 {key: value} 合并写回 .env（保留其余行，注释与格式原样）。"""
    p = Path(path)
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    new_lines, written = [], set()
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in pairs:
                new_lines.append(f"{k}={pairs[k]}")
                written.add(k)
                continue
        new_lines.append(line)
    for k, v in pairs.items():
        if k not in written:
            new_lines.append(f"{k}={v}")
    p.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")


def load_dotenv() -> None:
    """启动时加载项目根 .env（幂等）。"""
    global MODEL_DIR
    global DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEEPSEEK_MODEL
    global FEISHU_APP_ID, FEISHU_APP_SECRET, FEISHU_BASE_TOKEN, FEISHU_TABLE_ID
    global FEISHU_BATCH_TABLE_ID
    load_env_file(ROOT / ".env")
    load_env_file(ROOT / ".env.local")
    MODEL_DIR = ROOT / "models" / os.environ.get("WHISPER_MODEL", "faster-whisper-large-v3-turbo")
    DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
    DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
    FEISHU_APP_ID = os.environ.get("FEISHU_APP_ID", "")
    FEISHU_APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "")
    FEISHU_BASE_TOKEN = os.environ.get("FEISHU_BASE_TOKEN", "")
    FEISHU_TABLE_ID = os.environ.get("FEISHU_TABLE_ID", "")
    FEISHU_BATCH_TABLE_ID = os.environ.get("FEISHU_BATCH_TABLE_ID", "")


def require_deepseek() -> None:
    if not DEEPSEEK_API_KEY:
        raise SystemExit(
            "缺少 DEEPSEEK_API_KEY：请把密钥填进项目根 .env（不要贴在对话里）。"
        )


def feishu_configured() -> bool:
    return bool(FEISHU_APP_ID and FEISHU_APP_SECRET and FEISHU_BASE_TOKEN and FEISHU_TABLE_ID)


def ensure_utf8_stdout() -> None:
    """Windows 控制台默认 GBK，统一重配为 UTF-8，避免日志乱码。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


load_dotenv()

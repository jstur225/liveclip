# -*- coding: utf-8 -*-
"""liveclip 全局配置：路径、项目环境加载、外部可执行文件。

凭据只从 LiveClip 专用覆盖或项目环境文件读取，任何环节不得打印密钥值。
"""
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JOBS_DIR = ROOT / "jobs"
WORKSPACE_DIR = ROOT / "workspace"
RAW_DIR = WORKSPACE_DIR / "raw"
SOURCE_MANIFEST = RAW_DIR / "source-manifest.json"
FFMPEG_BIN = ROOT / "ffmpeg" / "bin" / "ffmpeg.exe"
FFPROBE_BIN = ROOT / "ffmpeg" / "bin" / "ffprobe.exe"
NODE_EXE = os.environ.get("NODE_EXE") or shutil.which("node") or "node"
FEISHU_APP_ID = ""
FEISHU_APP_SECRET = ""
FEISHU_BASE_TOKEN = ""
FEISHU_TABLE_ID = ""
FEISHU_CHEN_ANYI_TABLE_ID = ""
FEISHU_HONGLIAN_TABLE_ID = ""
FEISHU_FEIYI_TABLE_ID = ""
FEISHU_BATCH_TABLE_ID = ""

# 纠错词表（飞书 Base 是唯一真源；本地只保存每批次只读快照）
CORRECTION_LEXICON_BASE_TOKEN = ""
CORRECTION_LEXICON_TABLE_ID = ""
CORRECTION_LEXICON_RECOGNIZED_FIELD = "识别词"
CORRECTION_LEXICON_CORRECTED_FIELD = "纠正词"
CORRECTION_LEXICON_CONTEXT_FIELD = "上下文"
LARK_CLI = "lark-cli"

FLUXPORT_API_KEY = ""
FLUXPORT_BASE_URL = "https://api.uselg.top/v1"
FLUXPORT_MODEL = "gpt-image-2"
COVER_IMAGE_BACKEND = "fluxport"
AUTO_COVER_PIPELINE_ENABLED = False
XINGZUO_COVER_SKILL_DIR: Path | None = None
XINGZUO_COVER_STATE_DIR: Path | None = None

# ─── 封面模板配置 ─────────────────────────────────────────────────────────────
COVER_TEMPLATES = {
    "BG-01": {
        "name_cn": "黑金四象限",
        "approval_status": "local_ready_api_pending",
        "description": "黑色背景+金色大字+四象限布局，适合知识/职场/认知类内容",
        "variants": [
            ("v1_gesture", "保留更多躯干和真实手势，强调动感和教学能量"),
            ("v2_closeup", "更近的裁剪，保留完整头部和重要手势，强调面部清晰度和信任感"),
            ("v3_editorial", "使用不对称裁剪或更结构化的负空间，强调层次感和设计感"),
        ],
    },
    "SH-01": {
        "name_cn": "社交知识博主",
        "approval_status": "approved",
        "description": "低饱和冷灰蓝背景+紫色文字+手绘贴纸，适合社交/情商/职场沟通类内容",
        "variants": [
            ("v1_职场硬核", "去掉手绘贴纸，背景改为深灰#2D2D2D，标题改为白色加粗无描边，副标题用亮黄#FFD700，人物剪影改为蓝色#1A73E8，整体气质从亲切转向专业权威"),
            ("v2_情感共鸣", "背景改为暖粉#F5E6E0，主标题改为玫瑰红#C94060，副标题用深棕#5C3D2E，贴纸改为粉色爱心和暖色手绘元素，剪影改为粉色#E8A0BF，整体气质温暖治愈"),
            ("v3_极简高冷", "去掉所有贴纸和剪影衬底，背景改为纯白#FFFFFF，标题改为纯黑#000000无描边，副标题用灰#666666，只保留人物+标题的极简结构"),
        ],
    },
    "CP-01": {
        "name_cn": "粉色做旧大字",
        "approval_status": "approved",
        "description": "做旧纹理粗体大字+实景照片穿插排版，适合情侣/年度总结/情感故事类内容",
        "variants": [
            ("v1_深蓝年度", "颜色改为深蓝#1A237E + 金色#FFD700，纹理改为金属质感，英文改为YEAR IN REVIEW，适合年终复盘/年度Best Of"),
            ("v2_薄荷清新", "颜色改为薄荷绿#26A69A + 奶白#FAF9F6，做旧纹理改为水彩晕染效果，适合生活方式/闺蜜/轻松日常"),
            ("v3_暗黑白字", "背景压暗至#1A1A1A，文字改白#FFFFFF + 做旧纹理，身份标签改白色描边无底色，适合深度情感/反思类内容"),
        ],
    },
}
DEFAULT_COVER_TEMPLATE = "CP-01"


def read_env_file(path) -> dict[str, str]:
    """读取简单 dotenv 文件，不改动当前进程环境。"""
    p = Path(path)
    if not p.exists():
        return {}
    values = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def load_env_file(path) -> None:
    """从 .env 文件加载键值到环境变量（已存在的环境变量优先，不覆盖）。"""
    for key, value in read_env_file(path).items():
        os.environ.setdefault(key, value)


def liveclip_setting(name: str, project_values: dict[str, str],
                     default: str = "") -> str:
    """读取项目设置，隔离 Hermes 等父进程的同名平台凭据。

    LIVECLIP_* 是显式进程级覆盖；否则项目 .env/.env.local 是本项目真源；
    只有项目文件未配置时才回退到通用环境变量。
    """
    override_name = f"LIVECLIP_{name}"
    if override_name in os.environ:
        return os.environ[override_name]
    if name in project_values:
        return project_values[name]
    return os.environ.get(name, default)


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
    global NODE_EXE
    global FEISHU_APP_ID, FEISHU_APP_SECRET, FEISHU_BASE_TOKEN, FEISHU_TABLE_ID
    global FEISHU_CHEN_ANYI_TABLE_ID, FEISHU_HONGLIAN_TABLE_ID
    global FEISHU_FEIYI_TABLE_ID
    global FEISHU_BATCH_TABLE_ID
    global CORRECTION_LEXICON_BASE_TOKEN, CORRECTION_LEXICON_TABLE_ID
    global CORRECTION_LEXICON_RECOGNIZED_FIELD, CORRECTION_LEXICON_CORRECTED_FIELD
    global CORRECTION_LEXICON_CONTEXT_FIELD
    global LARK_CLI
    global FLUXPORT_API_KEY, FLUXPORT_BASE_URL, FLUXPORT_MODEL
    global AUTO_COVER_PIPELINE_ENABLED, COVER_IMAGE_BACKEND
    global XINGZUO_COVER_SKILL_DIR, XINGZUO_COVER_STATE_DIR
    project_values = read_env_file(ROOT / ".env")
    project_values.update(read_env_file(ROOT / ".env.local"))
    load_env_file(ROOT / ".env")
    load_env_file(ROOT / ".env.local")
    NODE_EXE = os.environ.get("NODE_EXE") or shutil.which("node") or "node"
    FEISHU_APP_ID = liveclip_setting("FEISHU_APP_ID", project_values)
    FEISHU_APP_SECRET = liveclip_setting("FEISHU_APP_SECRET", project_values)
    FEISHU_BASE_TOKEN = liveclip_setting("FEISHU_BASE_TOKEN", project_values)
    FEISHU_TABLE_ID = liveclip_setting("FEISHU_TABLE_ID", project_values)
    FEISHU_CHEN_ANYI_TABLE_ID = liveclip_setting(
        "FEISHU_CHEN_ANYI_TABLE_ID", project_values, FEISHU_TABLE_ID)
    FEISHU_HONGLIAN_TABLE_ID = liveclip_setting(
        "FEISHU_HONGLIAN_TABLE_ID", project_values)
    FEISHU_FEIYI_TABLE_ID = liveclip_setting(
        "FEISHU_FEIYI_TABLE_ID", project_values)
    FEISHU_BATCH_TABLE_ID = liveclip_setting("FEISHU_BATCH_TABLE_ID", project_values)
    CORRECTION_LEXICON_BASE_TOKEN = liveclip_setting(
        "CORRECTION_LEXICON_BASE_TOKEN", project_values)
    CORRECTION_LEXICON_TABLE_ID = liveclip_setting(
        "CORRECTION_LEXICON_TABLE_ID", project_values)
    CORRECTION_LEXICON_RECOGNIZED_FIELD = liveclip_setting(
        "CORRECTION_LEXICON_RECOGNIZED_FIELD", project_values, "识别词")
    CORRECTION_LEXICON_CORRECTED_FIELD = liveclip_setting(
        "CORRECTION_LEXICON_CORRECTED_FIELD", project_values, "纠正词")
    CORRECTION_LEXICON_CONTEXT_FIELD = liveclip_setting(
        "CORRECTION_LEXICON_CONTEXT_FIELD", project_values, "上下文")
    LARK_CLI = liveclip_setting("LARK_CLI", project_values, "lark-cli")
    FLUXPORT_API_KEY = os.environ.get("FLUXPORT_API_KEY", "")
    FLUXPORT_BASE_URL = os.environ.get("FLUXPORT_BASE_URL", "https://api.uselg.top/v1")
    FLUXPORT_MODEL = os.environ.get("FLUXPORT_MODEL", "gpt-image-2")
    COVER_IMAGE_BACKEND = liveclip_setting(
        "COVER_IMAGE_BACKEND", project_values, "fluxport").strip().lower()
    AUTO_COVER_PIPELINE_ENABLED = liveclip_setting(
        "AUTO_COVER_PIPELINE_ENABLED", project_values, "false").strip().lower() in {
            "1", "true", "yes", "on",
        }
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    skill_override = os.environ.get("XINGZUO_COVER_SKILL_DIR", "").strip()
    state_override = os.environ.get("XINGZUO_COVER_STATE_DIR", "").strip()
    XINGZUO_COVER_SKILL_DIR = (
        Path(skill_override).expanduser().resolve()
        if skill_override else
        (Path(hermes_home).expanduser().resolve()
         / "skills" / "creative" / "xingzuo-cover")
        if hermes_home else None
    )
    XINGZUO_COVER_STATE_DIR = (
        Path(state_override).expanduser().resolve()
        if state_override else
        (Path(hermes_home).expanduser().resolve()
         / "state" / "xingzuo-cover")
        if hermes_home else None
    )


def feishu_configured() -> bool:
    return bool(
        FEISHU_APP_ID and FEISHU_APP_SECRET and FEISHU_BASE_TOKEN
        and (FEISHU_CHEN_ANYI_TABLE_ID or FEISHU_TABLE_ID
             or FEISHU_HONGLIAN_TABLE_ID or FEISHU_FEIYI_TABLE_ID)
    )


def ensure_utf8_stdout() -> None:
    """Windows 控制台默认 GBK，统一重配为 UTF-8，避免日志乱码。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


load_dotenv()

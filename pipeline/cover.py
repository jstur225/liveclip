# -*- coding: utf-8 -*-
"""遗留封面帧提取、模板校准与旧版 API 兼容代码。

本模块不属于当前正式状态机；新批次唯一入口是
``pipeline.xingzuo_cover`` contract v1。本模块与 ``pipeline.cover_agent``、
``pipeline.cover_selector``、``pipeline.cover_compositor`` 只用于历史模板研究和校准。

用法：
  python -m pipeline.cover --job <batch-id>
  python -m pipeline.cover --job <batch-id> --only 1,3,5
  python -m pipeline.cover --job <batch-id> --test-api  # 测试 API 连通性
"""
import argparse
import base64
from contextlib import ExitStack
import json
import os
import sys
import time
from pathlib import Path

import requests

from .config import (
    COVER_TEMPLATES, DEFAULT_COVER_TEMPLATE,
    FFMPEG_BIN, FLUXPORT_API_KEY, FLUXPORT_BASE_URL, FLUXPORT_MODEL,
    ROOT, ensure_utf8_stdout,
)
from .core.job import job_dir, require_stage, advance_stage, read_manifest
from .core.utils import read_json, write_json, run_cmd


# ─── 帧提取 ───────────────────────────────────────────────────────────────────

def extract_candidate_frames(video_path: str, output_dir: str,
                             timestamps: list[float]) -> list[Path]:
    """从视频中提取候选帧。

    Args:
        video_path: 视频文件路径
        output_dir: 输出目录
        timestamps: 时间戳列表（秒）

    Returns:
        提取的帧文件路径列表
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    frames = []
    for i, ts in enumerate(timestamps, 1):
        safe_time = f"{ts:.1f}s".replace(".", "_")
        target = output_dir / f"source_{i:02d}_{safe_time}.jpg"

        cmd = [
            str(FFMPEG_BIN), "-hide_banner", "-loglevel", "error",
            "-ss", str(ts),
            "-i", video_path,
            "-map", "0:v:0",
            "-frames:v", "1",
            "-vf", "scale='min(1080,iw)':-2:flags=lanczos",
            "-q:v", "2",
            str(target),
        ]
        run_cmd(cmd, cwd=str(ROOT))
        frames.append(target)
        print(f"  提取帧 {i}: {ts:.1f}s → {target.name}")

    # 生成联系表
    if frames:
        _create_contact_sheet(frames, output_dir / "source_contact_sheet.jpg")

    return frames


def _create_contact_sheet(frames: list[Path], output_path: Path) -> None:
    """生成帧联系表。"""
    count = len(frames)
    if count <= 4:
        columns = 2
    else:
        columns = 3
    rows = (count + columns - 1) // columns

    # 用 ffmpeg concat 生成联系表
    inputs = []
    for f in frames:
        inputs.extend(["-i", str(f)])

    cmd = [
        str(FFMPEG_BIN), "-hide_banner", "-loglevel", "error",
        *inputs,
        "-filter_complex",
        f"[0:v][1:v]hstack=inputs=2[top];[top][2:v]hstack=inputs=2[bottom]"
        if count >= 3 else
        f"[0:v][1:v]hstack=inputs=2[out]",
        "-frames:v", "1",
        "-q:v", "2",
        str(output_path),
    ]

    # 简化：用 tile 方式
    cmd_simple = [
        str(FFMPEG_BIN), "-hide_banner", "-loglevel", "error",
        "-framerate", "1",
        "-pattern_type", "glob",
        "-i", str(frames[0].parent / "source_*.jpg"),
        "-vf", f"scale=360:-2:flags=lanczos,tile={columns}x{rows}:padding=12:margin=12:color=black",
        "-frames:v", "1",
        "-q:v", "2",
        str(output_path),
    ]

    try:
        run_cmd(cmd_simple, cwd=str(ROOT))
    except RuntimeError:
        # fallback：不用 glob，逐个拼
        print("  ⚠️ 联系表生成失败，跳过")


def select_timestamps_from_utterances(utterances: list[dict],
                                       start_idx: int,
                                       end_idx: int,
                                       count: int = 5) -> list[float]:
    """从 utterance 区间中均匀选择时间戳。

    Args:
        utterances: 转录数据
        start_idx: 起始 utterance 索引
        end_idx: 结束 utterance 索引
        count: 选择的帧数

    Returns:
        时间戳列表（秒）
    """
    segment = utterances[start_idx:end_idx + 1]
    if not segment:
        return []

    # 获取时间范围
    start_ms = segment[0].get("start", 0)
    end_ms = segment[-1].get("end", 0)

    if isinstance(start_ms, str):
        start_ms = _parse_time_to_ms(start_ms)
    if isinstance(end_ms, str):
        end_ms = _parse_time_to_ms(end_ms)

    duration_ms = end_ms - start_ms
    if duration_ms <= 0:
        return []

    # 均匀分布时间戳
    timestamps = []
    for i in range(count):
        ts_ms = start_ms + (duration_ms * i / (count - 1)) if count > 1 else start_ms + duration_ms / 2
        timestamps.append(ts_ms / 1000.0)

    return timestamps


def _parse_time_to_ms(time_str: str) -> float:
    """解析 HH:MM:SS.mmm 格式时间到毫秒。"""
    parts = time_str.replace(",", ".").split(":")
    if len(parts) == 3:
        h, m, s = parts
        return (int(h) * 3600 + int(m) * 60 + float(s)) * 1000
    elif len(parts) == 2:
        m, s = parts
        return (int(m) * 60 + float(s)) * 1000
    else:
        return float(parts[0]) * 1000


# ─── 封面简报生成 ─────────────────────────────────────────────────────────────

def generate_cover_brief(item: dict, source_frame: Path) -> dict:
    """为单个选题生成封面简报。

    Args:
        item: selected-plan.json 中的选题项
        source_frame: 源帧路径

    Returns:
        封面简报字典
    """
    title = item.get("title", "")
    title_lines = item.get("titleLines", [])
    core_viewpoint = item.get("coreViewpoint", "")
    keywords = item.get("keywords", [])

    # 提取主标题（去掉 D{N}｜ 前缀）
    if "｜" in title:
        main_title = title.split("｜", 1)[1]
    else:
        main_title = title

    # 构建 hook（主标题）和 supporting line（副标题/核心观点）
    hook = main_title
    supporting = title_lines[1] if len(title_lines) > 1 else core_viewpoint

    # 选择 4 个关键词作为 topic label
    topic_label = "".join(keywords[:4]) if len(keywords) >= 4 else "".join(keywords)

    return {
        "index": item.get("index"),
        "title": title,
        "topic_label": topic_label,
        "main_hook": hook,
        "supporting_line": supporting,
        "keywords": keywords,
        "source_frame": str(source_frame),
        "status": "candidate",
    }


# ─── API 调用 ─────────────────────────────────────────────────────────────────

def generate_cover_candidates(brief: dict, output_dir: Path,
                             template: str = DEFAULT_COVER_TEMPLATE,
                             filename_prefix: str = None) -> list[Path]:
    """已停用的旧版三候选入口；保留签名仅用于兼容旧调用方。

    Args:
        brief: 封面简报
        output_dir: 输出目录
        template: 模板标识符（BG-01, SH-01, CP-01）
        filename_prefix: 文件名前缀（默认用 index）

    Returns:
        3 个候选封面路径列表
    """
    raise RuntimeError(
        "旧版三候选批量入口已停用。请先用 pipeline.cover_agent prepare，"
        "再使用 --integrated-redraw 从模板母版和原始身份帧生成唯一一代候选。"
    )

    if not FLUXPORT_API_KEY:
        raise SystemExit("缺少 FLUXPORT_API_KEY：请填进项目根 .env")

    if template not in COVER_TEMPLATES:
        raise ValueError(f"未知模板 '{template}'，可选: {', '.join(COVER_TEMPLATES.keys())}")

    output_dir.mkdir(parents=True, exist_ok=True)
    source_frame = brief.get("source_frame")

    # 从模板配置获取变体
    variants = COVER_TEMPLATES[template]["variants"]

    # 文件名前缀
    prefix = filename_prefix or f"{brief['index']:02d}"

    results = []
    for version, variant_instruction in variants:
        print(f"  生成 {version}...")

        prompt = _build_prompt(brief, variant_instruction, template)

        try:
            # 传递源帧路径用于图片编辑
            image_url = _call_image_api(prompt, source_frame)
            # 下载图片：用标题命名
            output_path = output_dir / f"{prefix}_{version}.png"
            _download_image(image_url, output_path)
            results.append(output_path)
            print(f"    [OK] {version} -> {output_path.name}")
        except Exception as e:
            print(f"    [FAIL] {version}: {e}")
            results.append(None)

    return results


def _build_prompt(brief: dict, variant_instruction: str,
                  template: str = DEFAULT_COVER_TEMPLATE) -> str:
    """构建图片生成 prompt。"""
    # 根据模板选择设计系统描述
    layout_descriptions = {
        "BG-01": "Apply BG-01 black-gold four-quadrant design system with metallic gold type on near-black background, four large topic glyphs behind the subject, and dimensional hook at bottom.",
        "SH-01": "Apply SH-01 social knowledge blogger design system with cold gray-blue #CBD4DB background, purple #7B52C4 main title with white stroke, black+purple dual-color subtitles, hand-drawn sticker decorations, and purple #A27BE3 silhouette behind the subject.",
        "CP-01": "Apply CP-01 distressed pink large-text design system with warm-toned real photo background, dual-layer text (140px back layer + 160px front layer) wrapping around the subject, distressed texture on all Chinese titles, English header at top with wide letter spacing, and pink #E61B61 identity tag.",
    }

    layout = layout_descriptions.get(template, layout_descriptions["BG-01"])

    return f"""Edit the supplied authorized source frame into a 1080x1440 3:4 vertical cover.

IDENTITY LOCK
Preserve the subject's exact face, age, hairstyle, clothing, jewelry, body proportions,
skin texture, and the real gesture visible in the source. Do not replace the person,
beautify them into a different identity, or invent missing hands.

CONTENT
Topic label: {brief['topic_label']}
Main hook: {brief['main_hook']}
Supporting line: {brief['supporting_line']}

Render only these approved Chinese strings, character for character. Add no logo,
watermark, English filler, random glyph, or reference-image wording.

LAYOUT
{layout} Keep the eyes and mouth unobstructed, preserve mobile safe areas,
and make the main hook readable when the image is shown at 25 percent size.

VARIANT
{variant_instruction}"""


def _poll_task(task_id: str, max_wait: int = 600) -> dict:
    """轮询异步任务状态。

    Args:
        task_id: 任务 ID
        max_wait: 最大等待时间（秒）

    Returns:
        任务结果
    """
    url = f"{FLUXPORT_BASE_URL}/images/tasks/{task_id}"
    headers = {"Authorization": f"Bearer {FLUXPORT_API_KEY}"}

    import time
    start = time.time()
    last_status = None
    while time.time() - start < max_wait:
        try:
            response = requests.get(url, headers=headers, timeout=30)
            response.raise_for_status()
            data = response.json()

            # Some OpenAI-compatible gateways return the completed image in
            # ``data`` without a top-level status field.
            completed = data.get("data")
            if isinstance(completed, list) and completed:
                first = completed[0]
                if isinstance(first, dict) and (first.get("url") or first.get("b64_json")):
                    asset = {}
                    if first.get("url"):
                        asset["signed_url"] = first["url"]
                    if first.get("b64_json"):
                        asset["b64_json"] = first["b64_json"]
                    return {"status": "success", "assets": [asset]}

            status = data.get("status")

            # 状态变化时打印
            if status != last_status:
                print(f"      状态: {status or 'processing'}")
                last_status = status

            # FluxPort 使用 "success" 而不是 "succeeded"
            if status in ("success", "succeeded"):
                return data
            elif status in ("failed", "error"):
                error_msg = data.get("error", "未知错误")
                raise RuntimeError(f"任务失败: {error_msg}")

            # uncertain 状态：继续等待
            if status == "uncertain":
                print(f"      等待中 (uncertain)...")
                time.sleep(10)
                continue

            # status 为 None 或 running，继续等待
            poll_ms = data.get("poll_after_ms", 3000)
            time.sleep(poll_ms / 1000)

        except requests.exceptions.RequestException as e:
            print(f"      请求错误: {e}，重试中...")
            time.sleep(5)

    raise RuntimeError(f"任务超时 ({max_wait}s)")


def _call_image_api(prompt: str, image_path: str = None) -> str:
    """调用 FluxPort 图片生成 API。

    Args:
        prompt: 生成提示词
        image_path: 可选的源帧文件路径（用于图片编辑）

    Returns:
        生成图片的 URL
    """
    if image_path:
        raise RuntimeError(
            "旧版 _call_image_api 不接受人物源帧；身份锁定编辑只能走"
            " generate_integrated_redraw，且必须同时使用模板母版和原始身份帧。"
        )

    headers = {
        "Authorization": f"Bearer {FLUXPORT_API_KEY}",
    }

    if image_path and Path(image_path).exists():
        # 图片编辑模式：multipart/form-data
        url = f"{FLUXPORT_BASE_URL}/images/edits"
        files = {
            "image": ("frame.jpg", open(image_path, "rb"), "image/jpeg"),
        }
        data = {
            "model": FLUXPORT_MODEL,
            "prompt": prompt,
            "n": "1",
            "size": "1024x1365",
        }
        response = requests.post(url, headers=headers, files=files, data=data, timeout=120)
    else:
        # 文生图模式：JSON
        url = f"{FLUXPORT_BASE_URL}/images/generations"
        headers["Content-Type"] = "application/json"
        payload = {
            "model": FLUXPORT_MODEL,
            "prompt": prompt,
            "n": 1,
            "size": "1024x1365",
            "quality": "high",
        }
        response = requests.post(url, headers=headers, json=payload, timeout=120)

    response.raise_for_status()
    data = response.json()

    # 同步响应 (200)
    if response.status_code == 200 and "data" in data:
        if data["data"] and len(data["data"]) > 0:
            return data["data"][0].get("url", "")

    # 异步响应 (202)
    task_id = data.get("task_id") or data.get("id")
    if task_id:
        print(f"    异步任务: {task_id}")
        result = _poll_task(task_id)

        # 从结果中提取图片 URL
        assets = result.get("assets", [])
        if assets and len(assets) > 0:
            asset = assets[0]
            # 优先使用 signed_url（完整URL）
            if "signed_url" in asset and asset["signed_url"]:
                return asset["signed_url"]
            # 否则拼接 base_url
            img_url = asset.get("url", "")
            if img_url and not img_url.startswith("http"):
                return f"{FLUXPORT_BASE_URL}{img_url}"
            return img_url
        raise RuntimeError(f"任务完成但无图片: {result}")

    raise RuntimeError(f"API 返回异常: {data}")


def _download_image(url: str, output_path: Path) -> None:
    """下载图片到本地。"""
    if url.startswith("http"):
        response = requests.get(url, timeout=60)
        response.raise_for_status()
        output_path.write_bytes(response.content)
    else:
        # base64 编码
        import base64
        output_path.write_bytes(base64.b64decode(url))


def generate_integrated_redraw(
    visual_master: Path,
    identity_source: Path,
    output_path: Path,
    prompt: str,
    size: str = "2160x2880",
) -> Path:
    """Generate exactly one unified cover from the master and raw identity frame.

    This is deliberately separate from the retired iterative candidate path.
    A generated result must never be passed back as ``identity_source``.
    """
    if not FLUXPORT_API_KEY:
        raise RuntimeError("缺少图片 API 配置")
    for label, path in (("视觉母版", visual_master), ("原始人物帧", identity_source)):
        if not path.is_file():
            raise FileNotFoundError(f"{label}不存在：{path}")
    if size != "2160x2880":
        raise ValueError("当前三模板整体重绘只允许原生 3:4 尺寸 2160x2880")

    url = f"{FLUXPORT_BASE_URL}/images/edits"
    headers = {"Authorization": f"Bearer {FLUXPORT_API_KEY}"}
    data = {
        "model": FLUXPORT_MODEL,
        "prompt": prompt,
        "n": "1",
        "size": size,
        "quality": "high",
    }
    with ExitStack() as stack:
        files = [
            (
                "image",
                ("visual-master.png", stack.enter_context(visual_master.open("rb")), "image/png"),
            ),
            (
                "image",
                ("identity-source.jpg", stack.enter_context(identity_source.open("rb")), "image/jpeg"),
            ),
        ]
        response = requests.post(url, headers=headers, files=files, data=data, timeout=600)
    response.raise_for_status()
    payload = response.json()

    image_url = ""
    if response.status_code == 200 and payload.get("data"):
        image_url = payload["data"][0].get("url") or payload["data"][0].get("b64_json", "")
    else:
        task_id = payload.get("task_id") or payload.get("id")
        if not task_id:
            raise RuntimeError(f"图片 API 返回异常：{payload}")
        print(f"      异步任务: {task_id}")
        result = _poll_task(task_id)
        assets = result.get("assets", [])
        if not assets:
            raise RuntimeError(f"任务完成但没有图片：{result}")
        image_url = _asset_download_value(assets[0])
    if not image_url:
        raise RuntimeError("图片 API 未返回可下载结果")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    _download_image(image_url, output_path)
    return output_path


def generate_background_plate(
    visual_master: Path,
    output_path: Path,
    prompt: str,
    size: str = "2160x2880",
) -> Path:
    """Generate one style plate without sending any real identity image."""
    if not FLUXPORT_API_KEY:
        raise RuntimeError("缺少图片 API 配置")
    if not visual_master.is_file():
        raise FileNotFoundError(f"视觉参考不存在：{visual_master}")
    if size != "2160x2880":
        raise ValueError("当前背景板只允许原生 3:4 尺寸 2160x2880")

    url = f"{FLUXPORT_BASE_URL}/images/edits"
    headers = {"Authorization": f"Bearer {FLUXPORT_API_KEY}"}
    data = {
        "model": FLUXPORT_MODEL,
        "prompt": prompt,
        "n": "1",
        "size": size,
        "quality": "high",
    }
    with visual_master.open("rb") as handle:
        files = {
            "image": ("visual-reference.png", handle, "image/png"),
        }
        response = requests.post(
            url, headers=headers, files=files, data=data, timeout=600
        )
    response.raise_for_status()
    payload = response.json()

    image_url = ""
    if response.status_code == 200 and payload.get("data"):
        image_url = payload["data"][0].get("url") or payload["data"][0].get(
            "b64_json", ""
        )
    else:
        task_id = payload.get("task_id") or payload.get("id")
        if not task_id:
            raise RuntimeError(f"背景板 API 返回异常：{payload}")
        print(f"      异步任务: {task_id}")
        result = _poll_task(task_id)
        assets = result.get("assets", [])
        if not assets:
            raise RuntimeError(f"背景板任务完成但没有图片：{result}")
        image_url = _asset_download_value(assets[0])
    if not image_url:
        raise RuntimeError("背景板 API 未返回可下载结果")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    _download_image(image_url, output_path)
    return output_path


def _asset_download_value(asset: dict) -> str:
    """Return a downloadable URL or raw base64 without confusing the two."""
    url = asset.get("signed_url") or asset.get("url", "")
    if url:
        return url if url.startswith("http") else f"{FLUXPORT_BASE_URL}{url}"
    return asset.get("b64_json", "")


def recover_integrated_redraw(
    task_id: str,
    output_path: Path,
    max_wait: int = 600,
) -> Path:
    """Recover an already submitted image task without creating another charge."""
    if not task_id.startswith("imgtask_"):
        raise ValueError("图片任务 ID 格式异常")
    result = _poll_task(task_id, max_wait=max_wait)
    assets = result.get("assets", [])
    if not assets:
        raise RuntimeError(f"任务完成但没有图片：{result}")
    image_url = _asset_download_value(assets[0])
    if not image_url:
        raise RuntimeError("图片任务没有返回可下载结果")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _download_image(image_url, output_path)
    return output_path


# ─── 封面规范化 ─────────────────────────────────────────────────────────────

def normalize_cover(input_path: Path, output_path: Path) -> Path:
    """规范化封面为 1080×1440 PNG（3:4 竖版）。

    Args:
        input_path: 输入图片路径
        output_path: 输出图片路径

    Returns:
        输出路径
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(FFMPEG_BIN), "-hide_banner", "-loglevel", "error",
        "-i", str(input_path),
        "-vf", "scale=1080:1440:flags=lanczos",
        "-frames:v", "1",
        "-q:v", "2",
        str(output_path),
    ]

    run_cmd(cmd, cwd=str(ROOT))
    return output_path


# ─── 主流程 ─────────────────────────────────────────────────────────────────

def test_api() -> bool:
    """测试 API 连通性。"""
    if not FLUXPORT_API_KEY:
        print("❌ 缺少 FLUXPORT_API_KEY")
        return False

    url = f"{FLUXPORT_BASE_URL}/models"
    headers = {"Authorization": f"Bearer {FLUXPORT_API_KEY}"}

    try:
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()
        data = response.json()
        models = [m["id"] for m in data.get("data", [])]
        print(f"✅ API 连通成功，可用模型: {', '.join(models)}")
        return True
    except Exception as e:
        print(f"❌ API 连通失败: {e}")
        return False


def list_templates() -> None:
    """打印所有可用模板。"""
    print("可用封面模板：")
    for tid, t in COVER_TEMPLATES.items():
        variants = ", ".join(v[0] for v in t["variants"])
        print(f"  {tid} ({t['name_cn']}，{t.get('approval_status', 'unknown')}): {t['description']}")
        print(f"    旧参考方向（不自动请求）: {variants}")


def main() -> int:
    ensure_utf8_stdout()
    print("[legacy-cover] 警告：此 CLI 不属于正式状态机；新批次请使用 pipeline.xingzuo_cover。",
          file=sys.stderr)
    ap = argparse.ArgumentParser(description="遗留封面研究与校准工具")
    ap.add_argument("--job", help="batch-id")
    ap.add_argument("--only", default=None, help='只处理指定序号："1,3,5"')
    ap.add_argument("--template", default=DEFAULT_COVER_TEMPLATE,
                    help=f"封面模板标识符（默认 {DEFAULT_COVER_TEMPLATE}）")
    ap.add_argument("--list-templates", action="store_true", help="列出所有可用模板")
    ap.add_argument("--test-api", action="store_true", help="测试 API 连通性")
    ap.add_argument("--integrated-redraw", action="store_true",
                    help="从视觉母版+原始人物帧生成一代原生3:4融合封面")
    ap.add_argument("--background-plate", action="store_true",
                    help="只从视觉参考生成无人背景板，不上传人物真源")
    ap.add_argument("--recover-task-id", help="按已有 imgtask ID 恢复结果，不重新提交")
    ap.add_argument("--recover-max-wait", type=int, default=600,
                    help="恢复已有任务时最多等待秒数（默认600）")
    ap.add_argument("--visual-master", type=Path, help="首轮认可视觉母版")
    ap.add_argument("--identity-source", type=Path, help="授权原始视频人物帧")
    ap.add_argument("--prompt-file", type=Path, help="UTF-8 整体重绘提示词")
    ap.add_argument("--output", type=Path, help="整体重绘输出 PNG")
    args = ap.parse_args()

    if args.list_templates:
        list_templates()
        return 0

    if args.test_api:
        return 0 if test_api() else 1

    if args.recover_task_id:
        if args.output is None:
            ap.error("--recover-task-id 必须同时提供 --output")
        result = recover_integrated_redraw(
            args.recover_task_id, args.output, max_wait=args.recover_max_wait
        )
        print(f"[完成] 已按任务 ID 恢复结果：{result}")
        return 0

    if args.integrated_redraw:
        required = {
            "--visual-master": args.visual_master,
            "--identity-source": args.identity_source,
            "--prompt-file": args.prompt_file,
            "--output": args.output,
        }
        missing = [name for name, value in required.items() if value is None]
        if missing:
            ap.error(f"--integrated-redraw 缺少参数：{', '.join(missing)}")
        prompt = args.prompt_file.read_text(encoding="utf-8")
        result = generate_integrated_redraw(
            args.visual_master, args.identity_source, args.output, prompt
        )
        print(f"[完成] 原生3:4整体重绘：{result}")
        return 0

    if args.background_plate:
        required = {
            "--visual-master": args.visual_master,
            "--prompt-file": args.prompt_file,
            "--output": args.output,
        }
        missing = [name for name, value in required.items() if value is None]
        if missing:
            ap.error(f"--background-plate 缺少参数：{', '.join(missing)}")
        prompt = args.prompt_file.read_text(encoding="utf-8")
        result = generate_background_plate(
            args.visual_master, args.output, prompt
        )
        print(f"[完成] 原生3:4无人背景板：{result}")
        return 0

    if not args.job:
        ap.error("--job is required (or use --test-api)")

    # 验证模板
    if args.template not in COVER_TEMPLATES:
        print(f"❌ 未知模板 '{args.template}'")
        list_templates()
        return 1

    # 检查阶段
    require_stage(args.job, "rendered")
    manifest = read_manifest(args.job)
    d = job_dir(args.job)

    # 读取选题计划
    plan_path = d / "selected-plan.json"
    if not plan_path.exists():
        print(f"❌ 找不到 {plan_path}，请先完成选题")
        return 1

    plan = read_json(plan_path)
    if args.only:
        only = [int(x) for x in args.only.split(",")]
        plan = [item for item in plan if item["index"] in only]
        if not plan:
            print("--only 过滤后为空，请检查序号。")
            return 1

    # 读取转录数据（用于提取时间戳）
    source_path = d / "semantic-source.json"
    if source_path.exists():
        source_data = read_json(source_path)
        utterances = source_data.get("utterances", [])
    else:
        utterances = []

    # 输出目录：使用 publishOut（视频同目录）
    artifacts = manifest.get("artifacts", {})
    publish_out = artifacts.get("publishOut")
    if publish_out:
        covers_dir = Path(publish_out)
    else:
        covers_dir = d / "covers"
    covers_dir.mkdir(parents=True, exist_ok=True)

    template_name = COVER_TEMPLATES[args.template]["name_cn"]
    print(f"[封面] {args.job}：{len(plan)} 个选题 → {covers_dir}")
    print(f"       模板: {args.template} ({template_name})")

    def sanitize_filename(title: str) -> str:
        """清理标题作为文件名，保留中文和核心内容。"""
        # 去掉 D{N}｜ 前缀
        if "｜" in title:
            title = title.split("｜", 1)[1]
        # 去掉或替换非法字符
        import re
        title = re.sub(r'[<>:"/\\|?*]', '', title)
        # 限制长度
        if len(title) > 50:
            title = title[:50]
        return title.strip()

    # 处理每个选题
    briefs = []
    for item in plan:
        index = item["index"]
        title = item.get("title", f"选题{index}")
        safe_title = sanitize_filename(title)
        print(f"\n--- 选题 {index}: {title} ---")

        # 提取候选帧
        start_idx = item.get("startUtteranceIndex", 0)
        end_idx = item.get("endUtteranceIndex", 0)

        if utterances:
            timestamps = select_timestamps_from_utterances(
                utterances, start_idx, end_idx, count=5
            )
            # 源帧目录：covers/sources/
            sources_dir = covers_dir / "sources"
            sources_dir.mkdir(parents=True, exist_ok=True)
            frames = extract_candidate_frames(
                manifest["sourcePath"], str(sources_dir), timestamps
            )
            source_frame = frames[len(frames) // 2]  # 选择中间帧
        else:
            print("  ⚠️ 无转录数据，跳过帧提取")
            source_frame = None

        # 生成封面简报
        brief = generate_cover_brief(item, source_frame)
        briefs.append(brief)

        # 生成候选封面（用标题命名）
        if source_frame and FLUXPORT_API_KEY:
            candidates = generate_cover_candidates(brief, covers_dir, args.template,
                                                   filename_prefix=safe_title)

            # 生成联系表
            valid_candidates = [c for c in candidates if c]
            if valid_candidates:
                _create_contact_sheet(
                    valid_candidates,
                    covers_dir / f"{safe_title}_candidates.jpg"
                )

    # 保存封面简报
    write_json(covers_dir / "cover-briefs.json", briefs)

    print(f"\n[完成] {len(briefs)} 个选题的封面候选已生成")
    print(f"       候选目录: {covers_dir}")
    print(f"       请查看候选并选择版本")

    # 注意：不自动推进到 cover_generated，需要人工选择后手动推进
    # advance_stage(args.job, "cover_generated", artifacts={...})

    return 0


if __name__ == "__main__":
    sys.exit(main())

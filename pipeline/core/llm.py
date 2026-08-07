# -*- coding: utf-8 -*-
"""DeepSeek（OpenAI 兼容接口）聊天封装：围栏剥离 + JSON 兜底提取。"""
import json
import re

from ..config import require_deepseek


class LLMError(RuntimeError):
    pass


def chat_json(system: str, user: str, temperature: float = 0.3,
              model: str | None = None):
    """调 DeepSeek 并解析 JSON 返回 dict 或 list；解析失败抛 LLMError。"""
    require_deepseek()
    from ..config import DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEEPSEEK_MODEL
    from openai import OpenAI

    client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_BASE_URL)
    try:
        resp = client.chat.completions.create(
            model=model or DEEPSEEK_MODEL,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=temperature,
            response_format={"type": "json_object"},
        )
    except Exception as ex:
        raise LLMError(f"DeepSeek 调用失败：{ex}") from None

    content = resp.choices[0].message.content or "{}"
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.S)
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", content, flags=re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
        raise LLMError("DeepSeek 返回的不是合法 JSON，请重试。")

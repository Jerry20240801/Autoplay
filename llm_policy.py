"""llm_policy.py — 可选 LLM 规划器（OpenAI 兼容 Chat Completions）。

职责（只做四件事）
------------------
1. state 转文本：使用构造时注入的 renderer，不 import game/；
2. 调 OpenAI 兼容接口：base_url + api_key + model，标准库 urllib，零新依赖；
3. 解析返回的动作；
4. 校验动作必须在 legal_actions 里；超时/异常/非法/垃圾返回 -> 立即回退
   SeededRandomPolicy，并 fallback_count += 1。

安全边界
--------
- api_key 只存在内存里的 self._api_key，只用于 Authorization header；
- 不进 prompt/messages、不 print、不写日志、不落盘；
- __repr__ 不输出 key，也不输出 base_url。

架构边界
--------
- 本文件在项目顶层，不 import hosts.py / streamlit / game/；
- 只 import agent.core.SeededRandomPolicy 作为确定性回退；
- ActionPolicy 是结构化协议，本类实现 choose(state, legal) 即可，不强制继承。
"""

from __future__ import annotations

import json
import re
import socket
import urllib.error
import urllib.request
from typing import Callable
from urllib.parse import urlsplit

from agent.core import SeededRandomPolicy

__all__ = ["LLMPlanner"]

_MAX_STATE_CHARS = 6000
_MAX_RESPONSE_BYTES = 1_000_000

_SYSTEM_PROMPT = (
    "You are controlling a game through a strict action API. "
    "Choose exactly one action from the allowed actions. "
    "Reply with the action only: no explanation, no punctuation, no quotes."
)

_USER_TEMPLATE = """Current state:
{state_text}

Allowed actions (JSON array):
{legal_json}

Reply with exactly one allowed action."""


class _InvalidAction(RuntimeError):
    """模型返回的动作不在 legal_actions 里。"""


class _RenderError(RuntimeError):
    """注入的 renderer 失败。"""


def _require_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串")
    return value.strip()


def _normalize_base_url(base_url: object) -> str:
    """校验并规范化 API 根地址；不在这里拼 /chat/completions。"""
    text = _require_text(base_url, "base_url").rstrip("/")
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base_url 必须以 http:// 或 https:// 开头且包含主机名")
    if parsed.query or parsed.fragment:
        raise ValueError("base_url 不能包含 query 或 fragment")
    return text


def _chat_endpoint(base_url: str) -> str:
    """API 根地址 -> /chat/completions；已填完整 endpoint 则原样使用。"""
    if base_url.endswith("/chat/completions"):
        return base_url
    return base_url + "/chat/completions"


class LLMPlanner:
    """OpenAI 兼容的 LLM 动作策略；失败时按步回退到确定性随机。"""

    name = "llm_api"
    planner_name = "llm_api"

    def __init__(
        self,
        seed: int,
        *,
        base_url: str,
        model: str,
        api_key: str,
        render_state: Callable[[dict], str],
        timeout: float = 20.0,
    ) -> None:
        base = _normalize_base_url(base_url)
        self._base_url = base
        self._endpoint = _chat_endpoint(base)
        self._model = _require_text(model, "model")
        self._api_key = _require_text(api_key, "api_key")
        if not callable(render_state):
            raise TypeError("render_state 必须是 callable")
        try:
            timeout_value = float(timeout)
        except (TypeError, ValueError):
            raise ValueError(f"timeout 必须是正数，收到 {timeout!r}") from None
        if timeout_value <= 0:
            raise ValueError(f"timeout 必须是正数，收到 {timeout!r}")

        self._render_state = render_state
        self._timeout = timeout_value
        self._fallback = SeededRandomPolicy(seed)

        self.fallback_count = 0
        self.last_error_kind: str | None = None

    # ------------------------------------------------------------------
    # 公开协议
    # ------------------------------------------------------------------
    def choose(self, state: dict, legal: list[str]) -> str:
        """选择动作；任何失败都当步回退，绝不把异常抛给 Agent。"""
        try:
            messages = self._build_messages(state, legal)
            content = self._complete(messages)
            action = self._parse_action(content, legal)
            if action is None or action not in legal:
                raise _InvalidAction(f"模型动作不在 legal 中：{content!r}")
            return action
        except Exception as exc:  # noqa: BLE001 - 失败必须回退，不能中断试玩
            self.fallback_count += 1
            self.last_error_kind = self._error_kind(exc)
            return self._fallback.choose(state, legal)

    # ------------------------------------------------------------------
    # 内部：prompt / 网络 / 解析
    # ------------------------------------------------------------------
    def _build_messages(self, state: dict, legal: list[str]) -> list[dict]:
        if not isinstance(legal, (list, tuple)):
            raise TypeError(f"legal 必须是动作序列，收到 {type(legal).__name__}")
        if not legal:
            raise ValueError("legal actions 不能为空")
        if not all(isinstance(action, str) for action in legal):
            raise TypeError("legal actions 必须都是 str")

        try:
            rendered = self._render_state(state)
        except Exception as exc:  # noqa: BLE001 - 渲染失败也走回退
            raise _RenderError(f"render_state 失败：{type(exc).__name__}") from exc
        if not isinstance(rendered, str):
            rendered = str(rendered)
        if len(rendered) > _MAX_STATE_CHARS:
            rendered = rendered[:_MAX_STATE_CHARS] + " ...[truncated]"

        user_content = _USER_TEMPLATE.format(
            state_text=rendered,
            legal_json=json.dumps(list(legal), ensure_ascii=False),
        )
        return [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]

    def _complete(self, messages: list[dict]) -> str:
        """唯一网络入口；测试可覆盖此方法，完全离线。"""
        payload = {
            "model": self._model,
            "messages": messages,
            "temperature": 0,
            "stream": False,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self._endpoint,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {self._api_key}",
            },
        )
        with urllib.request.urlopen(request, timeout=self._timeout) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ValueError("LLM 响应过大")
        parsed = json.loads(raw.decode("utf-8"))
        content = parsed["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("LLM 返回的 content 不是字符串")
        return content

    def _parse_action(self, content: object, legal: list[str]) -> str | None:
        """严格解析：精确 -> 去引号 -> JSON -> 唯一 token；歧义返回 None。"""
        if not isinstance(content, str):
            return None
        legal_actions = list(legal)
        legal_set = set(legal_actions)

        text = content.strip()
        if text in legal_set:
            return text

        text = self._strip_wrapping(text)
        if text in legal_set:
            return text

        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            action = parsed.get("action")
            if isinstance(action, str) and action in legal_set:
                return action

        tokens = re.findall(r"[A-Za-z0-9_+-]+", text)
        matched = {token for token in tokens if token in legal_set}
        if len(matched) == 1:
            return next(iter(matched))
        return None

    @staticmethod
    def _strip_wrapping(text: str) -> str:
        pairs = (
            ('"', '"'),
            ("'", "'"),
            ("`", "`"),
            ("“", "”"),
            ("‘", "’"),
        )
        changed = True
        while changed and len(text) >= 2:
            changed = False
            for left, right in pairs:
                if text.startswith(left) and text.endswith(right):
                    text = text[len(left):len(text) - len(right)].strip()
                    changed = True
                    break
        return text

    @staticmethod
    def _error_kind(exc: Exception) -> str:
        if isinstance(exc, _InvalidAction):
            return "invalid_action"
        if isinstance(exc, _RenderError):
            return "render"
        if isinstance(exc, urllib.error.HTTPError):
            return "http"
        if isinstance(exc, urllib.error.URLError):
            return "network"
        if isinstance(exc, (TimeoutError, socket.timeout)):
            return "timeout"
        if isinstance(exc, (ValueError, TypeError, KeyError, IndexError)):
            return "parse"
        return "error"

    def __repr__(self) -> str:
        # 刻意不输出 api_key / base_url。
        return f"LLMPlanner(model={self._model!r})"

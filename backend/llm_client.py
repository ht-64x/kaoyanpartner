from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path
from typing import Any, Callable, TypeVar

import httpx
from PIL import Image
from pydantic import BaseModel, ValidationError

from backend.config import SETTINGS
from backend.user_settings import get_runtime_settings

T = TypeVar("T", bound=BaseModel)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)

# JSON 字符串字面量（支持 \" 与 \\ 转义）
_JSON_STRING_LITERAL_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"', re.DOTALL)
# 字符串内部的一次性转义扫描：`\\.` 把已转义的 \\ 当作整体消费，绝不重复转义
_ESCAPE_TOKEN_RE = re.compile(r"\\.", re.DOTALL)
# 合法 JSON 转义（不含需要语义判断的 \f \t \r \b \n 以及需 4 位十六进制校验的 \u）
_LEGAL_SIMPLE_ESCAPES = frozenset('"\\/')
_HEX4_RE = re.compile(r"[0-9a-fA-F]{4}")
# 这些字母本身是合法 JSON 转义，但紧跟 LaTeX 命令名时几乎一定是被误解析的 LaTeX 命令
_LATEX_AMBIGUOUS_ESCAPES = frozenset("ftrbn")
_LATEX_COMMAND_STEMS: dict[str, tuple[str, ...]] = {
    "f": ("frac", "forall", "flat", "frown", "fbox"),
    "t": (
        "tan", "tanh", "tau", "text", "textbf", "textit", "textrm", "theta", "tilde",
        "times", "to", "top", "triangle", "tfrac", "tiny",
    ),
    "r": (
        "right", "rangle", "rceil", "rfloor", "rho", "rightarrow", "Rightarrow",
        "rm", "root", "ref",
    ),
    "b": (
        "beta", "bar", "begin", "big", "Big", "bigg", "Bigg", "binom", "bmod",
        "bot", "bullet", "bf", "boxed", "boldsymbol",
    ),
    "n": (
        "nabla", "natural", "ne", "neq", "neg", "ni", "not", "nu", "nless",
        "ngtr", "nmid", "newline",
    ),
}


def _looks_like_latex_command(text: str, pos: int, letter: str) -> bool:
    """判断 text[pos:] 处是否是以 letter 开头的合法 LaTeX 命令（以便把 \\X 救回 \\\\X）。"""
    stems = _LATEX_COMMAND_STEMS.get(letter)
    if not stems:
        return False
    rest = text[pos:]
    for stem in stems:
        if rest.startswith(stem):
            after = rest[len(stem):]
            # 命令名后必须是结束符（非字母），避免误伤 "Next line" 这类自然英文
            if not after or not after[0].isalpha():
                return True
    return False


def _repair_onepass(text: str) -> str:
    """一次性修复 JSON 字符串里未双转义的 LaTeX 反斜杠（绝不二次转义已正确的 \\\\）。"""
    out: list[str] = []
    pos = 0
    for m in _ESCAPE_TOKEN_RE.finditer(text):
        start = m.start()
        if start != pos:
            out.append(text[pos:start])
        token = m.group(0)
        nxt = token[1]
        if nxt in _LEGAL_SIMPLE_ESCAPES:
            out.append(token)
        elif nxt == "u":
            if _HEX4_RE.fullmatch(text[start + 2 : start + 6]):
                out.append(token)
            else:
                out.append("\\\\u")
        elif nxt in _LATEX_AMBIGUOUS_ESCAPES:
            if _looks_like_latex_command(text, start + 1, nxt):
                out.append("\\\\" + nxt)
            else:
                out.append(token)
        else:
            # 非法 JSON 转义（\lim \sin \left \alpha \cdot \, \{ \| 等）统一双写
            out.append("\\\\" + nxt)
        pos = m.end()
    if pos < len(text):
        out.append(text[pos:])
    return "".join(out)


def repair_latex_in_json_strings(text: str) -> str:
    """只修复 JSON 字符串字面量内部的 LaTeX 反斜杠，字符串外的结构不动。"""
    parts: list[str] = []
    last = 0
    for m in _JSON_STRING_LITERAL_RE.finditer(text):
        start, end = m.start(), m.end()
        parts.append(text[last:start])
        parts.append('"' + _repair_onepass(text[start + 1 : end - 1]) + '"')
        last = end
    parts.append(text[last:])
    return "".join(parts)


def strip_json_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = _CODE_FENCE_RE.sub("", text).strip()
    if not text.startswith("{"):
        m = _JSON_OBJ_RE.search(text)
        if m:
            text = m.group(0)
    return text


def parse_json_with_latex_repair(raw: str) -> dict[str, Any]:
    """
    解析模型返回 JSON，并自动容错未双转义的 LaTeX 反斜杠。

    修复要点（P0-4）：
    1. 不再无条件先 `json.loads(cleaned)`，否则 "\frac{1}{2}" 会被静默解成 "\x0crac{1}{2}"、
       "\beta" -> "\x08eta"、"\right)" -> "\right)"、"\tan" -> "\tan"、"\neq" -> "\neq"。
    2. 先对 JSON 字符串字面量做一次性（one-pass）反斜杠修复：`\\.` 作为整体消费，
       已正确转义的 `\\`（如 aligned 换行、`\\frac`）绝不会被二次转义。
    3. 仍无法解析时，再逐级容错（修复后整体再试 / 按字符串字面量重写后再试）。
    """
    cleaned = strip_json_fences(raw)
    repaired = repair_latex_in_json_strings(cleaned)

    for candidate in (repaired, cleaned):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    # 兜底：逐字符再修一遍已修复结果的残缺转义（例如模型把 JSON 结构本身也写坏了）
    try:
        parsed = json.loads(repair_latex_in_json_strings(repaired))
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError as err:
        raise ValueError(f"模型返回的 JSON 无法解析: {err}") from err
    raise ValueError("模型返回的 JSON 顶层不是对象")


def encode_image_to_data_url(image_input: Path | str | bytes, max_side: int = 1600) -> str:
    """读取图片并用 Pillow 限制最长边 <= max_side，编码为 data URL。"""
    if isinstance(image_input, (bytes, bytearray)):
        img = Image.open(io.BytesIO(image_input))
    else:
        img = Image.open(Path(image_input))

    if img.mode not in ("RGB", "RGBA", "L"):
        img = img.convert("RGB")
    if img.mode == "RGBA":
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg

    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)

    buf = io.BytesIO()
    if img.mode == "RGB":
        img.save(buf, format="JPEG", quality=88)
        mime = "image/jpeg"
    else:
        img.save(buf, format="PNG")
        mime = "image/png"
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:{mime};base64,{b64}"


class LLMClient:
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self._override_base_url = base_url.rstrip("/") if base_url else None
        self._override_api_key = api_key
        self._override_model = model
        self.timeout = timeout if timeout is not None else SETTINGS.llm_timeout

    def _effective_config(self) -> tuple[str, str, str]:
        rt = get_runtime_settings()
        base_url = (self._override_base_url or rt.get("llm_base_url") or SETTINGS.llm_base_url).rstrip("/")
        api_key = self._override_api_key or rt.get("llm_api_key") or SETTINGS.llm_api_key
        model = self._override_model or rt.get("llm_model") or SETTINGS.llm_model
        return base_url, api_key, model

    @property
    def base_url(self) -> str:
        return self._effective_config()[0]

    @property
    def api_key(self) -> str:
        return self._effective_config()[1]

    @property
    def model(self) -> str:
        return self._effective_config()[2]

    def _effective_reasoning_effort(self) -> str:
        rt = get_runtime_settings()
        effort = str(rt.get("reasoning_effort") or "medium").strip().lower()
        return effort if effort in ("off", "low", "medium", "high", "xhigh") else "medium"

    @property
    def reasoning_effort(self) -> str:
        return self._effective_reasoning_effort()

    def _headers(self, api_key: str | None = None) -> dict[str, str]:
        key = api_key or self.api_key
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        }

    async def _post_completion(
        self,
        payload: dict[str, Any],
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float | None = None,
        apply_reasoning: bool = True,
        reasoning_effort_override: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        eff_base, eff_key, eff_model = self._effective_config()
        url = f"{(base_url or eff_base).rstrip('/')}/chat/completions"
        base_payload = dict(payload)
        if "model" not in base_payload or not base_payload["model"]:
            base_payload["model"] = eff_model

        candidates: list[dict[str, Any]] = []
        if reasoning_effort_override is not None:
            p_ovr = dict(base_payload)
            p_ovr["reasoning_effort"] = reasoning_effort_override
            candidates.append(p_ovr)
            effort = reasoning_effort_override
        else:
            effort = self._effective_reasoning_effort() if apply_reasoning else "off"
            if apply_reasoning and effort != "off" and "reasoning_effort" not in base_payload:
                p1 = dict(base_payload)
                p1["reasoning_effort"] = effort
                if "max_tokens" in p1 and isinstance(p1["max_tokens"], int):
                    if effort == "xhigh":
                        p1["max_tokens"] = max(p1["max_tokens"], 3600)
                    elif effort == "high":
                        p1["max_tokens"] = max(p1["max_tokens"], 2400)
                    elif effort == "medium":
                        # P1-2：medium 推理同样会吃掉大量输出 token，必须给足预算避免截断
                        p1["max_tokens"] = max(p1["max_tokens"], 1600)
                candidates.append(p1)
                if effort == "xhigh":
                    p_high = dict(base_payload)
                    p_high["reasoning_effort"] = "high"
                    if "max_tokens" in p_high and isinstance(p_high["max_tokens"], int):
                        p_high["max_tokens"] = max(p_high["max_tokens"], 2400)
                    candidates.append(p_high)
        candidates.append(base_payload)

        eff_timeout = timeout if timeout is not None else self.timeout
        if apply_reasoning and effort in ("high", "xhigh"):
            eff_timeout = max(eff_timeout, 150.0)

        headers = self._headers(api_key or eff_key)

        async def _send_with(active_client: httpx.AsyncClient) -> dict[str, Any]:
            import asyncio

            last_exc: Exception | None = None
            for idx, req_payload in enumerate(candidates):
                for net_try in range(2):
                    try:
                        resp = await active_client.post(
                            url, json=req_payload, headers=headers, timeout=eff_timeout
                        )
                    except (httpx.TimeoutException, httpx.TransportError) as exc:
                        last_exc = exc
                        if net_try < 1:
                            await asyncio.sleep(0.8)
                            continue
                        # P1-3：重试仍超时/网络错误时，若还有降级候选（如关闭 reasoning_effort）
                        # 必须 break 尝试下一个候选，而不是直接把异常抛给前端。
                        if idx < len(candidates) - 1:
                            break
                        raise
                    if resp.status_code in (429, 500, 502, 503, 504) and net_try < 1:
                        last_exc = httpx.HTTPStatusError(
                            f"HTTP {resp.status_code}", request=resp.request, response=resp
                        )
                        await asyncio.sleep(0.8)
                        continue
                    if resp.status_code in (400, 422) and idx < len(candidates) - 1:
                        break
                    try:
                        resp.raise_for_status()
                        return resp.json()
                    except Exception as exc:
                        last_exc = exc
                        raise
            assert last_exc is not None
            raise last_exc

        if client is not None:
            return await _send_with(client)
        async with httpx.AsyncClient(timeout=eff_timeout) as temp_client:
            return await _send_with(temp_client)

    async def test_connection(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        import time

        eff_base, eff_key, eff_model = self._effective_config()
        use_base = (base_url or eff_base).rstrip("/")
        use_key = api_key or eff_key
        use_model = model or eff_model
        t0 = time.perf_counter()
        data = await self._post_completion(
            {
                "model": use_model,
                "messages": [{"role": "user", "content": "请仅回复两个字：联通"}],
                "max_tokens": 24,
                "temperature": 0.0,
            },
            base_url=use_base,
            api_key=use_key,
            timeout=20.0,
            apply_reasoning=False,
        )
        latency_ms = round((time.perf_counter() - t0) * 1000)
        reply = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        return {
            "ok": True,
            "base_url": use_base,
            "model": use_model,
            "latency_ms": latency_ms,
            "reply": reply,
        }

    async def list_models(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> list[dict[str, str]]:
        """拉取当前 OpenAI 兼容网关可用的模型列表。"""
        eff_base, eff_key, _ = self._effective_config()
        use_base = (base_url or eff_base).rstrip("/")
        use_key = api_key or eff_key
        url = f"{use_base}/models"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers=self._headers(use_key))
            resp.raise_for_status()
            data = resp.json()

        raw_list = data.get("data") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        models: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw_list or []:
            if isinstance(item, str):
                mid = item.strip()
                label = mid
            elif isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or "").strip()
                label = str(item.get("display_name") or item.get("magpie_label") or mid).strip()
            else:
                continue
            if not mid or mid in seen:
                continue
            seen.add(mid)
            models.append({"id": mid, "label": label})
        models.sort(key=lambda m: m["id"].lower())
        return models

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.25,
        max_tokens: int = 1200,
    ) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        data = await self._post_completion(payload)
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"LLM 返回空 choices: {data}")
        msg = choices[0].get("message") or {}
        content = msg.get("content") or ""
        return str(content).strip()

    async def chat_json(
        self,
        messages: list[dict[str, Any]],
        validator: type[T] | Callable[[dict[str, Any]], T],
        *,
        retries: int = 2,
        temperature: float = 0.15,
        max_tokens: int = 1600,
        apply_reasoning: bool = True,
        reasoning_effort_override: str | None = None,
        timeout: float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> T:
        convo = list(messages)
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            payload = {
                "model": self.model,
                "messages": convo,
                "response_format": {"type": "json_object"},
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            data = await self._post_completion(
                payload,
                apply_reasoning=apply_reasoning,
                reasoning_effort_override=reasoning_effort_override,
                timeout=timeout,
                client=client,
            )
            raw = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            try:
                obj = parse_json_with_latex_repair(raw)
                if isinstance(validator, type) and issubclass(validator, BaseModel):
                    return validator.model_validate(obj)
                return validator(obj)
            except (json.JSONDecodeError, ValueError, ValidationError) as err:
                last_err = err
                if attempt >= retries:
                    break
                convo.append({"role": "assistant", "content": raw[:1500]})
                convo.append(
                    {
                        "role": "user",
                        "content": (
                            f"上一次输出未通过严格 JSON 校验，错误如下：{err}\n"
                            "请立即仅输出修复后的合法 JSON 对象，LaTeX 反斜杠请双写为 \\\\，不要加 markdown 代码块。"
                        ),
                    }
                )
        raise RuntimeError(f"JSON 校验连续失败: {last_err}")

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        tool_choice: str = "auto",
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> dict[str, Any]:
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        data = await self._post_completion(payload)
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"LLM 工具调用返回空 choices: {data}")
        return choices[0].get("message") or {}


llm_client = LLMClient()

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
# 修复 JSON 字符串里未双转义的 LaTeX 反斜杠（如 \frac, \sin, \tan, \to, \alpha, \ln, \right）
# 合法 JSON 转义只有 \" \\ \/ \b \f \n \r \t \uXXXX；
# 但 \frac, \tan, \theta, \times, \to, \right, \beta, \ne, \nabla 等极易被误判为 \f/\t/\r/\b/\n，
# 因此当 \ 后紧跟至少 2 个字母（如 \frac, \tan, \sin, \right, \neq, \beta）或非合法转义字符时进行双转义。
_BAD_LATEX_ESCAPE_RE = re.compile(
    r'\\(?!["\\/]|u[0-9a-fA-F]{4}|[bfnrt](?![a-zA-Z]))'
)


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
    """解析模型返回 JSON，并自动容错未双转义的 LaTeX 反斜杠。"""
    cleaned = strip_json_fences(raw)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    repaired = _BAD_LATEX_ESCAPE_RE.sub(r"\\\\", cleaned)
    try:
        parsed = json.loads(repaired)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 第二重容错：连 \f, \t, \r, \b, \n 后接字母的情况也全部按原字符双转义
    def _escape_string_literals(match: re.Match[str]) -> str:
        inner = match.group(1)
        # 仅将反斜杠后跟字母序列（LaTeX 命令）或非法转义字符双转义
        fixed = re.sub(r'\\(?=[a-zA-Z]{2,}|[^"\\/bfnrtu])', r"\\\\", inner)
        return f'"{fixed}"'

    repaired2 = re.sub(r'"((?:[^"\\]|\\.)*)"', _escape_string_literals, cleaned, flags=re.DOTALL)
    parsed = json.loads(repaired2)
    if not isinstance(parsed, dict):
        raise ValueError("模型返回的 JSON 顶层不是对象")
    return parsed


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

"""Unified zero-dependency multi-vendor LLM adapter (10+ global vendors on identical JSON protocol)."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class VendorSpec:
    vendor_id: str
    display_name: str
    protocol: str  # "openai_compat" | "gemini" | "anthropic"
    default_base_url: str
    default_model: str
    api_key_env: str
    base_url_env: str | None = None


# All 10+ registered competition vendors + local Ollama open-source models
VENDOR_PRESETS: dict[str, VendorSpec] = {
    "deepseek": VendorSpec("deepseek", "DeepSeek", "openai_compat", "https://api.deepseek.com", "deepseek-flash", "DEEPSEEK_API_KEY"),
    "qwen": VendorSpec("qwen", "通义千问 (Qwen)", "openai_compat", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus", "DASHSCOPE_API_KEY"),
    "glm": VendorSpec("glm", "智谱 (GLM)", "openai_compat", "https://open.bigmodel.cn/api/paas/v4", "glm-4-plus", "ZHIPU_API_KEY"),
    "kimi": VendorSpec("kimi", "月之暗面 (Kimi)", "openai_compat", "https://api.moonshot.cn/v1", "moonshot-v1-8k", "MOONSHOT_API_KEY"),
    "doubao": VendorSpec("doubao", "豆包 (Doubao)", "openai_compat", "https://ark.cn-beijing.volces.com/api/v3", "doubao-1-5-pro-32k-250115", "ARK_API_KEY"),
    "minimax": VendorSpec("minimax", "MiniMax", "openai_compat", "https://api.minimax.chat/v1", "MiniMax-Text-01", "MINIMAX_API_KEY"),
    "hunyuan": VendorSpec("hunyuan", "腾讯混元", "openai_compat", "https://api.hunyuan.cloud.tencent.com/v1", "hunyuan-turbo", "HUNYUAN_API_KEY"),
    "gemini": VendorSpec("gemini", "Google Gemini", "gemini", "https://generativelanguage.googleapis.com/v1beta", "gemini-2.5-flash", "GEMINI_API_KEY"),
    "claude": VendorSpec("claude", "Anthropic Claude", "anthropic", "https://api.anthropic.com/v1", "claude-3-5-sonnet-20241022", "ANTHROPIC_API_KEY"),
    "openai": VendorSpec("openai", "OpenAI", "openai_compat", "https://api.openai.com/v1", "gpt-4o-mini", "OPENAI_API_KEY"),
    "ollama": VendorSpec("ollama", "本地 Ollama (Llama/Mistral/Phi)", "openai_compat", "http://127.0.0.1:11434/v1", "llama3.1:8b", "OLLAMA_API_KEY", "OLLAMA_BASE_URL"),
}


def list_supported_vendors() -> list[dict[str, Any]]:
    """Return all configured vendor presets and whether their environment API key is currently present."""
    out: list[dict[str, Any]] = []
    for vid, spec in VENDOR_PRESETS.items():
        has_key = bool(os.environ.get(spec.api_key_env)) or vid == "ollama"
        out.append(
            {
                "vendor_id": vid,
                "display_name": spec.display_name,
                "protocol": spec.protocol,
                "default_model": spec.default_model,
                "api_key_env": spec.api_key_env,
                "configured": has_key,
            }
        )
    return out


class LlmProviderClient:
    """Zero-dependency HTTP JSON client supporting OpenAI-compatible, Gemini, and Anthropic protocols."""

    def __init__(
        self,
        vendor_id: str,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        timeout_sec: float = 45.0,
    ) -> None:
        if vendor_id not in VENDOR_PRESETS:
            raise ValueError(f"不支持的模型厂商: {vendor_id}，可选: {', '.join(VENDOR_PRESETS)}")
        self.spec = VENDOR_PRESETS[vendor_id]
        self.vendor_id = vendor_id
        self.api_key = api_key or os.environ.get(self.spec.api_key_env) or ("ollama" if vendor_id == "ollama" else "")
        self.model = model or self.spec.default_model
        env_url = os.environ.get(self.spec.base_url_env) if self.spec.base_url_env else None
        self.base_url = (base_url or env_url or self.spec.default_base_url).rstrip("/")
        self.timeout_sec = timeout_sec

    def chat_text(self, system_prompt: str, messages: list[dict[str, str]]) -> str:
        """Send a multi-turn conversation and return clean assistant text."""
        if not self.api_key and self.vendor_id != "ollama":
            raise RuntimeError(f"未配置 {self.spec.display_name} API Key（环境变量 {self.spec.api_key_env} 或本地配置）。")
        return self._dispatch_messages(system_prompt, messages)

    def ping(self) -> dict[str, Any]:
        """Verify live API connectivity and measure round-trip latency."""
        import time

        t0 = time.perf_counter()
        reply = self.chat_text(
            "You are a concise connectivity probe.",
            [{"role": "user", "content": "Reply with exactly: OK"}],
        )
        ms = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": True,
            "vendor_id": self.vendor_id,
            "display_name": self.spec.display_name,
            "model": self.model,
            "latency_ms": ms,
            "reply_preview": reply.strip()[:80],
        }

    def chat_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """Request a compact JSON object with 1-shot self-repair if the model wraps markdown fences."""
        if not self.api_key and self.vendor_id != "ollama":
            raise RuntimeError(f"未配置 {self.spec.display_name} API Key（环境变量 {self.spec.api_key_env}）。")

        raw = self._dispatch(system_prompt, user_prompt)
        parsed = _extract_json_object(raw)
        if parsed is not None:
            return parsed

        # 1-shot self-repair retry
        repair_prompt = (
            "你上一次的输出不是合法 JSON 对象。请仅返回一个严格合法的 JSON 对象，不要包含 Markdown 代码块或任何解释文字：\n"
            + raw[:1200]
        )
        raw2 = self._dispatch(system_prompt, repair_prompt)
        parsed2 = _extract_json_object(raw2)
        if parsed2 is None:
            raise ValueError(f"{self.spec.display_name} 返回内容无法解析为 JSON：{raw2[:200]}")
        return parsed2

    def _dispatch(self, system_prompt: str, user_prompt: str) -> str:
        return self._dispatch_messages(system_prompt, [{"role": "user", "content": user_prompt}])

    def _dispatch_messages(self, system_prompt: str, messages: list[dict[str, str]]) -> str:
        if self.spec.protocol == "gemini":
            return self._call_gemini(system_prompt, messages)
        if self.spec.protocol == "anthropic":
            return self._call_anthropic(system_prompt, messages)
        return self._call_openai_compat(system_prompt, messages)

    def _call_openai_compat(self, system_prompt: str, messages: list[dict[str, str]]) -> str:
        url = f"{self.base_url}/chat/completions"
        full_msgs = [{"role": "system", "content": system_prompt}, *messages]
        body: dict[str, Any] = {
            "model": self.model,
            "messages": full_msgs,
            "stream": False,
        }
        low_model = self.model.lower()
        if "reasoner" not in low_model and "v4-pro" not in low_model:
            body["temperature"] = 0.2
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"}
        resp = _http_post_json(url, body, headers, self.timeout_sec)
        msg = resp["choices"][0]["message"]
        return str(msg.get("content") or msg.get("reasoning_content") or "")

    def _call_gemini(self, system_prompt: str, messages: list[dict[str, str]]) -> str:
        url = f"{self.base_url}/models/{self.model}:generateContent?key={self.api_key}"
        contents = [
            {"role": "model" if m.get("role") == "assistant" else "user", "parts": [{"text": str(m.get("content") or "")}]}
            for m in messages
        ]
        body = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": {"temperature": 0.2},
        }
        resp = _http_post_json(url, body, {"Content-Type": "application/json"}, self.timeout_sec)
        return str(resp["candidates"][0]["content"]["parts"][0]["text"])

    def _call_anthropic(self, system_prompt: str, messages: list[dict[str, str]]) -> str:
        url = f"{self.base_url}/messages"
        body = {
            "model": self.model,
            "max_tokens": 1536,
            "temperature": 0.2,
            "system": system_prompt,
            "messages": [{"role": m.get("role", "user"), "content": str(m.get("content") or "")} for m in messages],
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        }
        resp = _http_post_json(url, body, headers, self.timeout_sec)
        return str(resp["content"][0]["text"])


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"HTTP {exc.code} 调用失败: {err_text}") from exc


def _extract_json_object(text: str) -> dict[str, Any] | None:
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", s, flags=re.DOTALL)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None

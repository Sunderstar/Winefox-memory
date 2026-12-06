"""Minimal OpenAI-compatible chat-completions client (standard library only).

This module does not need the OpenAI SDK. It works with HTTPS providers exposing
POST /chat/completions and with a localhost test server.
"""
from __future__ import annotations

import json
import os
import socket
from datetime import datetime, timezone
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


class ConfigError(ValueError):
    """User-adjustable .env configuration error."""


class LLMError(RuntimeError):
    """The model could not generate a usable reply."""


def _read_env(path: Path) -> dict[str, str]:
    """Read simple KEY=value configuration, including quoted values.

    Deliberately does not interpolate variables or execute any code.
    """
    if not path.exists():
        raise ConfigError(f"找不到配置文件：{path}。请创建或复制 .env.example 为 .env。")
    result = {}
    for line_no, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            raise ConfigError(f".env 第 {line_no} 行格式错误，应为 KEY=value")
        key, value = (s.strip() for s in line.split("=", 1))
        if not key.replace("_", "").isalnum() or not key[0].isalpha():
            raise ConfigError(f".env 第 {line_no} 行配置名无效")
        if value.startswith(('"', "'")):
            quote = value[0]
            if not value.endswith(quote) or len(value) < 2:
                raise ConfigError(f".env 第 {line_no} 行引号未闭合")
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        result[key] = value
    return result


def _endpoint(base_url: str) -> str:
    url = base_url.rstrip("/")
    if not url:
        raise ConfigError("BASE_URL 不可为空")
    parsed = urlsplit(url)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigError("BASE_URL 不应包含账号、密码、查询参数或 #片段")
    local_hosts = {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in local_hosts):
        raise ConfigError("出于 API Key 安全考虑，BASE_URL 必须是 HTTPS（本机 localhost 例外）")
    if not parsed.netloc:
        raise ConfigError("BASE_URL 缺少域名或端口")
    return url if url.endswith("/chat/completions") else url + "/chat/completions"


@dataclass(frozen=True)
class APIConfig:
    api_key: str
    base_url: str
    model: str
    temperature: float = 0.8
    max_tokens: int = 1024
    timeout: float = 60.0
    recent_messages: int = 12
    recall_limit: int = 6
    reasoning_effort: str | None = None

    @property
    def endpoint(self) -> str:
        return _endpoint(self.base_url)

    @classmethod
    def load(cls, file: str | Path) -> "APIConfig":
        values = _read_env(Path(file))
        for key in ("API_KEY", "BASE_URL", "MODEL", "TEMPERATURE", "MAX_TOKENS", "TIMEOUT", "RECENT_MESSAGES", "RECALL_LIMIT", "REASONING_EFFORT"):
            if key in os.environ:
                values[key] = os.environ[key]
        key = values.get("API_KEY", "").strip()
        if not key or key in {"你的API密钥", "YOUR_API_KEY", "sk-your-key-here"}:
            raise ConfigError("请先打开项目根目录的 .env，在 API_KEY= 后填写真实密钥。")
        model = values.get("MODEL", "deepseek-flash").strip()
        if not model:
            raise ConfigError("MODEL 不可为空")
        try:
            conf = cls(
                api_key=key,
                base_url=values.get("BASE_URL", "https://api.deepseek.com").strip(),
                model=model,
                temperature=float(values.get("TEMPERATURE", "0.8")),
                max_tokens=int(values.get("MAX_TOKENS", "1024")),
                timeout=float(values.get("TIMEOUT", "60")),
                recent_messages=int(values.get("RECENT_MESSAGES", "12")),
                recall_limit=int(values.get("RECALL_LIMIT", "6")),
                reasoning_effort=values.get("REASONING_EFFORT", "").strip() or None,
            )
        except ValueError as exc:
            raise ConfigError(".env 的温度、最大 Tokens、超时时间和消息数量必须填写有效数字") from exc
        _ = conf.endpoint  # validate before any request
        if not 0 <= conf.temperature <= 2:
            raise ConfigError("TEMPERATURE 应在 0~2 之间")
        if not 1 <= conf.max_tokens <= 100000:
            raise ConfigError("MAX_TOKENS 应在 1~100000 之间")
        if not 1 <= conf.timeout <= 600:
            raise ConfigError("TIMEOUT 应在 1~600 秒之间")
        if not 0 <= conf.recent_messages <= 5000 or not 0 <= conf.recall_limit <= 30:
            raise ConfigError("RECENT_MESSAGES 应在 0~5000 之间，RECALL_LIMIT 应在 0~30 之间")
        if conf.reasoning_effort and conf.reasoning_effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}:
            raise ConfigError("REASONING_EFFORT 的值无效；不支持此参数的服务商请留空")
        return conf

    def public_info(self) -> dict:
        return {
            "API_KEY": "已配置（隐藏）",
            "BASE_URL": self.base_url,
            "MODEL": self.model,
            "TEMPERATURE": self.temperature,
            "MAX_TOKENS": self.max_tokens,
            "TIMEOUT": self.timeout,
            "RECENT_MESSAGES": self.recent_messages,
            "RECALL_LIMIT": self.recall_limit,
            "REASONING_EFFORT": self.reasoning_effort or "未传递",
        }


class ChatCompletionsClient:
    def __init__(self, config: APIConfig):
        self.config = config
        self.last_usage: dict | None = None
        _ = self.config.endpoint

    def _chat_request(self, messages: list[dict], *, tools=None) -> dict:
        """One API request; preserve tool calls and transient reasoning on this turn.

        We never save provider reasoning to disk, including in normal chat logs.
        """
        body = {
            "model": self.config.model,
            "messages": messages,
            "stream": False,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        if self.config.reasoning_effort is not None:
            body["reasoning_effort"] = self.config.reasoning_effort
        if tools:
            body['tools'] = tools
        request = Request(
            self.config.endpoint,
            data=json.dumps(body,ensure_ascii=False).encode('utf-8'),
            method='POST',
            headers={'Authorization':f'Bearer {self.config.api_key}',
                     'Content-Type':'application/json; charset=utf-8',
                     'Accept':'application/json'},
        )
        try:
            with urlopen(request, timeout=self.config.timeout) as response:
                data=response.read(4_000_001)
        except HTTPError as exc:
            status=exc.code
            if status in (401,403):detail='身份验证失败。请检查 .env 中的 API_KEY 和 BASE_URL。'
            elif status==429:detail='请求过于频繁或额度受限，请检查服务商账户余额与限流设置。'
            elif status==404:detail='API 地址或模型不存在，请检查 BASE_URL 和 MODEL。'
            elif status==400:detail='请求参数可能不被当前服务商支持（可尝试关闭 episode_tool_enabled 或清空 REASONING_EFFORT）。'
            else:detail='服务商返回错误，请检查模型服务状态。'
            raise LLMError(f'API HTTP {status}：{detail}') from None
        except (URLError,socket.timeout,TimeoutError,OSError):
            raise LLMError('网络连接或请求超时失败。请检查网络、BASE_URL 和 TIMEOUT。') from None
        if len(data)>4_000_000:
            raise LLMError('API 回复过大，已拒绝读取。')
        try:
            response=json.loads(data)
            choice=response['choices'][0]
            if choice.get('finish_reason')=='length':raise ValueError('incomplete_generation')
            message=choice['message']
            if not isinstance(message,dict):raise ValueError('invalid_message')
            usage=response.get('usage')
            if isinstance(usage,dict):
                if self.last_usage is None:self.last_usage={}
                for k in ('prompt_tokens','completion_tokens','total_tokens','prompt_cache_hit_tokens',
                          'prompt_cache_miss_tokens'):
                    if isinstance(usage.get(k),int):self.last_usage[k]=self.last_usage.get(k,0)+usage[k]
                detail=usage.get('completion_tokens_details')
                if isinstance(detail,dict) and isinstance(detail.get('reasoning_tokens'),int):
                    self.last_usage['reasoning_tokens']=self.last_usage.get('reasoning_tokens',0)+detail['reasoning_tokens']
            return message
        except (TypeError,ValueError,KeyError,IndexError):
            raise LLMError('API 没有返回完整有效的聊天文字；可调高 MAX_TOKENS 或检查模型输出是否被截断。') from None

    @staticmethod
    def _answer_text(message):
        content=message.get('content')
        if isinstance(content,list):
            content=''.join(str(x.get('text','')) for x in content
                            if isinstance(x,dict) and x.get('type')=='text')
        if not isinstance(content,str) or not content.strip():
            raise LLMError('API 没有返回完整有效的聊天文字；可调高 MAX_TOKENS，或检查模型输出是否被截断。')
        return content.strip()

    def complete(self, messages: list[dict]) -> str:
        if not messages:raise ValueError('messages 不可为空')
        self.last_usage=None
        self.last_tool_trace=[]
        return self._answer_text(self._chat_request(messages))


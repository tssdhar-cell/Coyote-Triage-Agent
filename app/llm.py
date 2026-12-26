"""One interface over Gemini and Groq, with bounded retry and fallback. Every reply is validated by Pydantic."""
import json
import re
import time
from collections.abc import Callable
from typing import Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from . import config

T = TypeVar("T", bound=BaseModel)
ATTEMPTS_PER_PROVIDER = 2
MAX_RATE_LIMIT_WAIT_SECONDS = 60


class LLMError(Exception):
    def __init__(self, category: str, message: str = "", retry_after: float | None = None):
        super().__init__(message or category)
        self.category, self.retry_after = category, retry_after


class Provider(Protocol):
    name: str
    model: str

    def complete(self, system: str, user: str, schema: dict, name: str) -> str: ...


def strict_schema(model: type[BaseModel]) -> dict:
    """JSON schema that both providers accept: all fields required, nothing extra, no titles or defaults."""
    def clean(node, is_properties=False):
        if isinstance(node, list):
            return [clean(n) for n in node]
        if not isinstance(node, dict):
            return node
        out = {k: clean(v, k in ("properties", "$defs")) for k, v in node.items() if is_properties or k not in ("title", "default", "description")}
        if not is_properties and out.get("type") == "object":
            out["additionalProperties"] = False
            out["required"] = list(out.get("properties", {}))
        return out
    return clean(model.model_json_schema())


def _post(url: str, headers: dict, body: dict) -> dict:
    try:
        r = httpx.post(url, headers=headers, json=body, timeout=config.LLM_TIMEOUT_SECONDS)
    except httpx.TimeoutException:
        raise LLMError("timeout") from None
    except httpx.HTTPError:
        raise LLMError("network") from None
    if r.status_code != 200:  # the body is not logged: it can echo request content
        category = {429: "rate_limit", 413: "request_too_large", 404: "model_unavailable", 503: "model_unavailable", 401: "auth", 403: "auth"}.get(r.status_code, "http_error")
        delay = r.headers.get("retry-after") or next(iter(re.findall(r'"retryDelay":\s*"([\d.]+)s"', r.text)), None)
        raise LLMError(category, f"HTTP {r.status_code}", float(delay) if delay and re.fullmatch(r"[\d.]+", delay) else None)
    return r.json()


class GeminiProvider:
    name = "gemini"

    def __init__(self, model: str = config.GEMINI_MODEL):
        self.model = model

    def complete(self, system: str, user: str, schema: dict, name: str) -> str:
        data = _post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent",
            {"x-goog-api-key": config.api_key("gemini")},
            {"systemInstruction": {"parts": [{"text": system}]}, "contents": [{"role": "user", "parts": [{"text": user}]}],
             "generationConfig": {"responseMimeType": "application/json", "responseJsonSchema": schema, "maxOutputTokens": 8192}})
        try:
            return "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"] if not p.get("thought"))
        except (KeyError, IndexError):
            raise LLMError("empty_response") from None


class GroqProvider:
    name = "groq"

    def __init__(self, model: str = config.GROQ_MODEL):
        self.model = model

    def complete(self, system: str, user: str, schema: dict, name: str) -> str:
        data = _post(
            "https://api.groq.com/openai/v1/chat/completions",
            {"Authorization": f"Bearer {config.api_key('groq')}"},
            {"model": self.model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
             "response_format": {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}},
             "max_completion_tokens": 3000, "reasoning_effort": "low"})
        return data["choices"][0]["message"]["content"] or ""


def default_providers() -> list[Provider]:
    classes = {"gemini": GeminiProvider, "groq": GroqProvider}
    names = dict.fromkeys([config.LLM_PROVIDER, config.FALLBACK_LLM_PROVIDER])
    return [classes[n]() for n in names if n in classes and config.api_key(n)]


class LLMClient:
    def __init__(self, providers: list[Provider] | None = None, retry_wait: float = 1.0):
        self.providers = default_providers() if providers is None else providers
        self.retry_wait = retry_wait

    def generate(self, model: type[T], system: str, user: str, on_event: Callable[..., None]) -> T:
        """Try each provider. If all fail after a timeout, or a known rate-limit reset, try once more."""
        try:
            return self._try_providers(model, system, user, on_event)
        except LLMError as e:
            if e.retry_after is None or e.retry_after > MAX_RATE_LIMIT_WAIT_SECONDS:
                raise
            start = time.perf_counter()
            on_event("llm_wait", "started", {"seconds": round(e.retry_after)}, start)
            time.sleep(e.retry_after + self.retry_wait)
            return self._try_providers(model, system, user, on_event)

    def _try_providers(self, model: type[T], system: str, user: str, on_event: Callable[..., None]) -> T:
        waits: list[float] = []
        schema = strict_schema(model)
        for index, provider in enumerate(self.providers):
            prompt = user
            for attempt in range(1, ATTEMPTS_PER_PROVIDER + 1):
                start = time.perf_counter()
                info = {"provider": provider.name, "model": provider.model, "attempt": attempt, "fallback": index > 0, "output": model.__name__}
                try:
                    result = model.model_validate_json(provider.complete(system, prompt, schema, model.__name__))
                    on_event("llm_call", "ok", info, start)
                    return result
                except ValidationError as e:
                    problems = [{"field": ".".join(map(str, x["loc"])), "problem": x["msg"]} for x in e.errors()[:5]]
                    on_event("llm_call", "error", {**info, "error_category": "invalid_output"}, start)
                    prompt = f"{user}\n\nYour last reply did not match the schema: {json.dumps(problems)}. Return corrected JSON only."
                except LLMError as e:
                    on_event("llm_call", "error", {**info, "error_category": e.category}, start)
                    if e.retry_after is not None:
                        waits.append(e.retry_after)
                    if e.category == "timeout":
                        waits.append(0)  # worth one more round if the other provider fails too
                    if e.category in ("auth", "timeout", "rate_limit", "request_too_large"):
                        break  # retrying the same provider will not help soon enough; move on
                    if attempt < ATTEMPTS_PER_PROVIDER:
                        time.sleep(self.retry_wait)
        raise LLMError("all_providers_failed", retry_after=min(waits, default=None))

from collections.abc import Iterator
from dataclasses import dataclass, field
import json
import random
import time
from urllib.parse import urlsplit

import httpx

from .config import AgentConfig, estimate_cost_usd


TRANSIENT_STATUSES = {429, 500, 502, 503, 504}


@dataclass
class LlmResponse:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    model: str = ""
    provider: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    ttft_ms: int = 0
    latency_ms: int = 0
    estimated_cost_usd: float = 0.0
    retry_count: int = 0
    fallback_used: bool = False
    status: str = "succeeded"
    error_kind: str = ""
    reasoning_content: str = ""


class _CallError(Exception):
    def __init__(self, kind: str, transient: bool = False):
        self.kind = kind
        self.transient = transient


def _elapsed_ms(started: float) -> int:
    return max(1, round((time.monotonic() - started) * 1000))


def _estimated_tokens(value) -> int:
    if not value:
        return 0
    return max(1, (len(json.dumps(value, ensure_ascii=False).encode("utf-8")) + 3) // 4)


def _usage_count(usage: dict, key: str, estimated: int) -> int:
    count = usage.get(key)
    if type(count) is int and 0 <= count < 2**62:
        return count
    return estimated


class LlmClient:
    def __init__(self, config: AgentConfig):
        self.config = config
        self._http = httpx.Client(timeout=config.request_timeout_s, trust_env=False)
        self._omit_stream_usage: set[tuple[str, str]] = set()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._http.close()

    def complete(self, messages: list[dict], tools: list[dict] | None = None, *, stream: bool = True) -> LlmResponse:
        for item in self.stream_completion(messages, tools, stream=stream):
            if isinstance(item, LlmResponse):
                return item
        raise RuntimeError("LLM call ended without a result")

    def stream_completion(
        self, messages: list[dict], tools: list[dict] | None = None, *, stream: bool = True,
    ) -> Iterator[dict | LlmResponse]:
        config = self.config
        targets = [(config.base_url, config.api_key, config.model)]
        if config.fallback_model:
            targets.append((config.fallback_base_url, config.fallback_api_key, config.fallback_model))
        started = time.monotonic()
        retries = 0
        for target_index, (url, key, model) in enumerate(targets):
            fallback = target_index > 0
            provider = urlsplit(url).hostname or "openai-compatible"
            for attempt in range(config.max_retries + 1):
                try:
                    response = yield from self._request(url, key, model, messages, tools, stream)
                except _CallError as error:
                    kind, transient = error.kind, error.transient
                except httpx.TimeoutException:
                    kind, transient = "timeout", True
                except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError):
                    kind, transient = "connection_error", True
                except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                    kind, transient = "invalid_response_or_request", False
                else:
                    response.provider = provider
                    response.latency_ms = _elapsed_ms(started)
                    response.retry_count = retries
                    response.fallback_used = fallback
                    yield response
                    return

                if not transient or attempt == config.max_retries:
                    break
                delay = config.retry_base_delay_s * 2**min(attempt, 10)
                time.sleep(delay * random.uniform(1.0, 1.15))
                retries += 1

        yield LlmResponse(
            model=model, provider=provider, latency_ms=_elapsed_ms(started), retry_count=retries,
            fallback_used=fallback, status="failed", error_kind=kind,
        )

    def _request(self, base_url, api_key, model, messages, tools, stream):
        url = base_url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        payload = {"model": model, "messages": messages, "stream": stream}
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        if stream and (base_url, model) not in self._omit_stream_usage:
            payload["stream_options"] = {"include_usage": True}
        started = time.monotonic()

        while True:
            with self._http.stream("POST", url, headers=headers, json=payload) as response:
                if response.status_code in (400, 422) and "stream_options" in payload:
                    body = response.read().lower()
                    if b"stream_options" in body or b"include_usage" in body:
                        del payload["stream_options"]
                        self._omit_stream_usage.add((base_url, model))
                        continue
                if not response.is_success:
                    code = response.status_code
                    raise _CallError(f"http_{code}", code in TRANSIENT_STATUSES)
                if stream:
                    result, usage = yield from self._read_stream(response, model, started)
                else:
                    response.read()
                    result, usage = self._read_message(response.json(), model, started)
                result.prompt_tokens = _usage_count(usage, "prompt_tokens", _estimated_tokens([messages, tools]))
                completion_parts = [result.content, result.tool_calls]
                if result.reasoning_content:
                    completion_parts.append(result.reasoning_content)
                result.completion_tokens = _usage_count(
                    usage, "completion_tokens", _estimated_tokens(completion_parts) if any(completion_parts) else 0,
                )
                result.total_tokens = _usage_count(
                    usage, "total_tokens", result.prompt_tokens + result.completion_tokens,
                )
                result.estimated_cost_usd = estimate_cost_usd(model, result.prompt_tokens, result.completion_tokens)
                return result

    @staticmethod
    def _read_message(body, model, started):
        if not isinstance(body, dict) or body.get("error"):
            raise _CallError("invalid_response")
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise _CallError("invalid_response")
        choice = choices[0]
        if choice.get("finish_reason") == "length":
            raise _CallError("completion_truncated")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise _CallError("invalid_response")
        content = message.get("content")
        reasoning = message.get("reasoning_content")
        raw_calls = message.get("tool_calls")
        return LlmResponse(
            content=content if isinstance(content, str) else "",
            reasoning_content=reasoning if isinstance(reasoning, str) else "",
            tool_calls=_checked_calls(raw_calls if isinstance(raw_calls, list) else []),
            model=body["model"] if isinstance(body.get("model"), str) else model,
            ttft_ms=_elapsed_ms(started),
        ), body.get("usage") if isinstance(body.get("usage"), dict) else {}

    @staticmethod
    def _read_stream(response, model, started):
        result = LlmResponse(model=model)
        usage = {}
        parts = []
        reasoning_parts = []
        calls = {}
        finished = False
        for line in response.iter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                finished = True
                break
            try:
                chunk = json.loads(data)
            except (ValueError, RecursionError):
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("error"):
                raise _CallError("stream_error")
            if isinstance(chunk.get("model"), str):
                result.model = chunk["model"]
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
            choices = chunk.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                continue
            choice = choices[0]
            if choice.get("finish_reason") == "length":
                raise _CallError("completion_truncated")
            finished |= choice.get("finish_reason") in ("stop", "tool_calls")
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            event = {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                parts.append(content)
                event["content"] = content
            reasoning = delta.get("reasoning_content")
            has_reasoning = isinstance(reasoning, str) and bool(reasoning)
            if has_reasoning:
                reasoning_parts.append(reasoning)
            raw_calls = delta.get("tool_calls")
            has_tool_calls = isinstance(raw_calls, list) and bool(raw_calls)
            if has_tool_calls:
                indexes = []
                for item in raw_calls:
                    if isinstance(item, dict) and _append_tool_delta(calls, item):
                        indexes.append(item["index"])
                if indexes:
                    event["tool_call_indexes"] = indexes
            if not result.ttft_ms and (event or has_reasoning or has_tool_calls):
                result.ttft_ms = _elapsed_ms(started)
            if event:
                yield event
        if not finished or not result.ttft_ms:
            raise _CallError("incomplete_stream", transient=True)
        result.content = "".join(parts)
        result.reasoning_content = "".join(reasoning_parts)
        result.tool_calls = _checked_calls([call for _, call in sorted(calls.items())])
        return result, usage


def _append_tool_delta(calls, item) -> bool:
    index = item.get("index")
    if type(index) is not int or index < 0:
        return False
    call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
    call_id, function = item.get("id"), item.get("function")
    changed = False
    if isinstance(call_id, str) and call_id:
        call["id"] += call_id
        changed = True
    if isinstance(function, dict):
        for field_name in ("name", "arguments"):
            fragment = function.get(field_name)
            if isinstance(fragment, str) and fragment:
                call["function"][field_name] += fragment
                changed = True
    return changed


def _checked_calls(calls):
    ids = set()
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        if (
            not isinstance(function, dict)
            or not isinstance(call.get("id"), str) or not call["id"] or call["id"] in ids
            or call.get("type", "function") != "function"
            or not isinstance(function.get("name"), str) or not function["name"]
            or not isinstance(function.get("arguments"), str)
        ):
            raise _CallError("invalid_tool_call")
        ids.add(call["id"])
    return calls

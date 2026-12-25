"""Unit tests for the live generation provider adapters and fallback cascade.

All HTTP is faked with ``httpx.MockTransport`` (no network, no live LLM). Retry
backoff is set to ``0`` so transient-retry paths run instantly. The tests assert
the three-layer failure model:

- Layer 1 (adapter): transient failures retry the same model; leg-fatal failures
  raise immediately.
- Layer 2 (FallbackProvider): cross-leg failover, leg-fatal circuit breaker,
  exhaustion, and that a non-ProviderError (e.g. a PII ValidationError) is never
  caught.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Literal, cast

import anthropic as anthropic_sdk
import httpx
import pytest
import structlog
from structlog.testing import LogCapture

from cyo_adventure.core.config import Settings
from cyo_adventure.core.exceptions import (
    BusinessLogicError,
    ConfigurationError,
    ProviderError,
    ValidationError,
)
from cyo_adventure.generation.provider import MockProvider, build_anthropic_leg
from cyo_adventure.generation.providers import (
    AnthropicProvider,
    FallbackProvider,
    ModalProvider,
    OpenRouterProvider,
)
from cyo_adventure.generation.providers import openrouter as openrouter_module
from cyo_adventure.generation.providers._base import (
    dig_flat_reasoning_tokens,
    strip_code_fences,
)
from cyo_adventure.generation.usage import Completion, TokenUsage

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    """Return an AsyncClient backed by a MockTransport running ``handler``."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _openrouter_ok_body(content: str) -> dict[str, object]:
    """Return a minimal OpenRouter chat-completions success payload.

    Carries the OpenAI-shaped ``usage`` block a real response includes, so the
    adapters' token capture is exercised by every success-path test rather than
    only by the dedicated usage tests.
    """
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8},
    }


def _anthropic_client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> anthropic_sdk.AsyncAnthropic:
    """Return an AsyncAnthropic backed by a MockTransport, with SDK retries off.

    max_retries=0 disables the SDK's own built-in retry so AnthropicProvider's
    Layer-1 run_with_retries loop is the only retry loop exercised in tests.
    """
    return anthropic_sdk.AsyncAnthropic(
        api_key="test-key",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _anthropic_ok_body(text: str) -> dict[str, object]:
    """Return a minimal Anthropic Messages API success payload."""
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-6",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


def _sse(events: list[dict[str, object]]) -> httpx.Response:
    """Return a 200 event-stream response carrying ``events`` in order."""
    text = "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=text)


def _anthropic_events(
    text: str | None,
    *,
    stop_reason: str | None = "end_turn",
    usage: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    """Return the event sequence the Messages API streams for one text answer.

    ``text=None`` streams no content block at all, which is what an answer
    spent entirely on hidden reasoning looks like once the reasoning is dropped.
    ``stop_reason=None`` leaves the closing events off, which is what a
    connection the far end gave up on looks like.
    """
    opening = _anthropic_ok_body("")
    opening["content"] = []
    opening["stop_reason"] = None
    if usage is not None:
        opening["usage"] = usage
    events: list[dict[str, object]] = [{"type": "message_start", "message": opening}]
    if text is not None:
        events += [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
            {"type": "content_block_stop", "index": 0},
        ]
    if stop_reason is not None:
        events += [
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 5},
            },
            {"type": "message_stop"},
        ]
    return events


def _anthropic_ok(text: str) -> httpx.Response:
    """Return a complete streamed text answer."""
    return _sse(_anthropic_events(text))


def _anthropic_error_body(error_type: str, message: str) -> dict[str, object]:
    """Return an Anthropic API error payload shape."""
    return {"type": "error", "error": {"type": error_type, "message": message}}


def _openrouter(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    model: str = "anthropic/claude-sonnet-4.6",
    max_retries: int = 3,
    effort: Literal["off", "low", "medium", "high"] = "off",
) -> OpenRouterProvider:
    """Build an OpenRouterProvider wired to a mock client with no backoff sleep."""
    return OpenRouterProvider(
        api_key="test-key",
        model=model,
        base_url="https://openrouter.ai/api/v1",
        timeout_seconds=30,
        effort=effort,
        max_retries=max_retries,
        backoff_base_seconds=0,
        client=_client(handler),
    )


def _modal(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    model: str = "google/gemma-4-26b-a4b-it",
    proxy_key: str | None = "test-key-id",
    proxy_secret: str | None = "test-key-secret",
    max_retries: int = 3,
) -> ModalProvider:
    """Build a ModalProvider wired to a mock client with no backoff sleep."""
    return ModalProvider(
        base_url="https://example--cyo-standard.modal.run/v1",
        model=model,
        proxy_key=proxy_key,
        proxy_secret=proxy_secret,
        timeout_seconds=30,
        max_retries=max_retries,
        backoff_base_seconds=0,
        client=_client(handler),
    )


# ---------------------------------------------------------------------------
# MockProvider
# ---------------------------------------------------------------------------


class TestMockProviderCompleteWithImage:
    @pytest.mark.asyncio
    async def test_returns_next_queued_response_ignoring_the_image(self) -> None:
        provider = MockProvider(responses=['{"verdict": "flag", "notes": "x"}'])
        result = await provider.complete_with_image(
            system="s",
            prompt="p",
            image_bytes=b"ignored",
            image_mime="image/png",
            max_tokens=10,
        )
        assert result.text == '{"verdict": "flag", "notes": "x"}'
        assert provider.calls == ["p"]

    @pytest.mark.asyncio
    async def test_raises_when_queue_exhausted(self) -> None:
        provider = MockProvider(responses=[])
        with pytest.raises(BusinessLogicError):
            await provider.complete_with_image(
                system="s",
                prompt="p",
                image_bytes=b"x",
                image_mime="image/png",
                max_tokens=10,
            )


# ---------------------------------------------------------------------------
# OpenRouterProvider
# ---------------------------------------------------------------------------


class TestOpenRouterProvider:
    """OpenRouter adapter: success, error mapping, retry, caching, reasoning."""

    @pytest.mark.asyncio
    async def test_success_returns_content_verbatim(self) -> None:
        """A 200 response returns the model content with no fence stripping."""
        raw = '{"id": "s_x", "title": "T"}'

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_openrouter_ok_body(raw))

        provider = _openrouter(handler)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == raw

    @pytest.mark.asyncio
    async def test_request_sends_model_and_max_tokens(self) -> None:
        """The request body carries model and max_tokens."""
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return httpx.Response(200, json=_openrouter_ok_body("{}"))

        provider = _openrouter(handler)
        await provider.complete(system="s", prompt="u", max_tokens=4096)
        assert captured["model"] == "anthropic/claude-sonnet-4.6"
        assert captured["max_tokens"] == 4096

    @pytest.mark.asyncio
    async def test_effort_off_omits_reasoning_param(self) -> None:
        """With effort='off' (the default) no reasoning param is sent.

        Story generation is structured-JSON; enabling reasoning on Claude burns
        the max_tokens budget on thinking and returns empty content.
        """
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return httpx.Response(200, json=_openrouter_ok_body("{}"))

        provider = _openrouter(handler, effort="off")
        await provider.complete(system="s", prompt="u", max_tokens=4096)
        assert "reasoning" not in captured

    @pytest.mark.asyncio
    async def test_explicit_effort_sends_reasoning_param(self) -> None:
        """A non-off effort is forwarded as reasoning.effort (opt-in)."""
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return httpx.Response(200, json=_openrouter_ok_body("{}"))

        provider = _openrouter(handler, effort="high")
        await provider.complete(system="s", prompt="u", max_tokens=4096)
        assert captured["reasoning"] == {"effort": "high"}

    @pytest.mark.asyncio
    async def test_anthropic_model_marks_system_block_cacheable(self) -> None:
        """For anthropic/* models the system block carries cache_control."""
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return httpx.Response(200, json=_openrouter_ok_body("{}"))

        provider = _openrouter(handler, model="anthropic/claude-sonnet-4.6")
        await provider.complete(system="SCHEMA", prompt="u", max_tokens=100)
        messages = captured["messages"]
        assert isinstance(messages, list)
        system_msg = messages[0]
        assert isinstance(system_msg["content"], list)
        block = system_msg["content"][0]
        assert block["text"] == "SCHEMA"
        assert block["cache_control"] == {"type": "ephemeral"}

    @pytest.mark.asyncio
    async def test_non_anthropic_model_uses_plain_system_string(self) -> None:
        """For non-anthropic models the system content is a plain string."""
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return httpx.Response(200, json=_openrouter_ok_body("{}"))

        provider = _openrouter(handler, model="google/gemma-4-31b-it:free")
        await provider.complete(system="SCHEMA", prompt="u", max_tokens=100)
        messages = captured["messages"]
        assert isinstance(messages, list)
        assert messages[0]["content"] == "SCHEMA"

    @pytest.mark.asyncio
    async def test_404_is_leg_fatal_without_retry(self) -> None:
        """An invalid/unavailable model (404) raises leg-fatal and does not retry."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(404, json={"error": "no such model"})

        provider = _openrouter(handler)
        with pytest.raises(
            ProviderError, match=r"openrouter returned leg-fatal HTTP 404"
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is True
        assert calls == 1

    @pytest.mark.asyncio
    async def test_401_is_leg_fatal(self) -> None:
        """An auth failure (401) raises leg-fatal."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "bad key"})

        provider = _openrouter(handler)
        with pytest.raises(
            ProviderError, match=r"openrouter returned leg-fatal HTTP 401"
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 402, 403])
    async def test_other_4xx_are_leg_fatal_without_retry(self, status: int) -> None:
        """400 (bad request), 402 (out of credits), and 403 (forbidden) are
        leg-fatal and must not retry against the same model."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(status, json={"error": "fatal"})

        provider = _openrouter(handler)
        with pytest.raises(
            ProviderError, match=rf"openrouter returned leg-fatal HTTP {status}"
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is True
        assert exc_info.value.status_code == status
        assert calls == 1

    @pytest.mark.asyncio
    async def test_429_retries_then_succeeds(self) -> None:
        """A rate-limit (429) is transient: retry then succeed."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(429, json={"error": "slow down"})
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _openrouter(handler)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == "ok"
        assert calls == 2

    @pytest.mark.asyncio
    async def test_persistent_5xx_exhausts_to_transient_error(self) -> None:
        """A persistent 500 exhausts retries and raises a non-leg-fatal error."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500, json={"error": "boom"})

        provider = _openrouter(handler, max_retries=3)
        with pytest.raises(
            ProviderError,
            match=r"openrouter transient failure persisted after 3 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False
        assert calls == 3

    @pytest.mark.asyncio
    async def test_exhaustion_error_names_the_last_attempts_cause(self) -> None:
        """The exhaustion message carries the final attempt's own error.

        Harness journals record ``str(exc)``, and the flattened message hid
        the raw cause of every zero-content stop: 4 of 15 live (skeleton,
        brief) pairs were lost to `content_filter` or finish_reason=None
        replies journalled only as "transient failure persisted"
        (AL-492/AL-517/UW-C309). An empty 200 with finish_reason None (the
        predecessor's book-0 signature) must surface that shape in the raised
        message. The `content_filter` shape has its own earlier stop now
        (UW-C329) and is tested separately.
        """

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": ""}}]},
            )

        provider = _openrouter(handler, max_retries=2)
        with pytest.raises(
            ProviderError,
            match=r"persisted after 2 attempts \(last: .*finish_reason=None",
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_a_second_content_filter_stop_ends_the_leg(self) -> None:
        """UW-C329 interim (ruled 2026-08-21): two filter stops, never three.

        The filter fires on the (skeleton, brief) pair and the measured third
        identical attempt bought nothing, so the second zero-content
        `content_filter` stop raises leg-fatal, spending exactly two calls of
        a three-retry budget.
        """
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": ""},
                            "finish_reason": "content_filter",
                        }
                    ]
                },
            )

        provider = _openrouter(handler, max_retries=3)
        with pytest.raises(
            ProviderError, match=r"content_filter.*2.*times.*re-anchor"
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is True
        assert calls == 2

    @pytest.mark.asyncio
    async def test_one_filter_stop_then_success_still_succeeds(self) -> None:
        """A single filter stop stays retryable: intermittent rescues are real."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {"content": ""},
                                "finish_reason": "content_filter",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": "ok"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )

        provider = _openrouter(handler, max_retries=3)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == "ok"
        assert calls == 2

    @pytest.mark.asyncio
    async def test_a_400_keeps_the_upstream_diagnostic_out_of_the_message(
        self,
    ) -> None:
        """A 400 raises the flat, vendor-authored reason and nothing more.

        The diagnostic itself (a context overflow that missed a 163,840-token
        window by one token, AL-519/UW-C324) still has to reach an operator,
        but it is third-party free text on a path that ends at a
        guardian-visible ``job.error``, so it goes to the log instead. See
        TestOpenRouterErrorDetail for both halves of that contract.
        """

        def handler(_request: httpx.Request) -> httpx.Response:
            nested = (
                '{"error": {"message": "This model maximum context length is '
                '163840 tokens.", "type": "invalid_request_error"}}'
            )
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Provider returned error",
                        "code": 400,
                        "metadata": {"raw": nested},
                    }
                },
            )

        provider = _openrouter(handler, max_retries=3)
        with pytest.raises(
            ProviderError,
            match=r"openrouter returned leg-fatal HTTP 400 "
            r"\(invalid request or unavailable model\)$",
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is True
        assert "maximum context length" not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_connect_error_is_transient_and_retried(self) -> None:
        """A transport error (connect/timeout) is transient and retried."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls < 2:
                raise httpx.ConnectError("refused")
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _openrouter(handler)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == "ok"
        assert calls == 2

    @pytest.mark.asyncio
    async def test_decoding_error_is_transient_and_retried(self) -> None:
        """httpx.DecodingError is a RequestError sibling of TransportError, not
        a subclass of it; a narrower except clause would let it propagate
        uncaught past every caller's `except ProviderError`."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls < 2:
                raise httpx.DecodingError("bad content-encoding")
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _openrouter(handler)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == "ok"
        assert calls == 2

    @pytest.mark.asyncio
    async def test_too_many_redirects_is_transient_and_retried(self) -> None:
        """httpx.TooManyRedirects is the other RequestError sibling excluded by
        the narrower (TimeoutException, TransportError) tuple this replaces."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls < 2:
                raise httpx.TooManyRedirects("redirect loop")
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _openrouter(handler)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == "ok"
        assert calls == 2

    @pytest.mark.asyncio
    async def test_empty_content_raises_transient(self) -> None:
        """A 200 with empty content raises a non-leg-fatal ProviderError."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_openrouter_ok_body(""))

        provider = _openrouter(handler, max_retries=1)
        with pytest.raises(
            ProviderError,
            match=r"openrouter transient failure persisted after 1 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_malformed_payload_raises_transient(self) -> None:
        """A 200 missing the choices array raises a non-leg-fatal ProviderError."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"unexpected": True})

        provider = _openrouter(handler, max_retries=1)
        with pytest.raises(
            ProviderError,
            match=r"openrouter transient failure persisted after 1 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False

    def test_name_includes_model(self) -> None:
        """The leg name combines provider and model id."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _openrouter(handler, model="anthropic/claude-sonnet-4.6")
        assert provider.name == "openrouter:anthropic/claude-sonnet-4.6"

    @pytest.mark.asyncio
    async def test_strips_markdown_code_fence(self) -> None:
        """A model that wraps JSON in a ```json fence is normalized to raw JSON.

        Gemini Flash and Haiku wrap output despite instructions; the orchestrator
        parses with json.loads, so the adapter must return de-fenced content.
        """
        fenced = '```json\n{"schema_version": "1.0"}\n```'

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_openrouter_ok_body(fenced))

        provider = _openrouter(handler)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == '{"schema_version": "1.0"}'
        assert json.loads(result.text) == {"schema_version": "1.0"}

    @pytest.mark.asyncio
    async def test_complete_with_image_sends_multimodal_content_array(self) -> None:
        """The user message carries a text block and a base64 data-URI image block."""
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return httpx.Response(200, json=_openrouter_ok_body('{"verdict": "pass"}'))

        provider = _openrouter(handler)
        result = await provider.complete_with_image(
            system="SYSTEM",
            prompt="USER TEXT",
            image_bytes=b"\x89PNGtest",
            image_mime="image/png",
            max_tokens=100,
        )
        assert result.text == '{"verdict": "pass"}'
        messages = captured["messages"]
        assert isinstance(messages, list)
        assert messages[0] == {"role": "system", "content": "SYSTEM"}
        user_content = messages[1]["content"]
        assert isinstance(user_content, list)
        assert user_content[0] == {"type": "text", "text": "USER TEXT"}
        image_block = user_content[1]
        assert image_block["type"] == "image_url"
        assert image_block["image_url"]["url"].startswith("data:image/png;base64,")

    @pytest.mark.asyncio
    async def test_complete_with_image_404_is_leg_fatal(self) -> None:
        """Status classification is shared with complete(): a 404 is leg-fatal.

        Leg-fatal means not retried: unlike the transient-status tests above
        (which assert calls == 2 after one retry), this asserts the handler
        was invoked exactly once, protecting the multimodal path the same way
        TestOpenRouterCompletion's complete() tests protect the text-only one.
        """
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(404, json={"error": {"message": "no such model"}})

        provider = _openrouter(handler, max_retries=3)
        with pytest.raises(ProviderError) as exc_info:
            await provider.complete_with_image(
                system="s",
                prompt="u",
                image_bytes=b"x",
                image_mime="image/png",
                max_tokens=100,
            )
        assert exc_info.value.leg_fatal is True
        assert calls == 1


class TestStripCodeFences:
    """Unit tests for the shared fence-stripping helper."""

    def test_plain_json_unchanged(self) -> None:
        """Raw JSON without a fence is returned unchanged (original models)."""
        assert strip_code_fences('{"a": 1}') == '{"a": 1}'

    def test_json_language_fence(self) -> None:
        """A ```json fence is removed."""
        assert strip_code_fences('```json\n{"a": 1}\n```') == '{"a": 1}'

    def test_bare_fence(self) -> None:
        """A bare ``` fence (no language tag) is removed."""
        assert strip_code_fences('```\n{"a": 1}\n```') == '{"a": 1}'

    def test_surrounding_whitespace(self) -> None:
        """Leading/trailing whitespace around the fence is trimmed."""
        assert strip_code_fences('  \n```json\n{"a": 1}\n```\n  ') == '{"a": 1}'


# ---------------------------------------------------------------------------
# FallbackProvider
# ---------------------------------------------------------------------------


class _StubLeg:
    """A scripted GenerationProvider leg for cascade tests."""

    def __init__(self, name: str, outcomes: list[object]) -> None:
        """Build a stub leg.

        Args:
            name: The leg name (used in cascade labels/logs).
            outcomes: Per-call outcomes; each is a ``str`` to return or an
                ``Exception`` to raise, consumed in order.
        """
        self.name = name
        self._outcomes = outcomes
        self.calls = 0

    async def complete(
        self, *, system: str, prompt: str, max_tokens: int
    ) -> Completion:
        """Return or raise the next scripted outcome."""
        _ = (system, prompt, max_tokens)
        outcome = self._outcomes[self.calls]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        # Each leg reports usage under its OWN name; the cascade must forward
        # the winning leg's record rather than relabelling it "fallback".
        return Completion(
            text=str(outcome),
            usage=TokenUsage(
                provider=self.name,
                model=f"{self.name}-model",
                input_tokens=3,
                output_tokens=4,
                duration_ms=1,
            ),
        )


class TestFallbackProvider:
    """Composite cascade: failover, circuit breaker, exhaustion, propagation."""

    @pytest.mark.asyncio
    async def test_first_leg_success_skips_others(self) -> None:
        """When the first leg succeeds, later legs are not called."""
        leg_a = _StubLeg("a", ["ok"])
        leg_b = _StubLeg("b", ["never"])
        cascade = FallbackProvider(legs=[leg_a, leg_b])
        result = await cascade.complete(system="s", prompt="u", max_tokens=10)
        assert result.text == "ok"
        assert leg_b.calls == 0

    @pytest.mark.asyncio
    async def test_transient_failover_to_next_leg(self) -> None:
        """A leg's ProviderError fails over to the next live leg."""
        leg_a = _StubLeg("a", [ProviderError("down", leg_fatal=False)])
        leg_b = _StubLeg("b", ["ok"])
        cascade = FallbackProvider(legs=[leg_a, leg_b])
        result = await cascade.complete(system="s", prompt="u", max_tokens=10)
        assert result.text == "ok"
        assert leg_a.calls == 1
        assert leg_b.calls == 1

    @pytest.mark.asyncio
    async def test_leg_fatal_marks_leg_dead_for_subsequent_calls(self) -> None:
        """A leg-fatal failure marks the leg dead so it is skipped next call."""
        leg_a = _StubLeg("a", [ProviderError("gone", leg_fatal=True), "should-not-run"])
        leg_b = _StubLeg("b", ["first", "second"])
        cascade = FallbackProvider(legs=[leg_a, leg_b])

        first = await cascade.complete(system="s", prompt="u", max_tokens=10)
        second = await cascade.complete(system="s", prompt="u", max_tokens=10)

        assert first.text == "first"
        assert second.text == "second"
        # leg_a was tried exactly once (the leg-fatal call) and never again.
        assert leg_a.calls == 1
        assert leg_b.calls == 2

    @pytest.mark.asyncio
    async def test_all_legs_exhausted_raises_provider_error(self) -> None:
        """When every leg fails, the cascade raises ProviderError."""
        leg_a = _StubLeg("a", [ProviderError("a down", leg_fatal=False)])
        leg_b = _StubLeg("b", [ProviderError("b down", leg_fatal=False)])
        cascade = FallbackProvider(legs=[leg_a, leg_b])
        with pytest.raises(
            ProviderError, match=r"all fallback legs exhausted"
        ) as exc_info:
            await cascade.complete(system="s", prompt="u", max_tokens=10)
        assert "exhausted" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_non_provider_error_propagates_uncaught(self) -> None:
        """A non-ProviderError (e.g. a PII ValidationError) is never caught."""
        leg_a = _StubLeg("a", [ValidationError("PII", field="prompt")])
        leg_b = _StubLeg("b", ["should-not-run"])
        cascade = FallbackProvider(legs=[leg_a, leg_b])
        with pytest.raises(ValidationError, match=r"PII"):
            await cascade.complete(system="s", prompt="u", max_tokens=10)
        # The cascade did not fail over past the raising leg.
        assert leg_b.calls == 0

    @pytest.mark.asyncio
    async def test_attempt_cap_raises(self) -> None:
        """The per-run attempt cap bounds total leg invocations."""
        leg_a = _StubLeg("a", [ProviderError("x", leg_fatal=False)] * 5)
        leg_b = _StubLeg("b", [ProviderError("y", leg_fatal=False)] * 5)
        cascade = FallbackProvider(legs=[leg_a, leg_b], max_total_attempts=1)
        with pytest.raises(
            ProviderError, match=r"fallback exceeded the per-run attempt cap of 1"
        ) as exc_info:
            await cascade.complete(system="s", prompt="u", max_tokens=10)
        # Cap is 1: the first leg consumes the only allowed attempt, then the cap
        # trips before the second leg runs.
        assert "attempt cap" in str(exc_info.value)
        assert leg_a.calls == 1
        assert leg_b.calls == 0

    def test_name_lists_legs_in_order(self) -> None:
        """The cascade name lists its legs in order."""
        cascade = FallbackProvider(legs=[_StubLeg("a", []), _StubLeg("b", [])])
        assert cascade.name == "fallback[a,b]"

    def test_attribution_is_unknown_before_any_leg_answers(self) -> None:
        """A cascade that has not run cannot name a backend or a model.

        ``None`` is the only honest answer, and it is the one every caller
        must see. The reviewer-independence check compares these strings for
        equality and reads an unequal pair as "independent", so a confident
        wrong label here is strictly worse than an absent one.
        """
        cascade = FallbackProvider(legs=[_StubLeg("a", []), _StubLeg("b", [])])
        assert cascade.model is None
        assert cascade.resolved_provider is None

    @pytest.mark.asyncio
    async def test_attribution_names_the_leg_that_answered(self) -> None:
        """After a failover the cascade reports leg B, not leg A and not itself."""
        cascade = FallbackProvider(
            legs=[
                _StubLeg("a", [ProviderError("down", leg_fatal=False)]),
                _StubLeg("b", ["ok"]),
            ]
        )
        await cascade.complete(system="s", prompt="u", max_tokens=10)
        assert cascade.resolved_provider == "b"
        assert cascade.model == "b-model"

    @pytest.mark.asyncio
    async def test_attribution_follows_a_later_failover(self) -> None:
        """The attribution tracks the most recent answer, not the first one.

        One cascade serves every completion of a story, so a leg that dies
        mid-run moves the attribution. Recording only the first answer would
        misattribute every call after the switch.
        """
        cascade = FallbackProvider(
            legs=[
                _StubLeg("a", ["first", ProviderError("gone", leg_fatal=True)]),
                _StubLeg("b", ["second"]),
            ]
        )
        await cascade.complete(system="s", prompt="u", max_tokens=10)
        assert cascade.model == "a-model"
        await cascade.complete(system="s", prompt="u", max_tokens=10)
        assert cascade.model == "b-model"

    @pytest.mark.asyncio
    async def test_the_cascade_label_survives_a_failover(self) -> None:
        """``name`` stays the cascade label; the resolved attribution is separate.

        The job row wants to record which cascade ran, because that is what an
        operator reading the run needs; the independence check wants the single
        leg that answered. Collapsing the two into one field loses whichever
        one it does not report.
        """
        cascade = FallbackProvider(
            legs=[
                _StubLeg("a", [ProviderError("down", leg_fatal=False)]),
                _StubLeg("b", ["ok"]),
            ]
        )
        await cascade.complete(system="s", prompt="u", max_tokens=10)
        assert cascade.name == "fallback[a,b]"


# ---------------------------------------------------------------------------
# ProviderError construction invariant
# ---------------------------------------------------------------------------


class TestProviderErrorInvariant:
    """The leg_fatal/status_code pairing guard that protects the circuit breaker."""

    def test_provider_error_rejects_fatal_success_status(self) -> None:
        """leg_fatal=True with a successful (< 400) status_code is rejected: a
        2xx/3xx response cannot represent a fatal leg failure."""
        with pytest.raises(ValueError, match="contradictory"):
            ProviderError(
                "impossible", provider="openrouter", status_code=200, leg_fatal=True
            )

    def test_provider_error_allows_fatal_4xx(self) -> None:
        """leg_fatal=True with a 4xx status_code is the normal leg-fatal case."""
        err = ProviderError(
            "bad model", provider="openrouter", status_code=404, leg_fatal=True
        )
        assert err.leg_fatal is True
        assert err.status_code == 404

    def test_provider_error_allows_transient_without_status(self) -> None:
        """A transient error (leg_fatal=False) needs no status_code."""
        err = ProviderError("timeout", provider="modal", leg_fatal=False)
        assert err.leg_fatal is False
        assert err.status_code is None


# ---------------------------------------------------------------------------
# OpenRouterProvider: additional branch coverage
# ---------------------------------------------------------------------------


class TestOpenRouterProviderBranches:
    """Cover the remaining uncovered branches in the OpenRouter adapter."""

    @pytest.mark.asyncio
    async def test_non_json_response_body_raises_transient(self) -> None:
        """A response body that is not valid JSON raises a non-leg-fatal ProviderError."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="not-json-at-all")

        provider = _openrouter(handler)
        with pytest.raises(
            ProviderError,
            match=r"openrouter transient failure persisted after 3 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_unexpected_4xx_is_leg_fatal(self) -> None:
        """A 4xx not in the explicit maps (e.g. 405) is still leg-fatal."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(405, json={"error": "method not allowed"})

        provider = _openrouter(handler)
        with pytest.raises(
            ProviderError, match=r"openrouter returned leg-fatal HTTP 405"
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is True
        assert "405" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_dig_content_non_dict_payload_raises_via_empty_content(self) -> None:
        """A JSON list response body triggers the 'no content' ProviderError path."""

        def handler(_request: httpx.Request) -> httpx.Response:
            # A JSON array is valid JSON but fails as_str_map(payload) -> None.
            return httpx.Response(200, json=[1, 2, 3])

        provider = _openrouter(handler)
        with pytest.raises(
            ProviderError,
            match=r"openrouter transient failure persisted after 3 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_dig_content_non_dict_choice_raises_via_empty_content(self) -> None:
        """When choices[0] is not a dict the content path falls through to empty."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"choices": ["not-a-dict"]})

        provider = _openrouter(handler)
        with pytest.raises(
            ProviderError,
            match=r"openrouter transient failure persisted after 3 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_dig_content_non_dict_message_raises_via_empty_content(self) -> None:
        """When message is not a dict the content path returns None -> empty content."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"choices": [{"message": "not-a-dict"}]})

        provider = _openrouter(handler)
        with pytest.raises(
            ProviderError,
            match=r"openrouter transient failure persisted after 3 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_attempt_without_injected_client_creates_own_async_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No client injected: the adapter opens and closes its own httpx.AsyncClient."""
        real_async_client = httpx.AsyncClient

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        def _fake_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", _fake_client)
        provider = OpenRouterProvider(
            api_key="test-key",
            model="anthropic/claude-sonnet-4.6",
            base_url="https://openrouter.ai/api/v1",
            timeout_seconds=30,
            effort="off",
            max_retries=3,
            backoff_base_seconds=0,
            client=None,
        )
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == "ok"


class TestOpenRouterErrorDetail:
    """The upstream diagnostic is an operator log line, never an error message.

    The adapter reads ``error.message`` (and OpenRouter's nested
    ``error.metadata.raw`` payload's own ``error.message``) on a 400 or 404
    so a context overflow is debuggable. That text is authored by a third
    party and routinely quotes the flagged span of the request: an overflow
    message carries the token arithmetic, a content-filter rejection carries
    the offending prose. Folding it into ``ProviderError``'s message pushes
    it into ``_base.run_with_retries``'s exhaustion error, from there into
    ``generation/worker.py``'s ``job.error``, and from there into the 200
    body ``api/generation.py`` returns to any authenticated guardian on the
    job, a path ``app.py``'s CWE-209 pruning never inspects. So the detail is
    logged and the raised message stays flat.

    Capture strategy mirrors tests/unit/test_cover_storage.py: the module
    logger is monkeypatched with an explicitly wrapped ``LogCapture`` chain,
    because ``openrouter._logger`` is bound at import under
    ``cache_logger_on_first_use=True`` and ignores a later reconfiguration.
    """

    # An upstream message shaped like the ones that leak: it quotes back a
    # span of the request. Deliberately distinctive so an absence assertion
    # cannot pass by coincidence.
    _LEAKY_DETAIL = "flagged span: the dragon ate PROMPT-CANARY-8412 whole"

    @pytest.fixture
    def openrouter_logs(self, monkeypatch: pytest.MonkeyPatch) -> LogCapture:
        """Capture ``providers.openrouter``'s structured logs deterministically."""
        cap = LogCapture()
        monkeypatch.setattr(
            openrouter_module,
            "_logger",
            structlog.wrap_logger(structlog.testing.ReturnLogger(), processors=[cap]),
        )
        return cap

    def _leaky_response(self, status: int) -> httpx.Response:
        """Return a failure body carrying the canary in both readable slots."""
        nested = json.dumps({"error": {"message": self._LEAKY_DETAIL}})
        return httpx.Response(
            status,
            json={
                "error": {
                    "message": self._LEAKY_DETAIL,
                    "code": status,
                    "metadata": {"raw": nested},
                }
            },
        )

    @pytest.mark.asyncio
    @pytest.mark.security
    @pytest.mark.parametrize("status", [400, 404])
    async def test_the_upstream_detail_never_reaches_the_raised_error(
        self, status: int, openrouter_logs: LogCapture
    ) -> None:
        """Neither readable slot of the upstream body lands in ``str(exc)``."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return self._leaky_response(status)

        provider = _openrouter(handler)
        with pytest.raises(ProviderError) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)

        raised = str(exc_info.value)
        assert self._LEAKY_DETAIL not in raised
        assert "PROMPT-CANARY-8412" not in raised
        assert raised == (
            f"openrouter returned leg-fatal HTTP {status} "
            "(invalid request or unavailable model)"
        )
        assert exc_info.value.leg_fatal is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 404])
    async def test_the_upstream_detail_is_logged_for_operators(
        self, status: int, openrouter_logs: LogCapture
    ) -> None:
        """Suppressing the message must not lose the diagnostic entirely."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return self._leaky_response(status)

        provider = _openrouter(handler)
        with pytest.raises(ProviderError):
            await provider.complete(system="s", prompt="u", max_tokens=100)

        assert [entry["event"] for entry in openrouter_logs.entries] == [
            "openrouter.leg_fatal_detail"
        ]
        entry = openrouter_logs.entries[0]
        assert entry["log_level"] == "warning"
        assert entry["status"] == status
        assert entry["model"] == "anthropic/claude-sonnet-4.6"
        assert entry["detail"] == self._LEAKY_DETAIL

    @pytest.mark.asyncio
    async def test_the_logged_detail_is_truncated_at_the_cap(
        self, openrouter_logs: LogCapture
    ) -> None:
        """A degenerate error body cannot balloon the log line.

        ``_ERROR_DETAIL_MAX_CHARS`` is the only bound on text an upstream
        controls entirely, so it is asserted rather than assumed.
        """
        cap = openrouter_module._ERROR_DETAIL_MAX_CHARS
        overlong = "x" * (cap * 4)

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": {"message": overlong}})

        provider = _openrouter(handler)
        with pytest.raises(ProviderError):
            await provider.complete(system="s", prompt="u", max_tokens=100)

        detail = openrouter_logs.entries[0]["detail"]
        assert detail == "x" * cap
        assert len(detail) == cap

    def test_a_plain_error_message_is_read(self) -> None:
        """The common shape: ``error.message`` with no nested raw payload."""
        response = httpx.Response(400, json={"error": {"message": "  bad request  "}})

        assert openrouter_module._error_detail(response) == "bad request"

    def test_the_nested_raw_message_wins_over_the_outer_one(self) -> None:
        """OpenRouter's own wrapper text is less useful than the upstream's."""
        nested = json.dumps({"error": {"message": "context length exceeded"}})
        response = httpx.Response(
            400,
            json={
                "error": {
                    "message": "Provider returned error",
                    "metadata": {"raw": nested},
                }
            },
        )

        assert openrouter_module._error_detail(response) == "context length exceeded"

    def test_a_non_json_body_yields_no_detail(self) -> None:
        """A body that is not JSON at all (an HTML error page, a proxy blurb)."""
        response = httpx.Response(400, text="<html>gateway said no</html>")

        assert openrouter_module._error_detail(response) == ""

    def test_a_non_dict_payload_yields_no_detail(self) -> None:
        """Valid JSON that is not an object has no ``error`` key to read."""
        response = httpx.Response(400, json=["nope"])

        assert openrouter_module._error_detail(response) == ""

    def test_a_non_dict_error_yields_no_detail(self) -> None:
        """``error`` as a bare string is the shape several backends emit."""
        response = httpx.Response(404, json={"error": "no such model"})

        assert openrouter_module._error_detail(response) == ""

    def test_a_blank_message_yields_no_detail(self) -> None:
        """Whitespace is not a diagnostic; it must not produce an empty log."""
        response = httpx.Response(400, json={"error": {"message": "   "}})

        assert openrouter_module._error_detail(response) == ""

    def test_a_raw_that_is_not_json_falls_back_to_the_outer_message(self) -> None:
        """``metadata.raw`` is a string field; upstreams do put prose in it."""
        response = httpx.Response(
            400,
            json={
                "error": {
                    "message": "Provider returned error",
                    "metadata": {"raw": "upstream exploded, not JSON"},
                }
            },
        )

        assert openrouter_module._error_detail(response) == "Provider returned error"

    @pytest.mark.parametrize(
        "raw",
        [
            json.dumps(["not", "an", "object"]),
            json.dumps({"error": "a string, not an object"}),
            json.dumps({"error": {"message": "   "}}),
            json.dumps({"error": {"message": 42}}),
        ],
    )
    def test_an_unusable_nested_payload_falls_back_to_the_outer_message(
        self, raw: str
    ) -> None:
        """Every non-string / non-dict / blank nested shape degrades gracefully."""
        response = httpx.Response(
            400,
            json={"error": {"message": "outer", "metadata": {"raw": raw}}},
        )

        assert openrouter_module._error_detail(response) == "outer"

    def test_a_non_string_raw_yields_the_outer_message(self) -> None:
        """``metadata.raw`` typed as an object (not a JSON string) is skipped."""
        response = httpx.Response(
            400,
            json={
                "error": {
                    "message": "outer",
                    "metadata": {"raw": {"error": {"message": "nested"}}},
                }
            },
        )

        assert openrouter_module._error_detail(response) == "outer"


class TestContentFilterStopCap:
    """The UW-C329 cap: its coupling to a message, and its boundaries.

    The cap keys on a substring of ``_empty_content_message``'s output,
    authored two functions away. Restructuring ``ProviderError`` to carry a
    structured ``finish_reason`` is out of scope here, so the coupling is
    pinned by test instead: a copy-editing pass over that message that drops
    the marker disables the cap silently, and must fail here first.
    """

    @staticmethod
    def _filter_stop_response() -> httpx.Response:
        """A 200 with no content and a ``content_filter`` finish reason."""
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": ""}, "finish_reason": "content_filter"}
                ]
            },
        )

    def test_the_cap_marker_is_what_the_empty_content_message_renders(self) -> None:
        """Copy-editing ``_empty_content_message`` must not disarm the cap."""
        rendered = OpenRouterProvider._empty_content_message("content_filter", None)

        assert openrouter_module._CONTENT_FILTER_MARKER in rendered

    def test_the_cap_marker_does_not_match_the_budget_message(self) -> None:
        """The other zero-content shape must not be counted as a filter stop."""
        rendered = OpenRouterProvider._empty_content_message("length", 4096)

        assert openrouter_module._CONTENT_FILTER_MARKER not in rendered

    @pytest.mark.asyncio
    async def test_a_single_retry_budget_exhausts_before_the_cap_engages(self) -> None:
        """With ``max_retries=1`` the retry driver ends the leg, not the cap.

        The boundary matters: the cap needs two stops, so on a one-attempt
        budget the failure must still be the ordinary transient exhaustion
        (``leg_fatal=False``, so the cascade keeps its options), not the
        cap's leg-fatal abort.
        """
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return self._filter_stop_response()

        provider = _openrouter(handler, max_retries=1)
        with pytest.raises(
            ProviderError,
            match=r"transient failure persisted after 1 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)

        assert exc_info.value.leg_fatal is False
        assert "re-anchor" not in str(exc_info.value)
        assert calls == 1

    @pytest.mark.asyncio
    async def test_an_already_leg_fatal_filter_error_is_not_re_wrapped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The ``not exc.leg_fatal`` guard: a fatal error propagates untouched.

        A leg-fatal error carrying the marker is already a decision to end
        the leg. Counting it would let the cap re-wrap and relabel a failure
        that some other rule already classified.
        """
        calls = 0

        async def _fake_attempt(
            _self: OpenRouterProvider,
            _url: str,
            _body: object,
            _headers: object,
        ) -> Completion:
            nonlocal calls
            calls += 1
            msg = "already fatal: finish_reason='content_filter' seen upstream"
            raise ProviderError(
                msg,
                provider="openrouter",
                model="anthropic/claude-sonnet-4.6",
                leg_fatal=True,
            )

        monkeypatch.setattr(OpenRouterProvider, "_attempt", _fake_attempt)

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_openrouter_ok_body("unused"))

        provider = _openrouter(handler, max_retries=3)
        with pytest.raises(ProviderError, match=r"^already fatal") as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)

        assert exc_info.value.leg_fatal is True
        assert "re-anchor" not in str(exc_info.value)
        assert calls == 1

    @pytest.mark.asyncio
    async def test_a_transient_then_filter_sequence_keeps_retrying(self) -> None:
        """A non-filter transient must not advance the filter counter.

        Sequence: 500, then one filter stop, then success. If the counter
        counted every transient the second call would end the leg and the
        third would never run.
        """
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(500, json={"error": "boom"})
            if calls == 2:
                return self._filter_stop_response()
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _openrouter(handler, max_retries=3)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)

        assert result.text == "ok"
        assert calls == 3


# ---------------------------------------------------------------------------
# ModalProvider
# ---------------------------------------------------------------------------


class TestModalProvider:
    """Modal adapter: success, error mapping, retry, optional proxy-key auth."""

    @pytest.mark.asyncio
    async def test_success_returns_content_verbatim(self) -> None:
        """A 200 response returns the model content verbatim (no fences to strip)."""
        raw = '{"id": "s_x", "title": "T"}'

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_openrouter_ok_body(raw))

        provider = _modal(handler)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == raw

    @pytest.mark.asyncio
    async def test_request_sends_model_and_max_tokens(self) -> None:
        """The request body carries model and max_tokens, plain system/user messages."""
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return httpx.Response(200, json=_openrouter_ok_body("{}"))

        provider = _modal(handler)
        await provider.complete(system="SYS", prompt="USR", max_tokens=4096)
        assert captured["model"] == "google/gemma-4-26b-a4b-it"
        assert captured["max_tokens"] == 4096
        assert captured["messages"] == [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "USR"},
        ]

    @pytest.mark.asyncio
    async def test_proxy_credentials_send_modal_key_and_secret_headers(self) -> None:
        """A configured proxy_key/proxy_secret pair sends the Modal-Key/Modal-Secret headers."""
        captured_headers: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured_headers.update(request.headers)
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _modal(
            handler, proxy_key="secret-token-id", proxy_secret="secret-token-value"
        )
        await provider.complete(system="s", prompt="u", max_tokens=100)
        assert captured_headers["modal-key"] == "secret-token-id"
        assert captured_headers["modal-secret"] == "secret-token-value"

    @pytest.mark.asyncio
    async def test_no_proxy_credentials_omits_auth_headers(self) -> None:
        """A None proxy_key/proxy_secret pair sends neither header at all."""
        captured_headers: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured_headers.update(request.headers)
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _modal(handler, proxy_key=None, proxy_secret=None)
        await provider.complete(system="s", prompt="u", max_tokens=100)
        assert "modal-key" not in captured_headers
        assert "modal-secret" not in captured_headers

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("proxy_key", "proxy_secret"),
        [
            pytest.param("only-the-key", None, id="key-only"),
            pytest.param(None, "only-the-secret", id="secret-only"),
        ],
    )
    async def test_partial_proxy_credentials_omits_auth_headers(
        self, proxy_key: str | None, proxy_secret: str | None
    ) -> None:
        """A half-set proxy credential pair sends neither header (ModalProvider's own
        fail-safe; the fail-loud ConfigurationError for this case belongs to
        build_modal_leg and is tested in test_worker.py, not here).
        """
        captured_headers: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured_headers.update(request.headers)
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _modal(handler, proxy_key=proxy_key, proxy_secret=proxy_secret)
        await provider.complete(system="s", prompt="u", max_tokens=100)
        assert "modal-key" not in captured_headers
        assert "modal-secret" not in captured_headers

    @pytest.mark.asyncio
    async def test_404_is_leg_fatal_without_retry(self) -> None:
        """An invalid/unavailable model (404) raises leg-fatal and does not retry."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(404, json={"error": "no such model"})

        provider = _modal(handler)
        with pytest.raises(
            ProviderError, match=r"modal returned leg-fatal HTTP 404"
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is True
        assert calls == 1

    @pytest.mark.asyncio
    async def test_401_is_leg_fatal(self) -> None:
        """An auth failure (401) raises leg-fatal."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "bad key"})

        provider = _modal(handler)
        with pytest.raises(
            ProviderError, match=r"modal returned leg-fatal HTTP 401"
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is True

    @pytest.mark.asyncio
    async def test_429_retries_then_succeeds(self) -> None:
        """A rate-limit (429) is transient: retry then succeed."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(429, json={"error": "slow down"})
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _modal(handler)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == "ok"
        assert calls == 2

    @pytest.mark.asyncio
    async def test_persistent_5xx_exhausts_to_transient_error(self) -> None:
        """A persistent 500 exhausts retries and raises a non-leg-fatal error."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500, json={"error": "boom"})

        provider = _modal(handler, max_retries=3)
        with pytest.raises(
            ProviderError, match=r"modal transient failure persisted after 3 attempts"
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False
        assert calls == 3

    @pytest.mark.asyncio
    async def test_connect_error_is_transient_and_retried(self) -> None:
        """A transport error (connect/timeout) is transient and retried."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls < 2:
                raise httpx.ConnectError("refused")
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _modal(handler)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == "ok"
        assert calls == 2

    @pytest.mark.asyncio
    async def test_strips_markdown_code_fence(self) -> None:
        """A model that wraps JSON in a fence is normalized to raw JSON."""
        fenced = '```json\n{"schema_version": "1.0"}\n```'

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_openrouter_ok_body(fenced))

        provider = _modal(handler)
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == '{"schema_version": "1.0"}'
        assert json.loads(result.text) == {"schema_version": "1.0"}

    def test_name_includes_model(self) -> None:
        """The leg name combines provider and model id."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        provider = _modal(handler, model="openai/gpt-oss-120b")
        assert provider.name == "modal:openai/gpt-oss-120b"


# ---------------------------------------------------------------------------
# ModalProvider: additional branch coverage
# ---------------------------------------------------------------------------


class TestModalProviderBranches:
    """Cover the remaining uncovered branches in the Modal adapter."""

    @pytest.mark.asyncio
    async def test_non_json_response_body_raises_transient(self) -> None:
        """A response body that is not valid JSON raises a non-leg-fatal ProviderError."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="not-json-at-all")

        provider = _modal(handler)
        with pytest.raises(
            ProviderError, match=r"modal transient failure persisted after 3 attempts"
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_dig_content_non_dict_payload_raises_via_empty_content(self) -> None:
        """A JSON list response body triggers the 'no content' ProviderError path."""

        def handler(_request: httpx.Request) -> httpx.Response:
            # A JSON array is valid JSON but fails as_str_map(payload) -> None.
            return httpx.Response(200, json=[1, 2, 3])

        provider = _modal(handler)
        with pytest.raises(
            ProviderError, match=r"modal transient failure persisted after 3 attempts"
        ) as exc_info:
            await provider.complete(system="s", prompt="u", max_tokens=100)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_attempt_without_injected_client_creates_own_async_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No client injected: the adapter opens and closes its own httpx.AsyncClient."""
        real_async_client = httpx.AsyncClient

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_openrouter_ok_body("ok"))

        def _fake_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", _fake_client)
        provider = ModalProvider(
            base_url="https://example--cyo-standard.modal.run/v1",
            model="google/gemma-4-26b-a4b-it",
            proxy_key="test-key-id",
            proxy_secret="test-key-secret",
            timeout_seconds=30,
            max_retries=3,
            backoff_base_seconds=0,
            client=None,
        )
        result = await provider.complete(system="s", prompt="u", max_tokens=100)
        assert result.text == "ok"


class TestDigFlatReasoningTokens:
    """Direct unit tests for ``dig_flat_reasoning_tokens`` (``_base.py``).

    Mirrors the None-vs-zero discipline the existing (indirect)
    ``dig_reasoning_tokens`` coverage in ``test_openrouter_provider_pin.py``
    expresses: an absent block must read as unknown (``None``), never as a
    reported zero.
    """

    def test_absent_block_returns_none_not_zero(self) -> None:
        """No ``reasoning_tokens`` key on ``usage`` reads as unknown, not free."""
        assert dig_flat_reasoning_tokens({"usage": {"prompt_tokens": 10}}) is None

    def test_present_flat_value_is_returned(self) -> None:
        """A flat ``usage.reasoning_tokens`` value is read straight through."""
        assert dig_flat_reasoning_tokens({"usage": {"reasoning_tokens": 7}}) == 7


# ---------------------------------------------------------------------------
# AnthropicProvider (direct Anthropic Messages API, WS-C PR1)
# ---------------------------------------------------------------------------


class TestAnthropicProvider:
    """Unit tests for the direct-Anthropic adapter (WS-C PR1)."""

    def _provider(
        self, handler: Callable[[httpx.Request], httpx.Response]
    ) -> AnthropicProvider:
        return AnthropicProvider(
            api_key="test-key",
            model="claude-sonnet-4-6",
            base_url="https://api.anthropic.com",
            timeout_seconds=5,
            backoff_base_seconds=0,
            client=_anthropic_client(handler),
        )

    @pytest.mark.asyncio
    async def test_success_returns_content(self) -> None:
        """A 200 response returns the text content, stripped of any code fence."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return _anthropic_ok("```json\n{}\n```")

        provider = self._provider(handler)
        result = await provider.complete(system="s", prompt="p", max_tokens=100)
        assert result.text == "{}"

    @pytest.mark.asyncio
    async def test_name_and_model_properties(self) -> None:
        """name and model both reflect the configured model id."""
        provider = self._provider(lambda _r: _anthropic_ok("x"))
        assert provider.name == "anthropic:claude-sonnet-4-6"
        assert provider.model == "claude-sonnet-4-6"

    @pytest.mark.asyncio
    async def test_transient_429_retries_then_succeeds(self) -> None:
        """A 429 retries against the same model and succeeds on the next attempt."""
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(
                    429, json=_anthropic_error_body("rate_limit_error", "slow down")
                )
            return _anthropic_ok("ok")

        provider = self._provider(handler)
        result = await provider.complete(system="s", prompt="p", max_tokens=10)
        assert result.text == "ok"
        assert calls["n"] == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [408, 409])
    async def test_transient_408_409_are_retryable_not_leg_fatal(
        self, status: int
    ) -> None:
        """408 (request timeout) and 409 (conflict/lock timeout) are transient.

        Regression: these were briefly miscategorized as leg-fatal, which would
        permanently kill the Anthropic leg on a recoverable failure. The
        Anthropic SDK's own _should_retry retries both, and the sibling
        OpenRouterProvider classes them transient; this asserts a persistent
        408/409 exhausts retries into a RETRYABLE (leg_fatal=False) ProviderError.
        """

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                status, json=_anthropic_error_body("api_error", "retry me")
            )

        provider = AnthropicProvider(
            api_key="test-key",
            model="claude-sonnet-4-6",
            base_url="https://api.anthropic.com",
            timeout_seconds=5,
            max_retries=1,
            backoff_base_seconds=0,
            client=_anthropic_client(handler),
        )
        with pytest.raises(
            ProviderError,
            match=r"anthropic transient failure persisted after 1 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_leg_fatal_401_raises_immediately(self) -> None:
        """A 401 (authentication_error) raises ProviderError(leg_fatal=True) with no retry."""
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(
                401, json=_anthropic_error_body("authentication_error", "bad key")
            )

        provider = self._provider(handler)
        with pytest.raises(
            ProviderError, match=r"anthropic returned leg-fatal HTTP 401"
        ) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is True
        assert calls["n"] == 1

    @pytest.mark.asyncio
    async def test_leg_fatal_404_raises_immediately(self) -> None:
        """A 404 (not_found_error, e.g. unknown model) is leg-fatal."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                404, json=_anthropic_error_body("not_found_error", "unknown model")
            )

        provider = self._provider(handler)
        with pytest.raises(
            ProviderError, match=r"anthropic returned leg-fatal HTTP 404"
        ) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is True

    @pytest.mark.asyncio
    async def test_connection_error_is_transient(self) -> None:
        """A transport-level connection failure is transient, not leg-fatal."""

        def handler(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        provider = AnthropicProvider(
            api_key="test-key",
            model="claude-sonnet-4-6",
            base_url="https://api.anthropic.com",
            timeout_seconds=5,
            max_retries=1,
            backoff_base_seconds=0,
            client=_anthropic_client(handler),
        )
        with pytest.raises(
            ProviderError,
            match=r"anthropic transient failure persisted after 1 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_empty_content_is_transient(self) -> None:
        """A 200 with no text content block is treated as a retryable malformed success."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return _sse(_anthropic_events(None))

        provider = AnthropicProvider(
            api_key="test-key",
            model="claude-sonnet-4-6",
            base_url="https://api.anthropic.com",
            timeout_seconds=5,
            max_retries=1,
            backoff_base_seconds=0,
            client=_anthropic_client(handler),
        )
        with pytest.raises(
            ProviderError,
            match=r"anthropic transient failure persisted after 1 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [500, 503, 529])
    async def test_transient_5xx_and_529_retry_then_succeed(self, status: int) -> None:
        """5xx and the 529 overloaded signal are transient via the >= 500 branch.

        _TRANSIENT_STATUS does not enumerate 529 (or any 5xx); they rely on the
        ``status >= 500`` check in _raise_for_status. This asserts that path:
        one 5xx/529 then a 200 retries against the same model and succeeds.
        """
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(
                    status, json=_anthropic_error_body("api_error", "overloaded")
                )
            return _anthropic_ok("ok")

        provider = self._provider(handler)
        result = await provider.complete(system="s", prompt="p", max_tokens=10)
        assert result.text == "ok"
        assert calls["n"] == 2

    @pytest.mark.asyncio
    async def test_null_content_is_transient(self) -> None:
        """A 200 with content=null is a retryable malformed success, not a raw escape.

        The SDK's Message model is permissive (all fields optional), so a
        malformed success body does NOT raise APIResponseValidationError; it
        builds a Message whose `content` is None. Without a guard,
        _extract_content iterates None and raises a raw TypeError that escapes
        run_with_retries (which catches only ProviderError). This asserts the
        null-content case maps to a retryable ProviderError instead of raising
        a raw TypeError: leg_fatal is False.
        """

        def handler(_request: httpx.Request) -> httpx.Response:
            events = _anthropic_events(None)
            cast("dict[str, object]", events[0]["message"])["content"] = None
            return _sse(events)

        provider = AnthropicProvider(
            api_key="test-key",
            model="claude-sonnet-4-6",
            base_url="https://api.anthropic.com",
            timeout_seconds=5,
            max_retries=1,
            backoff_base_seconds=0,
            client=_anthropic_client(handler),
        )
        with pytest.raises(
            ProviderError,
            match=r"anthropic transient failure persisted after 1 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_response_validation_error_is_transient(self) -> None:
        """APIResponseValidationError maps to a retryable ProviderError.

        It is a direct APIError subclass (NOT an APIStatusError), raised when a
        2xx response fails the SDK's strict checks (e.g. a non-JSON body from a
        proxy) before the Message is built, so the content=None guard never
        applies. Without a dedicated except clause it would escape
        run_with_retries (ProviderError-only) as a raw SDK exception. This pins
        it to a transient ProviderError: leg_fatal is False.

        The SDK client is built with strict response validation so a 2xx
        text/html body from the MockTransport raises the real
        APIResponseValidationError inside the SDK, exercising the same request
        path as every other test in this file (no method monkeypatching).
        """

        def handler(_request: httpx.Request) -> httpx.Response:
            # A misbehaving proxy answering 200 with an HTML error page.
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text="<html>proxy interposed</html>",
            )

        strict_client = anthropic_sdk.AsyncAnthropic(
            api_key="test-key",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            _strict_response_validation=True,
        )
        provider = AnthropicProvider(
            api_key="test-key",
            model="claude-sonnet-4-6",
            base_url="https://api.anthropic.com",
            timeout_seconds=5,
            max_retries=1,
            backoff_base_seconds=0,
            client=strict_client,
        )
        with pytest.raises(
            ProviderError,
            match=r"anthropic transient failure persisted after 1 attempts",
        ) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is False


class TestAnthropicStreaming:
    """What the direct adapter sends, and how it reads the way an answer ends."""

    def _provider(
        self,
        handler: Callable[[httpx.Request], httpx.Response],
        *,
        model: str = "claude-opus-5-6",
        effort: Literal["low", "medium", "high"] | None = None,
        max_retries: int = 1,
        timeout_seconds: int = 5,
    ) -> AnthropicProvider:
        return AnthropicProvider(
            api_key="test-key",
            model=model,
            base_url="https://api.anthropic.com",
            timeout_seconds=timeout_seconds,
            effort=effort,
            max_retries=max_retries,
            backoff_base_seconds=0,
            client=_anthropic_client(handler),
        )

    async def _sent(self, **kwargs: object) -> dict[str, object]:
        """Run one call and return the JSON body the adapter put on the wire."""
        seen: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return _anthropic_ok("ok")

        provider = self._provider(handler, **kwargs)  # type: ignore[arg-type]
        await provider.complete(system="s", prompt="p", max_tokens=10)
        return seen[0]

    @pytest.mark.asyncio
    async def test_the_request_is_streamed(self) -> None:
        """A long plan is one completion; an idle connection would be dropped."""
        assert (await self._sent())["stream"] is True

    @pytest.mark.asyncio
    async def test_effort_is_sent_where_the_api_reads_it(self) -> None:
        """Effort lives inside output_config, not at the top level."""
        body = await self._sent(effort="low")
        assert body["output_config"] == {"effort": "low"}

    @pytest.mark.asyncio
    async def test_no_effort_leaves_the_model_on_its_default(self) -> None:
        """An unset effort is absent from the request, not sent as null."""
        assert "output_config" not in await self._sent()

    @pytest.mark.asyncio
    async def test_effort_is_not_sent_to_a_model_that_rejects_it(self) -> None:
        """The older small model answers 400 to the parameter, so it is dropped."""
        body = await self._sent(model="claude-haiku-4-5", effort="low")
        assert "output_config" not in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model", "asked", "sent"),
        [
            ("claude-opus-5-6", 4_096, 20_096),
            ("claude-opus-5-6", 200_000, 200_000),
            ("claude-haiku-4-5", 4_096, 4_096),
        ],
    )
    async def test_a_model_that_thinks_is_given_room_to(
        self, model: str, asked: int, sent: int
    ) -> None:
        """Hidden reasoning counts against the limit a caller set for its text."""
        seen: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content)["max_tokens"])
            return _anthropic_ok("ok")

        provider = self._provider(handler, model=model)
        await provider.complete(system="s", prompt="p", max_tokens=asked)

        assert seen == [sent]

    @pytest.mark.asyncio
    async def test_a_cut_off_answer_reports_length(self) -> None:
        """Truncation arrives under the same spelling as every other adapter."""
        provider = self._provider(
            lambda _r: _sse(_anthropic_events('{"a": ', stop_reason="max_tokens"))
        )
        result = await provider.complete(system="s", prompt="p", max_tokens=10)
        assert result.finish_reason == "length"

    @pytest.mark.asyncio
    async def test_a_cap_spent_on_thinking_is_leg_fatal(self) -> None:
        """No text at the cap repeats identically, so it is not retried."""
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return _sse(_anthropic_events(None, stop_reason="max_tokens"))

        provider = self._provider(handler, max_retries=3)
        with pytest.raises(ProviderError, match="output limit") as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is True
        assert calls["n"] == 1

    @pytest.mark.asyncio
    async def test_a_refusal_is_leg_fatal_even_with_partial_text(self) -> None:
        """A declined answer is never handed on as if it were the whole story."""
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return _sse(_anthropic_events("Once upon", stop_reason="refusal"))

        provider = self._provider(handler, max_retries=3)
        with pytest.raises(ProviderError, match="declined") as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is True
        assert calls["n"] == 1

    @pytest.mark.asyncio
    async def test_a_stream_that_ends_without_a_stop_reason_is_transient(self) -> None:
        """Half an answer with no ending is a dropped call, so it is retried."""
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return _sse(_anthropic_events("half a", stop_reason=None))
            return _anthropic_ok("whole")

        provider = self._provider(handler, max_retries=2)
        result = await provider.complete(system="s", prompt="p", max_tokens=10)
        assert result.text == "whole"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kind", "fatal"),
        [
            ("overloaded_error", False),
            ("api_error", False),
            ("something_new", False),
            ("invalid_request_error", True),
            ("permission_error", True),
        ],
    )
    async def test_an_error_inside_an_open_stream_is_judged_by_its_type(
        self, kind: str, *, fatal: bool
    ) -> None:
        """The HTTP status is already 200, so the error's own type decides."""
        events = [
            *_anthropic_events("Once", stop_reason=None),
            _anthropic_error_body(kind, "vendor words that must not be echoed"),
        ]
        provider = self._provider(lambda _r: _sse(events))
        with pytest.raises(ProviderError) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is fatal
        assert "vendor words" not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_a_connection_dropped_mid_stream_is_transient(self) -> None:
        """A raw transport error mid-answer stays inside the retry contract."""

        class _Dropped(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b'event: ping\ndata: {"type": "ping"}\n\n'
                msg = "peer closed connection"
                raise httpx.RemoteProtocolError(msg)

        provider = self._provider(
            lambda _r: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=_Dropped()
            )
        )
        with pytest.raises(ProviderError) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_a_success_that_is_not_an_event_stream_is_transient(self) -> None:
        """A proxy's page answering 200 is retried, not read as an answer."""
        provider = self._provider(
            lambda _r: httpx.Response(
                200, headers={"content-type": "text/html"}, text="<html>hi</html>"
            )
        )
        with pytest.raises(ProviderError) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is False

    @pytest.mark.asyncio
    async def test_a_stream_that_never_finishes_is_cut_off_at_the_deadline(
        self,
    ) -> None:
        """Keep-alives defeat a per-chunk timeout; the overall deadline does not."""

        class _Endless(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                while True:
                    yield b'event: ping\ndata: {"type": "ping"}\n\n'
                    await asyncio.sleep(0.01)

        provider = self._provider(
            lambda _r: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=_Endless()
            ),
            timeout_seconds=1,
        )
        started = time.monotonic()
        with pytest.raises(ProviderError) as exc_info:
            await provider.complete(system="s", prompt="p", max_tokens=10)
        assert exc_info.value.leg_fatal is False
        assert time.monotonic() - started < 4


# ---------------------------------------------------------------------------
# build_anthropic_leg (fail-fast credential check, WS-C PR1)
# ---------------------------------------------------------------------------


class TestBuildAnthropicLeg:
    """build_anthropic_leg's fail-fast-by-name credential check.

    This builder is standalone in Task 7: it is not yet wired into
    build_provider's dispatch (that is Task 8), so it is exercised directly.
    """

    def test_missing_key_raises_configuration_error_by_name(self) -> None:
        """A missing ANTHROPIC_API_KEY raises ConfigurationError naming the key."""
        settings = Settings(generation_provider="anthropic", anthropic_api_key=None)
        with pytest.raises(
            ConfigurationError, match=r"ANTHROPIC_API_KEY is not set"
        ) as exc_info:
            build_anthropic_leg(settings, settings.anthropic_model)
        assert "ANTHROPIC_API_KEY" in str(exc_info.value)

    def test_missing_key_error_never_contains_a_key_value(self) -> None:
        """The fail-fast error names the key only, never a credential value."""
        settings = Settings(generation_provider="anthropic", anthropic_api_key=None)
        with pytest.raises(
            ConfigurationError, match=r"ANTHROPIC_API_KEY is not set"
        ) as exc_info:
            build_anthropic_leg(settings, settings.anthropic_model)
        assert "Bearer" not in str(exc_info.value)

    def test_with_key_builds_anthropic_provider(self) -> None:
        """A configured key builds a live AnthropicProvider for the given model."""
        settings = Settings(
            generation_provider="anthropic", anthropic_api_key="test-key"
        )
        provider = build_anthropic_leg(settings, "claude-sonnet-4-6")
        assert isinstance(provider, AnthropicProvider)
        assert provider.model == "claude-sonnet-4-6"

    @pytest.mark.asyncio
    async def test_anthropic_key_value_not_leaked_in_error(self) -> None:
        """Even with the API key set to a real (sentinel) value, a ProviderError
        raised on a failing request never echoes the key's value in its message
        or repr. Carried forward from Task 6's config #VERIFY marker: presence
        is checked by name in the fail-fast tests above, this test guards the
        VALUE never leaking once a key is actually configured and used to build
        a live client.

        Uses the same MockTransport handler pattern as the rest of this file:
        the sentinel key is wired through a real AsyncAnthropic client, the
        captured X-Api-Key header proves the key was genuinely in play on the
        failing request, and the resulting 401 ProviderError must not echo it.
        """
        sentinel_key = "sk-ant-sentinel-do-not-leak-9f3c2b7a"
        settings = Settings(
            generation_provider="anthropic", anthropic_api_key=sentinel_key
        )
        provider = build_anthropic_leg(settings, settings.anthropic_model)
        assert isinstance(provider, AnthropicProvider)

        captured: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["x-api-key"] = request.headers.get("x-api-key", "")
            return httpx.Response(
                401, json=_anthropic_error_body("authentication_error", "bad key")
            )

        mocked_provider = AnthropicProvider(
            api_key=sentinel_key,
            model=settings.anthropic_model,
            base_url="https://api.anthropic.com",
            timeout_seconds=5,
            backoff_base_seconds=0,
            client=anthropic_sdk.AsyncAnthropic(
                api_key=sentinel_key,
                max_retries=0,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            ),
        )

        with pytest.raises(
            ProviderError, match=r"anthropic returned leg-fatal HTTP 401"
        ) as exc_info:
            await mocked_provider.complete(system="s", prompt="p", max_tokens=10)

        # The sentinel really was sent on the failing request...
        assert captured["x-api-key"] == sentinel_key
        # ...and never surfaces in the raised error.
        assert sentinel_key not in str(exc_info.value)
        assert sentinel_key not in repr(exc_info.value)


# ---------------------------------------------------------------------------
# Token-usage capture (cost instrumentation)
# ---------------------------------------------------------------------------


class TestUsageCapture:
    """Every adapter reports what its successful call consumed, or says unknown.

    These pin the boundary the cost aggregation is built on: a backend that
    reports counts must have them carried through untouched, and a backend that
    reports nothing (or nonsense) must yield ``None``, never ``0``. A ``0``
    would make an un-instrumented or malformed call look free and let a total
    derived from it read as complete.
    """

    @pytest.mark.asyncio
    async def test_openrouter_reports_counts_and_own_attribution(self) -> None:
        """OpenRouter's OpenAI-shaped usage block reaches the Completion intact."""

        def handler(request: httpx.Request) -> httpx.Response:
            _ = request
            return httpx.Response(200, json=_openrouter_ok_body("hello"))

        result = await _openrouter(handler).complete(
            system="s", prompt="p", max_tokens=10
        )

        assert result.usage.input_tokens == 12
        assert result.usage.output_tokens == 8
        assert result.usage.provider == "openrouter"
        assert result.usage.model == "anthropic/claude-sonnet-4.6"
        assert result.usage.is_known is True

    @pytest.mark.asyncio
    async def test_openrouter_missing_usage_block_reports_unknown(self) -> None:
        """A 200 with no usage block is unknown, not free.

        Some OpenRouter-compatible gateways omit usage entirely. The call still
        happened and still cost money, so it must be counted as unknown rather
        than contributing zero tokens to a total that then reads as complete.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            _ = request
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "hi"}}]},
            )

        result = await _openrouter(handler).complete(
            system="s", prompt="p", max_tokens=10
        )

        assert result.text == "hi"
        assert result.usage.input_tokens is None
        assert result.usage.output_tokens is None
        assert result.usage.is_known is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "usage_block",
        [
            {"prompt_tokens": "12", "completion_tokens": 8},
            {"prompt_tokens": None, "completion_tokens": None},
            {"prompt_tokens": -1, "completion_tokens": 8},
            "not-an-object",
        ],
    )
    async def test_openrouter_malformed_usage_reports_unknown(
        self, usage_block: object
    ) -> None:
        """A usage block of the wrong shape never becomes a number in a total.

        The body is attacker-adjacent third-party data: a stringified count, a
        null, a negative, or a scalar where an object belongs must all degrade
        to unknown rather than raising or, worse, being summed.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            _ = request
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": "hi"}}],
                    "usage": usage_block,
                },
            )

        result = await _openrouter(handler).complete(
            system="s", prompt="p", max_tokens=10
        )

        assert result.text == "hi"
        assert result.usage.input_tokens is None
        assert result.usage.is_known is False

    @pytest.mark.asyncio
    async def test_modal_reports_counts_under_its_own_name(self) -> None:
        """Modal shares OpenRouter's wire shape but must not borrow its label."""

        def handler(request: httpx.Request) -> httpx.Response:
            _ = request
            return httpx.Response(200, json=_openrouter_ok_body("hello"))

        result = await _modal(handler).complete(system="s", prompt="p", max_tokens=10)

        assert result.usage.input_tokens == 12
        assert result.usage.output_tokens == 8
        assert result.usage.provider == "modal"
        assert result.usage.model == "google/gemma-4-26b-a4b-it"

    @pytest.mark.asyncio
    async def test_anthropic_reports_counts_from_the_sdk_usage_model(self) -> None:
        """The SDK's typed Usage is read through the same coercion as raw JSON."""

        def handler(request: httpx.Request) -> httpx.Response:
            _ = request
            return _anthropic_ok("hello")

        provider = AnthropicProvider(
            api_key="test-key",
            model="claude-sonnet-4-6",
            base_url="https://api.anthropic.com",
            timeout_seconds=5,
            backoff_base_seconds=0,
            client=_anthropic_client(handler),
        )

        result = await provider.complete(system="s", prompt="p", max_tokens=10)

        assert result.usage.input_tokens == 10
        assert result.usage.output_tokens == 5
        assert result.usage.provider == "anthropic"
        assert result.usage.model == "claude-sonnet-4-6"

    @pytest.mark.asyncio
    async def test_missing_usage_block_reports_unknown_tokens(self) -> None:
        """An answer whose usage block is absent yields unknown, not a crash.

        This is the #VERIFY for AnthropicProvider._extract_usage. The SDK builds
        Message by lenient construction, so ``usage`` is declared non-optional
        but can be absent at runtime; reading it without a live isinstance guard
        would either raise inside the adapter or coerce junk into a spend
        figure.
        """
        provider = AnthropicProvider(
            api_key="test-key",
            model="claude-sonnet-4-6",
            base_url="https://api.anthropic.com",
            timeout_seconds=5,
        )
        message = anthropic_sdk.types.Message.model_construct(content=[], usage=None)

        assert provider._extract_usage(message) == (None, None)

    @pytest.mark.asyncio
    async def test_anthropic_non_integer_counts_report_unknown(self) -> None:
        """A stringified count from a proxy degrades to unknown, never to a sum."""
        provider = AnthropicProvider(
            api_key="test-key",
            model="claude-sonnet-4-6",
            base_url="https://api.anthropic.com",
            timeout_seconds=5,
        )
        reported = anthropic_sdk.types.Usage.model_construct(
            input_tokens="10", output_tokens=None
        )
        message = anthropic_sdk.types.Message.model_construct(
            content=[], usage=reported
        )

        assert provider._extract_usage(message) == (None, None)

    @pytest.mark.asyncio
    async def test_cascade_attributes_usage_to_the_leg_that_answered(self) -> None:
        """A failed leg contributes nothing; the winner keeps its own name.

        The whole point of per-leg attribution is that the price map is keyed on
        (provider, model). Relabelling a winning leg "fallback" would make its
        tokens unpriceable, and attributing them to the first leg tried would
        price them against the wrong model.
        """
        first = _StubLeg("alpha", [ProviderError("boom", provider="alpha")])
        second = _StubLeg("beta", ["ok"])

        result = await FallbackProvider([first, second]).complete(
            system="s", prompt="p", max_tokens=10
        )

        assert result.text == "ok"
        assert result.usage.provider == "beta"
        assert result.usage.model == "beta-model"

    @pytest.mark.asyncio
    async def test_duration_covers_only_the_successful_attempt(self) -> None:
        """Retried transient attempts are not billed, so they are not timed.

        A 429 costs nothing, so folding a retried attempt's wall-clock into the
        record would inflate the only cost signal that is always known. The slow
        first attempt below would push the duration past its own sleep if the
        measurement spanned the retry loop.
        """
        slow_attempt_seconds = 0.15
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            _ = request
            attempts["n"] += 1
            if attempts["n"] == 1:
                time.sleep(slow_attempt_seconds)
                return httpx.Response(429, json={"error": {"message": "slow down"}})
            return httpx.Response(200, json=_openrouter_ok_body("hello"))

        result = await _openrouter(handler).complete(
            system="s", prompt="p", max_tokens=10
        )

        assert attempts["n"] == 2
        assert result.usage.duration_ms < slow_attempt_seconds * 1000

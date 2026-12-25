"""Direct-Anthropic generation provider adapter (WS-C PR1).

Calls the Anthropic Messages API directly via the official ``anthropic`` SDK
and returns the model text. The response is STREAMED and reassembled by the SDK:
a plan or a batch of prose is a long completion, current models always spend
some of it on hidden reasoning, and an idle non-streaming connection is what
gets dropped by a proxy in the meantime. Mirrors OpenRouterProvider's Layer-1 contract:
retries TRANSIENT failures (connection error, timeout, HTTP 408, HTTP 409,
HTTP 425, HTTP 429, HTTP 529 overloaded, HTTP 5xx) against the same model
with exponential backoff, and maps leg-fatal failures (invalid request,
authentication, permission, not found, and any other non-retryable 4xx) to
:class:`~cyo_adventure.core.exceptions.ProviderError` immediately.

This adapter owns Layer-1 retries exclusively: the internal ``AsyncAnthropic``
client is always constructed with ``max_retries=0`` so the SDK's own built-in
retry loop never runs underneath ``run_with_retries``, which would otherwise
double the backoff with different semantics.
"""

from __future__ import annotations

import asyncio
import time
from typing import Final, Literal, NoReturn, cast

import anthropic
import httpx

from cyo_adventure.core.exceptions import ProviderError
from cyo_adventure.generation.providers._base import (
    DEFAULT_BACKOFF_BASE_SECONDS,
    DEFAULT_MAX_RETRIES,
    as_str_map,
    elapsed_ms,
    run_with_retries,
    strip_code_fences,
)
from cyo_adventure.generation.skeleton import resolve_output_cap
from cyo_adventure.generation.usage import Completion, TokenUsage, coerce_token_count

# Anthropic status codes worth retrying against the same model. Matches the
# sibling OpenRouterProvider's transient set exactly (openrouter.py) and the
# Anthropic SDK's own _should_retry, which retries request-timeout (408),
# conflict/lock-timeout (409), too-early (425), and rate-limit (429). The
# overloaded signal (529) is a 5xx and stays transient via the >= 500 check in
# _raise_for_status, so it does not need enumerating here.
_TRANSIENT_STATUS: Final[frozenset[int]] = frozenset({408, 409, 425, 429})

# Error types that describe the REQUEST or the account rather than the moment.
# Only consulted for an error that arrives inside an already-open stream: the
# HTTP status is 200 by then, so the status alone cannot separate "overloaded,
# try again" from "this key may not use this model". Anything not named here is
# treated as transient, because a mid-stream error of an unknown type is far
# more likely to be the moment than the request (which was accepted).
_FATAL_STREAM_ERRORS: Final[frozenset[str]] = frozenset(
    {
        "authentication_error",
        "billing_error",
        "invalid_request_error",
        "not_found_error",
        "permission_error",
        "request_too_large",
    }
)

# How hard the model thinks before and while it writes. ``None`` on the adapter
# sends no parameter at all, which leaves the model on its own default.
AnthropicEffort = Literal["low", "medium", "high", "xhigh", "max"]

# Model families the API rejects the effort parameter for with a 400. Matched as
# prefixes so a dated snapshot of the same family is covered.
# #ASSUME: external-resources: transcribed from the vendor's effort docs, which
# can change; a model added to a vendor's no-effort list and not to this one
# fails its first call with a leg-fatal 400 rather than misbehaving quietly.
# #VERIFY: test_effort_is_not_sent_to_a_model_that_rejects_it.
_NO_EFFORT_MODEL_PREFIXES: Final[tuple[str, ...]] = (
    "claude-haiku-4",
    "claude-sonnet-4-5",
)

# Tokens added to a caller's limit for a model that thinks. The API counts hidden
# reasoning against ``max_tokens``, while callers size their limit for the text
# they want back: a limit of 4,096 for a page of JSON can be gone before the first
# word of it. Reasoning of up to 8,192 tokens has been measured on prompts of this
# size (moderation/stages.py). A limit is not a charge, so a generous one is free.
_THINKING_ALLOWANCE: Final[int] = 16_000

# The two stop reasons that mean "cut off at a limit". Reported to callers as
# ``finish_reason="length"``, the spelling every other adapter's truncation
# arrives under, so no caller has to know which vendor answered.
_TRUNCATED_STOPS: Final[frozenset[str]] = frozenset(
    {"max_tokens", "model_context_window_exceeded"}
)


class AnthropicProvider:
    """A ``GenerationProvider`` that calls the Anthropic Messages API directly.

    Satisfies the ``GenerationProvider`` protocol structurally.

    Args:
        api_key: Anthropic API key (Bearer credential). Never logged.
        model: Anthropic model id (e.g. ``"claude-sonnet-4-6"``).
        base_url: Anthropic API base url.
        timeout_seconds: Per-attempt wall-clock timeout for one API call,
            covering the whole stream and not only the wait for its first byte.
        effort: How hard the model should think, or ``None`` to leave the
            model on its own default. Dropped for a model that rejects it.
        max_retries: Number of attempts for transient failures (default 3).
        backoff_base_seconds: Base for exponential backoff between transient
            retries. Set to ``0`` in tests to avoid real sleeping.
        client: Optional injected ``AsyncAnthropic`` (for tests, via its own
            ``http_client=`` parameter). When ``None`` a client is constructed
            from ``api_key``/``base_url``/``timeout_seconds`` with the SDK's
            own retries disabled.
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str,
        timeout_seconds: int,
        effort: AnthropicEffort | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
        client: anthropic.AsyncAnthropic | None = None,
    ) -> None:
        self._model: Final[str] = model
        self._timeout_seconds: Final[int] = timeout_seconds
        self._effort: Final[AnthropicEffort | None] = (
            None if model.startswith(_NO_EFFORT_MODEL_PREFIXES) else effort
        )
        self._thinks: Final[bool] = not model.startswith(_NO_EFFORT_MODEL_PREFIXES)
        self._max_retries: Final[int] = max_retries
        self._backoff_base_seconds: Final[float] = backoff_base_seconds
        self._client: Final[anthropic.AsyncAnthropic] = (
            client
            or anthropic.AsyncAnthropic(
                api_key=api_key,
                base_url=base_url,
                timeout=timeout_seconds,
                max_retries=0,
            )
        )

    @property
    def name(self) -> str:
        """Return the leg label used in logs and the worker provider record."""
        return f"anthropic:{self._model}"

    @property
    def model(self) -> str:
        """Return the model id this leg targets."""
        return self._model

    async def complete(
        self, *, system: str, prompt: str, max_tokens: int
    ) -> Completion:
        """Return the model completion for a system+user prompt pair.

        Args:
            system: System-role instructions.
            prompt: User-role prompt content.
            max_tokens: Upper bound on the length of the text in tokens. A model
                that thinks gets an allowance for it on top.

        Returns:
            The completion text with any wrapping markdown code fence stripped,
            plus the token usage the API reported for the successful attempt.

        Raises:
            ProviderError: On a leg-fatal failure (mapped immediately) or after
                exhausting transient retries.
        """
        # #CRITICAL: external-resources: this performs network I/O to a
        # third-party LLM endpoint. Every attempt is bounded by
        # timeout_seconds; transient failures are retried with exponential
        # backoff up to max_retries; leg-fatal failures raise immediately.
        # #VERIFY: tests assert transient (429/connection-error) -> retry,
        # 401/404 -> leg_fatal ProviderError, and exhausted transient ->
        # ProviderError(leg_fatal=False).
        limit = self._limit_for(max_tokens)
        return await run_with_retries(
            lambda: self._attempt(system, prompt, limit),
            provider="anthropic",
            model=self._model,
            max_retries=self._max_retries,
            backoff_base_seconds=self._backoff_base_seconds,
        )

    def _limit_for(self, max_tokens: int) -> int:
        """Return the output limit to send for the text a caller wants.

        Args:
            max_tokens: The caller's limit on the text.

        Returns:
            int: The limit including room to think, never above what the model
            takes. A caller that already asks for more is left alone.
        """
        if not self._thinks:
            return max_tokens
        ceiling = resolve_output_cap(self._model)
        return max(max_tokens, min(max_tokens + _THINKING_ALLOWANCE, ceiling))

    async def _attempt(self, system: str, prompt: str, max_tokens: int) -> Completion:
        """Perform one Messages API call and map the outcome to text or ProviderError.

        Args:
            system: System-role instructions.
            prompt: User-role prompt content.
            max_tokens: Upper bound on response length in tokens.

        Returns:
            The model completion text and its reported token usage on success.

        Raises:
            ProviderError: Transient (``leg_fatal=False``) on connection
                error/timeout/HTTP 408/409/425/429/529/5xx; leg-fatal
                (``leg_fatal=True``) on any other 4xx.
        """
        started = time.monotonic()
        # #CRITICAL: timing: the client's own timeout bounds the gap between two
        # chunks, and a live stream sends keep-alives, so on its own it never
        # fires on a call that is merely endless. The outer deadline is what
        # bounds the attempt, and it is what stops one call from eating the
        # whole job timeout.
        # #VERIFY: test_a_stream_that_never_finishes_is_cut_off_at_the_deadline.
        try:
            async with (
                asyncio.timeout(self._timeout_seconds),
                self._client.messages.stream(
                    model=self._model,
                    max_tokens=max_tokens,
                    system=system,
                    messages=[{"role": "user", "content": prompt}],
                    output_config=(
                        anthropic.omit
                        if self._effort is None
                        else {"effort": self._effort}
                    ),
                ) as stream,
            ):
                message = await stream.get_final_message()
        except anthropic.APIConnectionError as exc:
            # Covers a bare connection failure and its APITimeoutError
            # subclass (a request that never got a response at all).
            msg = f"anthropic request failed: {type(exc).__name__}"
            raise ProviderError(
                msg, provider="anthropic", model=self._model, leg_fatal=False
            ) from exc
        except anthropic.APIResponseValidationError as exc:
            # #EDGE: external-resources: APIResponseValidationError is a direct
            # APIError subclass, NOT an APIStatusError, so the clause below would
            # not catch it. It fires when a 2xx response fails the SDK's strict
            # checks (e.g. a proxy returning a non-JSON body), raised before the
            # Message is built, so the content=None guard in _extract_content
            # never applies. Treat it as transient so it stays inside the
            # ProviderError-only retry contract instead of escaping raw.
            # #VERIFY: test_response_validation_error_is_transient.
            msg = "anthropic response failed SDK validation"
            raise ProviderError(
                msg, provider="anthropic", model=self._model, leg_fatal=False
            ) from exc
        except anthropic.APIStatusError as exc:
            self._raise_for_status(exc)
        except (httpx.HTTPError, TimeoutError) as exc:
            # #EDGE: external-resources: once the stream is open the SDK reads it
            # without its own error mapping, so a dropped connection or a read
            # timeout mid-answer surfaces as the raw transport error, and the
            # deadline above as a bare TimeoutError. Both are the moment, not
            # the request.
            # #VERIFY: test_a_connection_dropped_mid_stream_is_transient.
            msg = f"anthropic stream failed: {type(exc).__name__}"
            raise ProviderError(
                msg, provider="anthropic", model=self._model, leg_fatal=False
            ) from exc
        except (
            AssertionError,
            AttributeError,
            LookupError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            # #EDGE: external-resources: a 200 whose body is not a well-formed
            # event stream (a proxy's HTML page, an empty body, events out of
            # order or missing a block) reaches here as one of these, depending
            # on how far the SDK's accumulator got before tripping. The SDK
            # defines no error of its own for it, so the list is what its
            # accumulator can raise, kept away from every other call.
            # #VERIFY: test_a_success_that_is_not_an_event_stream_is_transient.
            msg = f"anthropic stream could not be read: {type(exc).__name__}"
            raise ProviderError(
                msg, provider="anthropic", model=self._model, leg_fatal=False
            ) from exc

        finish_reason = self._check_stop_reason(message)
        # The content check runs first so a malformed 200 stays a retryable
        # ProviderError; a discarded attempt records no usage, matching the
        # "successful attempt only" contract in run_with_retries.
        text = self._extract_content(message)
        input_tokens, output_tokens = self._extract_usage(message)
        return Completion(
            text=text,
            usage=TokenUsage(
                provider="anthropic",
                model=self._model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                duration_ms=elapsed_ms(started),
            ),
            finish_reason=finish_reason,
        )

    def _check_stop_reason(self, message: anthropic.types.Message) -> str:
        """Turn the model's stop reason into a finish reason, or refuse the answer.

        Args:
            message: The reassembled ``Message`` response.

        Returns:
            ``"length"`` for an answer cut off at a limit, otherwise the stop
            reason as the API reported it.

        Raises:
            ProviderError: Leg-fatal when the model declined the request, since
                sending the same words again gets the same answer; transient
                when the stream ended without ever saying why.
        """
        # #CRITICAL: data-integrity: a declined request is an HTTP 200 and can
        # carry partial text, so reading `content` without looking here first
        # would hand a caller the opening of an answer the model withdrew.
        # Nothing here retries on a different model: a job's recorded provider
        # and model decide which reviewer is independent of it, so a silent
        # substitution would falsify that (see `provider.py::build_provider`).
        # #VERIFY: test_a_refusal_is_leg_fatal_even_with_partial_text and
        # test_a_stream_that_ends_without_a_stop_reason_is_transient.
        reason = cast("str | None", message.stop_reason)
        if reason is None:
            msg = "anthropic stream ended before the answer was complete"
            raise ProviderError(
                msg, provider="anthropic", model=self._model, leg_fatal=False
            )
        if reason == "refusal":
            msg = "anthropic model declined the request (stop_reason=refusal)"
            raise ProviderError(
                msg, provider="anthropic", model=self._model, leg_fatal=True
            )
        return "length" if reason in _TRUNCATED_STOPS else reason

    def _extract_usage(
        self, message: anthropic.types.Message
    ) -> tuple[int | None, int | None]:
        """Read the reported token counts off a successful Messages response.

        Args:
            message: The parsed ``Message`` response.

        Returns:
            ``(input_tokens, output_tokens)``, each ``None`` when the response
            did not carry a usable count.
        """
        # #CRITICAL: data-integrity: these counts feed a spend figure, and the
        # SDK builds Message by lenient construction rather than strict
        # validation, so the declared non-optional Usage can be absent or hold
        # a non-int on a malformed 200. The cast to `object` is what keeps the
        # isinstance guard live: annotating the binding is not enough, because
        # the type checker still narrows it from the assignment and then calls
        # the guard unreachable. An unreadable usage block reports None
        # (unknown), never 0 (free).
        # #VERIFY: test_missing_usage_block_reports_unknown_tokens.
        reported = cast("object", message.usage)
        if not isinstance(reported, anthropic.types.Usage):
            return (None, None)
        return (
            coerce_token_count(reported.input_tokens),
            coerce_token_count(reported.output_tokens),
        )

    def _raise_for_status(self, exc: anthropic.APIStatusError) -> NoReturn:
        """Map an Anthropic API status error to a ProviderError with the right fatality.

        Args:
            exc: The status error raised by the SDK.

        Raises:
            ProviderError: Transient for 408/409/425/429/529/5xx; leg-fatal
                for every other 4xx.
        """
        status = exc.status_code
        if status < 400:
            self._raise_for_stream_error(exc)
        if status in _TRANSIENT_STATUS or status >= 500:
            msg = f"anthropic returned transient HTTP {status}"
            raise ProviderError(
                msg,
                provider="anthropic",
                model=self._model,
                status_code=status,
                leg_fatal=False,
            ) from exc
        msg = f"anthropic returned leg-fatal HTTP {status}"
        raise ProviderError(
            msg,
            provider="anthropic",
            model=self._model,
            status_code=status,
            leg_fatal=True,
        ) from exc

    def _raise_for_stream_error(self, exc: anthropic.APIStatusError) -> NoReturn:
        """Map an error event that arrived inside an open (HTTP 200) stream.

        Args:
            exc: The status error the SDK raised for the error event.

        Raises:
            ProviderError: Leg-fatal for an error type that describes the
                request or the account, transient for every other.
        """
        body = as_str_map(exc.body)
        error = as_str_map(body.get("error")) if body else None
        kind = error.get("type") if error else None
        # Only a type this module already knows is echoed: the rest of the body
        # is vendor free text and has no business in a persisted message.
        fatal = isinstance(kind, str) and kind in _FATAL_STREAM_ERRORS
        msg = (
            f"anthropic stream returned leg-fatal {kind}"
            if fatal
            else "anthropic stream returned a transient error event"
        )
        raise ProviderError(
            msg, provider="anthropic", model=self._model, leg_fatal=fatal
        ) from exc

    def _extract_content(self, message: anthropic.types.Message) -> str:
        """Extract the completion text from a successful Messages API response.

        Args:
            message: The parsed ``Message`` response.

        Returns:
            The concatenated text of every text content block, with any
            wrapping markdown code fence stripped.

        Raises:
            ProviderError: Transient if the message carries no usable text
                content (a null, empty, or text-less success is retryable).
        """
        # #CRITICAL: data-integrity: the SDK's Message model is permissive (all
        # fields optional), so a malformed 200 does NOT raise
        # APIResponseValidationError; it yields a Message whose `content` is
        # None or empty. `message.content or []` guards the None case so a
        # malformed success becomes a retryable ProviderError rather than a raw
        # TypeError escaping run_with_retries' ProviderError-only contract.
        # #VERIFY: test_null_content_is_transient, test_empty_content_is_transient.
        content = message.content or []
        text = "".join(block.text for block in content if block.type == "text")
        if not text:
            # A cap spent entirely on hidden reasoning produces no text, and the
            # same request at the same cap does it again, so that one case is
            # leg-fatal (`AL-329`); any other empty answer is worth a retry.
            # #VERIFY: test_a_cap_spent_on_thinking_is_leg_fatal.
            truncated = message.stop_reason in _TRUNCATED_STOPS
            msg = (
                "anthropic response hit its output limit with no text content"
                if truncated
                else "anthropic response had no text content"
            )
            raise ProviderError(
                msg, provider="anthropic", model=self._model, leg_fatal=truncated
            )
        return strip_code_fences(text)

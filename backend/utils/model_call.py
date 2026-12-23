"""The one place the backend calls the model (decisions.md 2026-12-23).

Every agent's call goes through call_model, with the agent's own client; a structural test in
tests/test_model_call.py fails on any other call or any other read of a reply's content. It always streams: the
SDK refuses a non-streaming call whose max_tokens is above 21,333. It checks why the reply stopped before it reads
the text, and it repeats a call once when the reply breaks off in the middle, which the SDK never does for a stream.
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx
from anthropic import Anthropic, APIError

from backend.config import ANTHROPIC_MODEL
from backend.utils.supabase_retry import TRANSIENT

logger = logging.getLogger(__name__)

# How much the model thinks, sent on every call (decisions.md 2026-12-23). Thinking is billed as output and counts
# toward max_tokens.
EFFORT = "medium"

# The wait before a broken reply is asked for again, and the function that waits: module-level so tests can replace
# it; no test waits in real time.
REPEAT_DELAY_SECONDS = 3.0
_sleep = asyncio.sleep

# A reply that uses more than this share of its ceiling is logged as a warning: the next one might be truncated.
CEILING_WARNING_SHARE = 0.7

# What counts as a reply breaking off, once its stream has opened: a lost connection, or an error event of one of
# these types. The SDK retries neither (an error event reaches us as an APIError, whatever its HTTP status). It does
# retry failures from before the stream opens, so those are never repeated here.
_CONNECTION_LOST = (*TRANSIENT, httpx.ReadTimeout)
_REPEATABLE_ERROR_EVENTS = frozenset({"overloaded_error", "api_error", "rate_limit_error", "timeout_error"})


class ModelReplyError(ValueError):
    """A reply that cannot be used.

    The agents store an exception's text in error_message, so neither it nor `reason` (a short description fit to
    show a user) ever carries the reply's text or the API's explanation of a refusal.
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class _BrokenReply(Exception):
    """The reply broke off before its stop reason arrived; str() names the kind of break."""


@dataclass(frozen=True)
class _Reply:
    stop_reason: str
    text: Optional[str]  # the last text block's
    refusal: Any  # the API's stop_details, or None
    input_tokens: int
    output_tokens: int
    thinking_tokens: Optional[int]


def _error_event_type(exc: APIError) -> Optional[str]:
    """The API's own error type, such as "overloaded_error", from an error event's body."""
    error = exc.body.get("error") if isinstance(exc.body, dict) else None
    return error.get("type") if isinstance(error, dict) else None


def _read_reply(client: Anthropic, request: dict[str, Any]) -> _Reply:
    """Send the request once and read its stream to the end. Runs in a worker thread.

    The events are read one by one because only message_delta carries a refusal's details and the thinking tokens:
    the SDK's final message drops both. Once a stop reason has arrived the reply is whole, so a connection lost
    after it changes nothing.
    """
    started = False
    stop: Any = None
    with client.messages.stream(**request) as stream:
        try:
            for event in stream:
                if event.type == "message_start":
                    started = True
                elif event.type == "message_delta" and event.delta.stop_reason is not None:
                    stop = event
        except _CONNECTION_LOST as exc:
            if stop is None:
                raise _BrokenReply(f"connection lost, {type(exc).__name__}") from exc
        except APIError as exc:
            error_type = _error_event_type(exc)
            if error_type not in _REPEATABLE_ERROR_EVENTS:
                raise
            if stop is None:
                raise _BrokenReply(f"error event, {error_type}") from exc
        if stop is None:
            raise _BrokenReply("stream ended without a stop reason" if started else "stream ended without a message")
        message = stream.get_final_message()

    texts = [block.text for block in message.content if block.type == "text"]
    return _Reply(
        stop_reason=stop.delta.stop_reason,
        text=texts[-1] if texts else None,
        refusal=stop.delta.stop_details,
        input_tokens=message.usage.input_tokens,
        output_tokens=stop.usage.output_tokens,
        thinking_tokens=(getattr(stop.usage, "output_tokens_details", None) or {}).get("thinking_tokens"),
    )


async def call_model(client: Anthropic, *, agent: str, system: str, message: str, max_tokens: int) -> str:
    """Send one user message and return the text of the reply's last text block.

    Raises ModelReplyError when the reply is truncated, refused, stopped for any other reason than its end, has no
    text, or broke off twice. Any other exception, such as an HTTP error, is raised as it is and never repeated.
    """
    request = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": message}],
        "output_config": {"effort": EFFORT},
    }
    try:
        reply = await _attempt(client, agent, request)
    except _BrokenReply as first:
        logger.warning("%s: the model's reply broke off (%s); asking once more", agent, first)
        await _sleep(REPEAT_DELAY_SECONDS)
        try:
            reply = await _attempt(client, agent, request)
        except _BrokenReply as second:
            logger.warning("%s: the model's reply broke off again (%s); giving up", agent, second)
            raise ModelReplyError(
                f"{agent} LLM response broke off twice ({first}; then {second}).",
                "the connection to the model broke twice",
            ) from second.__cause__

    if reply.stop_reason == "max_tokens":
        raise ModelReplyError(
            f"{agent} LLM response truncated: reached the max_tokens ceiling ({max_tokens}) before it was complete.",
            "the response was truncated at the output-token ceiling",
        )
    if reply.stop_reason == "refusal":
        category = getattr(reply.refusal, "category", None) or "none given"
        logger.warning(
            "%s: the model refused (category: %s): %s", agent, category, getattr(reply.refusal, "explanation", None)
        )
        raise ModelReplyError(f"{agent} LLM request refused (category: {category}).", "the model refused the request")
    if reply.stop_reason != "end_turn":
        raise ModelReplyError(
            f"{agent} LLM response stopped before its end (stop_reason={reply.stop_reason!r}).",
            "the response stopped before its end",
        )
    if reply.text is None:
        raise ModelReplyError(f"{agent} LLM response has no text content.", "the response had no text content")
    return reply.text


async def _attempt(client: Anthropic, agent: str, request: dict[str, Any]) -> _Reply:
    """Read one reply in a worker thread and log its figures, never its text."""
    began = time.monotonic()
    reply = await asyncio.to_thread(_read_reply, client, request)
    ceiling = request["max_tokens"]
    logger.info(
        "%s model call: model=%s ceiling=%d input=%d output=%d thinking=%s stop_reason=%s seconds=%.1f",
        agent, request["model"], ceiling, reply.input_tokens, reply.output_tokens, reply.thinking_tokens,
        reply.stop_reason, time.monotonic() - began,
    )
    if reply.output_tokens > ceiling * CEILING_WARNING_SHARE:
        logger.warning(
            "%s: the reply used %d of its %d output tokens (over %.0f%%)",
            agent, reply.output_tokens, ceiling, CEILING_WARNING_SHARE * 100,
        )
    return reply

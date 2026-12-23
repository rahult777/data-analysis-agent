"""Streamed model replies for the tests, and a client that serves them.

FakeModel stands in for an agent's Anthropic client. Behind it is the real, pinned SDK over an in-memory
transport: events are built from the SDK's own types, sent as server-sent events and read back by the SDK, so a
thinking block, a refusal's details, an error event or a dropped connection behaves here as it does in production.
Nothing reaches the network.

    model = FakeModel(reply({"a": 1}), broken(httpx.ReadError("gone")), reply({"a": 1}))
    with patch("backend.agents.profiler.client", new=model): ...
    model.stream      a mock recording each messages.stream(**kwargs) call
    model.requests    the JSON body of each HTTP request

Each item answers one messages.stream call, in order: a reply, a broken one, an HTTP error, or an exception that
the call itself raises.
"""

import json
import pathlib
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, Optional, Union
from unittest.mock import MagicMock

import httpx
from anthropic import Anthropic
from anthropic.types import (
    Message,
    MessageDeltaUsage,
    RawContentBlockDeltaEvent,
    RawContentBlockStartEvent,
    RawContentBlockStopEvent,
    RawMessageDeltaEvent,
    RawMessageStartEvent,
    RawMessageStopEvent,
    RefusalStopDetails,
    SignatureDelta,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    Usage,
)
from anthropic.types.raw_message_delta_event import Delta

# In every failing reply below: text that no exception, database write or log line may carry, and the API's
# explanation, which only the log may carry.
REPLY_TEXT = "REPLY-TEXT-MARKER"
EXPLANATION = "EXPLANATION-MARKER"

PROMPTS = pathlib.Path(__file__).resolve().parent.parent / "backend" / "prompts"


class _Body(httpx.SyncByteStream):
    """A response body that yields its chunks and raises where one of them is an exception."""

    def __init__(self, chunks: list[Union[bytes, Exception]]) -> None:
        self._chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self._chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


class HttpReply:
    """What the server answers to one request."""

    def __init__(self, status: int, chunks: list[Union[bytes, Exception]], content_type: str) -> None:
        self.status, self.chunks, self.content_type = status, chunks, content_type

    def response(self) -> httpx.Response:
        return httpx.Response(self.status, headers={"content-type": self.content_type}, stream=_Body(self.chunks))


def _sse(event: Any) -> bytes:
    return f"event: {event.type}\ndata: {json.dumps(event.model_dump(mode='json'))}\n\n".encode()


def _text(item: object) -> str:
    return item if isinstance(item, str) else json.dumps(item)


def _opening(texts: tuple[object, ...], thinking: bool, input_tokens: int) -> list[bytes]:
    """message_start and every content block, up to but not including the stop reason."""
    events: list[Any] = [RawMessageStartEvent(type="message_start", message=Message(
        id="msg_test", type="message", role="assistant", model="claude-sonnet-5-6", content=[], stop_reason=None,
        stop_sequence=None, usage=Usage(input_tokens=input_tokens, output_tokens=1),
    ))]
    index = 0
    if thinking:
        events += [
            RawContentBlockStartEvent(type="content_block_start", index=0,
                                      content_block=ThinkingBlock(type="thinking", thinking="", signature="")),
            RawContentBlockDeltaEvent(type="content_block_delta", index=0,
                                      delta=SignatureDelta(type="signature_delta", signature="sig")),
            RawContentBlockStopEvent(type="content_block_stop", index=0),
        ]
        index = 1
    for item in texts:
        events += [
            RawContentBlockStartEvent(type="content_block_start", index=index,
                                      content_block=TextBlock(type="text", text="")),
            RawContentBlockDeltaEvent(type="content_block_delta", index=index,
                                      delta=TextDelta(type="text_delta", text=_text(item))),
            RawContentBlockStopEvent(type="content_block_stop", index=index),
        ]
        index += 1
    return [_sse(event) for event in events]


def reply(
    *texts: object,
    stop_reason: Optional[str] = "end_turn",
    thinking: bool = True,
    category: Optional[str] = None,
    explanation: Optional[str] = None,
    input_tokens: int = 100,
    output_tokens: int = 50,
    thinking_tokens: int = 30,
    then: Optional[Exception] = None,
) -> HttpReply:
    """A whole reply: one text block per item (a str as it is, anything else as JSON), after an empty thinking block
    and with a count of thinking tokens, or with neither when thinking is False. `then` breaks the connection after
    the stop reason has arrived."""
    details = None
    if stop_reason == "refusal":  # construct: the pinned SDK's type lists fewer categories than the API sends
        details = RefusalStopDetails.construct(type="refusal", category=category, explanation=explanation)
    counted = {"output_tokens_details": {"thinking_tokens": thinking_tokens}} if thinking else {}
    usage = MessageDeltaUsage(output_tokens=output_tokens, **counted)
    stop = RawMessageDeltaEvent.construct(
        type="message_delta", usage=usage,
        delta=Delta.construct(stop_reason=stop_reason, stop_sequence=None, stop_details=details),
    )
    last: Union[bytes, Exception] = then or _sse(RawMessageStopEvent(type="message_stop"))
    return HttpReply(200, [*_opening(texts, thinking, input_tokens), _sse(stop), last], "text/event-stream")


def broken(error: Optional[Exception] = None, text: Optional[str] = REPLY_TEXT) -> HttpReply:
    """A stream that breaks after part of its text: error is raised there, or, when None, the stream just ends.
    With text None it breaks before any message."""
    chunks: list[Union[bytes, Exception]] = [] if text is None else [*_opening((text,), True, 100)]
    return HttpReply(200, chunks + ([error] if error else []), "text/event-stream")


def error_event(error_type: str, text: Optional[str] = REPLY_TEXT) -> HttpReply:
    """A stream in which the API sends an error event after part of the text."""
    body = {"type": "error", "error": {"type": error_type, "message": "simulated"}}
    chunk = f"event: error\ndata: {json.dumps(body)}\n\n".encode()
    return HttpReply(200, [*([] if text is None else _opening((text,), True, 100)), chunk], "text/event-stream")


def http_error(status: int, error_type: str) -> HttpReply:
    """An HTTP error, before any stream opens."""
    body = {"type": "error", "error": {"type": error_type, "message": "simulated"}}
    return HttpReply(status, [json.dumps(body).encode()], "application/json")


class FakeModel:
    """An agent's client: messages.stream answers from the script, one item a call."""

    def __init__(self, *script: Union[HttpReply, Exception]) -> None:
        self._script = list(script)
        self._answer: Optional[HttpReply] = None
        self.requests: list[dict] = []
        # No SDK retries: an HTTP error before the stream opens surfaces at once.
        self._sdk = Anthropic(
            api_key="test-anthropic-key", max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(self._handle)),
        )
        self.stream = MagicMock(side_effect=self._stream)
        self.messages = SimpleNamespace(stream=self.stream)

    def _stream(self, **kwargs: object) -> object:
        if not self._script:
            raise AssertionError("the model was called more often than the test's script allows")
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        self._answer = item
        return self._sdk.messages.stream(**kwargs)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        assert self._answer is not None
        return self._answer.response()


# One entry per shape a good reply can take: every agent call must read each of them.
GOOD_SHAPES: dict[str, Callable[[object], HttpReply]] = {
    "thinking-first": lambda payload: reply(payload),
    "text-only-as-on-4.6": lambda payload: reply(payload, thinking=False),
    "last-of-two-text-blocks": lambda payload: reply('{"unfinished": ', payload),
}

# One entry per reply that must fail: the script, and what the error must say.
FAILURES: dict[str, tuple[Callable[[], list[HttpReply]], str]] = {
    "truncated": (lambda: [reply(REPLY_TEXT, stop_reason="max_tokens")], "truncated: reached the max_tokens ceiling"),
    "refused": (
        lambda: [reply(REPLY_TEXT, stop_reason="refusal", category="reasoning_extraction", explanation=EXPLANATION)],
        "refused (category: reasoning_extraction)",
    ),
    "another-stop-reason": (
        lambda: [reply(REPLY_TEXT, stop_reason="model_context_window_exceeded")], "model_context_window_exceeded",
    ),
    "no-text": (lambda: [reply()], "no text content"),
    "broken-twice": (lambda: [broken(), broken(httpx.ReadError("gone"))], "broke off twice"),
}

# The reason each of them brings, whole: the only words of a failed retry that the Analyzer stores in unmet_criteria.
REASONS: dict[str, str] = {
    "truncated": "the response was truncated at the output-token ceiling",
    "refused": "the model refused the request",
    "another-stop-reason": "the response stopped before its end",
    "no-text": "the response had no text content",
    "broken-twice": "the connection to the model broke twice",
}


def assert_request(model: FakeModel, *calls: tuple[str, int]) -> None:
    """The requests, in order, one (prompt, ceiling) pair each: every one sends that agent's whole system prompt and
    a JSON message, with the configured model and the effort, and no other setting."""
    assert len(model.requests) == len(calls)
    for request, (prompt, ceiling) in zip(model.requests, calls):
        assert sorted(request) == ["max_tokens", "messages", "model", "output_config", "stream", "system"]
        assert request["model"] == "claude-sonnet-5-6"
        assert request["max_tokens"] == ceiling
        assert request["output_config"] == {"effort": "medium"}
        assert request["system"] == (PROMPTS / f"{prompt}_system.md").read_text(encoding="utf-8")
        [message] = request["messages"]
        assert message["role"] == "user" and json.loads(message["content"])


def assert_stored_error(stored: str, agent: str, says: str) -> None:
    """An error_message that names the agent and the failure, without the reply's text or the API's explanation."""
    assert stored.startswith(f"SYSTEM_ERROR: {agent}")
    assert says in stored
    assert REPLY_TEXT not in stored and EXPLANATION not in stored

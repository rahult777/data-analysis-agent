"""Tests for backend/utils/model_call.py, the one place the backend calls the model."""

import ast
import asyncio
import logging
import pathlib
import threading
import traceback
from typing import Callable
from unittest.mock import AsyncMock

import anthropic
import httpx
import pytest

from backend.utils import model_call
from backend.utils.model_call import ModelReplyError, call_model
from backend.utils.supabase_retry import TRANSIENT
from tests.fake_model import (
    EXPLANATION,
    FAILURES,
    GOOD_SHAPES,
    REASONS,
    REPLY_TEXT,
    FakeModel,
    HttpReply,
    broken,
    error_event,
    http_error,
    reply,
)

BACKEND_DIR = pathlib.Path(__file__).resolve().parent.parent / "backend"
LOGGER = "backend.utils.model_call"


def call(model: FakeModel, max_tokens: int = 1000) -> str:
    return asyncio.run(call_model(model, agent="Tester", system="the system", message="the message", max_tokens=max_tokens))


def failure(model: FakeModel) -> Exception:
    with pytest.raises(Exception) as caught:
        call(model)
    return caught.value


# ---------------------------------------------------------------------------
# the request and a good reply
# ---------------------------------------------------------------------------


def test_the_request_is_exactly_the_model_the_effort_the_ceiling_and_the_two_messages() -> None:
    """Exact equality: no thinking field, sampling parameter or prefill can be added unnoticed."""
    model = FakeModel(reply("ok"))
    call(model, max_tokens=12345)
    assert model.requests == [{
        "model": "claude-sonnet-5-6",
        "max_tokens": 12345,
        "system": "the system",
        "messages": [{"role": "user", "content": "the message"}],
        "output_config": {"effort": "medium"},
        "stream": True,
    }]


@pytest.mark.parametrize("shape", GOOD_SHAPES.values(), ids=GOOD_SHAPES)
def test_a_good_reply_returns_its_last_text_block(shape: Callable[[object], HttpReply]) -> None:
    assert call(FakeModel(shape("the answer"))) == "the answer"


def test_the_stream_is_read_in_a_worker_thread() -> None:
    model, threads = FakeModel(reply("ok")), []
    real = model.stream.side_effect
    model.stream.side_effect = lambda **kwargs: (threads.append(threading.current_thread()), real(**kwargs))[1]
    call(model)
    assert threads and threads[0] is not threading.main_thread()


# ---------------------------------------------------------------------------
# replies that cannot be used
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", FAILURES)
def test_an_unusable_reply_raises_its_own_error_without_the_reply_or_the_explanation(kind: str) -> None:
    script, says = FAILURES[kind]
    error = failure(FakeModel(*script()))
    assert isinstance(error, ModelReplyError)
    assert says in str(error) and "Tester" in str(error)
    assert error.reason == REASONS[kind]
    shown = "".join(traceback.format_exception(error)) + repr(error.args) + error.reason
    assert REPLY_TEXT not in shown and EXPLANATION not in shown


def test_the_truncation_error_names_the_ceiling() -> None:
    assert "(1000)" in str(failure(FakeModel(reply("x", stop_reason="max_tokens"))))


@pytest.mark.parametrize("category, says", [("a_new_category", "a_new_category"), (None, "none given")])
def test_a_refusal_of_any_category_or_none_is_a_refusal(category: str | None, says: str) -> None:
    error = failure(FakeModel(reply("partial", stop_reason="refusal", category=category)))
    assert f"refused (category: {says})" in str(error)


def test_the_explanation_goes_to_the_log_and_the_reply_text_does_not(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        failure(FakeModel(*FAILURES["refused"][0]()))
    assert EXPLANATION in caplog.text
    assert REPLY_TEXT not in caplog.text


# ---------------------------------------------------------------------------
# a reply that breaks in the middle is repeated once
# ---------------------------------------------------------------------------

OVERLOADED_WITHOUT_STATUS = anthropic.APIError(
    "simulated", httpx.Request("POST", "http://test"), body={"error": {"type": "overloaded_error"}}
)


def cut_inside_the_last_event() -> HttpReply:
    """The connection closes cleanly halfway through the event that carries the stop reason."""
    whole = reply(REPLY_TEXT)
    stop = whole.chunks[-2]
    assert isinstance(stop, bytes) and b"end_turn" in stop[:-3]
    whole.chunks[-2:] = [stop[:-3]]
    return whole


BREAKS: dict[str, Callable[[], HttpReply]] = {
    **{error.__name__: (lambda error=error: broken(error("gone"))) for error in (*TRANSIENT, httpx.ReadTimeout)},
    **{kind: (lambda kind=kind: error_event(kind))
       for kind in ("overloaded_error", "api_error", "rate_limit_error", "timeout_error")},
    # An error event is known by its type, not by an HTTP status, which can be missing.
    "overloaded_error, with no status": lambda: broken(OVERLOADED_WITHOUT_STATUS),
    "without a stop reason": lambda: broken(),
    "without a stop reason, cut inside an event": lambda: cut_inside_the_last_event(),
    "without a stop reason, a null one": lambda: reply(REPLY_TEXT, stop_reason=None),
    "without a message": lambda: broken(text=None),
}


@pytest.mark.parametrize("kind", BREAKS)
def test_each_kind_of_break_is_repeated_once_after_a_wait(
    kind: str, model_call_sleep: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    model = FakeModel(BREAKS[kind](), reply("the answer"))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert call(model) == "the answer"
    assert model.stream.call_count == 2
    assert model.requests[0] == model.requests[1]
    model_call_sleep.assert_awaited_once_with(model_call.REPEAT_DELAY_SECONDS)
    [warning] = caplog.records
    assert "Tester" in warning.getMessage() and kind.split(",")[0] in warning.getMessage()
    assert REPLY_TEXT not in caplog.text


def test_a_second_break_raises_a_clear_error_and_there_is_no_third_request(caplog: pytest.LogCaptureFixture) -> None:
    model = FakeModel(broken(httpx.ReadError("gone")), error_event("overloaded_error"), reply("never asked for"))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        error = failure(model)
    assert isinstance(error, ModelReplyError)
    assert "ReadError" in str(error) and "overloaded_error" in str(error)
    assert model.stream.call_count == 2
    assert len(caplog.records) == 2


@pytest.mark.parametrize(
    "repeat, expected, says",
    [
        (lambda: reply("x", stop_reason="max_tokens"), ModelReplyError, "truncated"),
        (lambda: http_error(529, "overloaded_error"), anthropic.APIStatusError, "529"),
    ],
    ids=["truncated", "HTTP-529"],
)
def test_a_repeat_that_fails_in_another_way_raises_that_failure(
    repeat: Callable[[], HttpReply], expected: type[Exception], says: str
) -> None:
    model = FakeModel(broken(), repeat(), reply("never asked for"))
    error = failure(model)
    assert isinstance(error, expected) and says in str(error)
    assert model.stream.call_count == 2


# ---------------------------------------------------------------------------
# everything else is never repeated
# ---------------------------------------------------------------------------

NEVER_REPEATED: dict[str, tuple[Callable[[], object], type[Exception]]] = {
    "refusal": (lambda: reply("x", stop_reason="refusal"), ModelReplyError),
    "truncation": (lambda: reply("x", stop_reason="max_tokens"), ModelReplyError),
    "another stop reason": (lambda: reply("x", stop_reason="pause_turn"), ModelReplyError),
    "no text": (lambda: reply(), ModelReplyError),
    "HTTP 529 before the stream": (lambda: http_error(529, "overloaded_error"), anthropic.APIStatusError),
    "HTTP 500 before the stream": (lambda: http_error(500, "api_error"), anthropic.InternalServerError),
    "HTTP 400 before the stream": (lambda: http_error(400, "invalid_request_error"), anthropic.BadRequestError),
    "another error event": (lambda: error_event("billing_error"), anthropic.APIStatusError),
    "a transport error before the stream opened": (lambda: httpx.ReadError("gone"), httpx.ReadError),
    "an unknown exception from the call": (lambda: RuntimeError("the harness's guard"), RuntimeError),
    "an unknown exception in the stream": (lambda: broken(RuntimeError("unknown")), RuntimeError),
}


@pytest.mark.parametrize("answer, expected", NEVER_REPEATED.values(), ids=NEVER_REPEATED)
def test_nothing_else_is_repeated(
    answer: Callable[[], object], expected: type[Exception], model_call_sleep: AsyncMock
) -> None:
    model = FakeModel(answer(), reply("never asked for"))
    assert isinstance(failure(model), expected)
    assert model.stream.call_count == 1
    model_call_sleep.assert_not_awaited()


@pytest.mark.parametrize("late", [httpx.ReadError("gone"), OVERLOADED_WITHOUT_STATUS], ids=["connection", "error-event"])
@pytest.mark.parametrize("stop_reason, outcome", [("end_turn", "the answer"), ("refusal", "refused"), ("max_tokens", "truncated")])
def test_a_break_after_the_stop_reason_changes_nothing(stop_reason: str, outcome: str, late: Exception) -> None:
    """The reply is whole once its stop reason has arrived: it is neither thrown away nor asked for again."""
    model = FakeModel(reply("the answer", stop_reason=stop_reason, then=late), reply("never asked for"))
    result = call(model) if stop_reason == "end_turn" else str(failure(model))
    assert outcome in result
    assert model.stream.call_count == 1


# ---------------------------------------------------------------------------
# the log
# ---------------------------------------------------------------------------


def test_each_call_logs_one_info_line_with_its_figures_and_no_text(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=LOGGER):
        call(FakeModel(reply(REPLY_TEXT, input_tokens=4321, output_tokens=650, thinking_tokens=234)))
    [line] = caplog.records
    assert line.levelno == logging.INFO
    message = line.getMessage()
    for figure in ("Tester", "claude-sonnet-5-6", "1000", "4321", "650", "234", "end_turn", "seconds="):
        assert figure in message
    for text in (REPLY_TEXT, "the system", "the message"):
        assert text not in message


@pytest.mark.parametrize("output_tokens, warned", [(700, False), (701, True)])
def test_a_reply_over_70_percent_of_its_ceiling_logs_a_warning(
    output_tokens: int, warned: bool, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        call(FakeModel(reply("ok", output_tokens=output_tokens)), max_tokens=1000)
    assert [r.levelno for r in caplog.records] == ([logging.WARNING] if warned else [])
    if warned:
        assert "Tester" in caplog.text and "701" in caplog.text and "1000" in caplog.text


# ---------------------------------------------------------------------------
# structural: the backend calls the model nowhere else
# ---------------------------------------------------------------------------


def _model_calls_and_content_reads(source: str) -> list[int]:
    """Line numbers of any use of a client's `.messages`, and of any index into a reply's `.content`."""
    return sorted(
        node.lineno for node in ast.walk(ast.parse(source))
        if (isinstance(node, ast.Attribute) and node.attr == "messages")
        or (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "content")
    )


def test_only_model_call_calls_the_model_or_reads_a_reply() -> None:
    offenders = {
        str(path.relative_to(BACKEND_DIR.parent)): lines
        for path in sorted(BACKEND_DIR.rglob("*.py"))
        if path.name != "model_call.py" and (lines := _model_calls_and_content_reads(path.read_text()))
    }
    assert offenders == {}


@pytest.mark.parametrize(
    "source",
    [
        "client.messages.create(model='m')",
        "with client.messages.stream(model='m') as s:\n    pass",
        "m = client.messages\nm.create()",
        "client.beta.messages.create()",
        "text = response.content[0].text",
        "text = response.content[-1].text",
    ],
    ids=["create", "stream", "aliased", "beta", "first-block", "last-block"],
)
def test_the_structural_check_flags_each_bypass_form(source: str) -> None:
    assert _model_calls_and_content_reads(source) != []

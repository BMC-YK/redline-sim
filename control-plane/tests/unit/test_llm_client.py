import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict

from app.llm.client import (
    CallMetadata,
    LLMClient,
    LLMError,
    ModelRates,
    OpenAILLMClient,
    RetryPolicy,
    parse_model_rates,
)
from app.llm.fake_client import FakeLLMClient


class Detail(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None


class Diagnosis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    detail: Detail


class InvalidSchema(BaseModel):
    label: str = "default"


class Count(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int


def response(
    text: str = "answer",
    *,
    status: str = "completed",
    refusal: bool = False,
    has_usage: bool = True,
) -> httpx2.Response:
    part = (
        {"type": "refusal", "refusal": "private response"}
        if refusal
        else {"type": "output_text", "text": text, "annotations": []}
    )
    return httpx2.Response(
        200,
        headers={"x-request-id": "request-test"},
        json={
            "id": "resp_test",
            "object": "response",
            "model": "test-snapshot",
            "created_at": 1,
            "status": status,
            "service_tier": "default",
            "error": None,
            "incomplete_details": {"reason": "max_output_tokens"}
            if status == "incomplete"
            else None,
            "usage": {
                "input_tokens": 100,
                "output_tokens": 40,
                "total_tokens": 140,
                "input_tokens_details": {"cached_tokens": 20},
                "output_tokens_details": {"reasoning_tokens": 7},
            }
            if has_usage
            else None,
            "output": [
                {
                    "id": "msg_test",
                    "type": "message",
                    "role": "assistant",
                    "status": status,
                    "content": [part],
                }
            ],
        },
    )


@asynccontextmanager
async def client_for(
    handler: Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]],
    *,
    retry: RetryPolicy | None = None,
    rates: ModelRates | None = None,
    reasoning_effort: str | None = None,
) -> AsyncIterator[OpenAILLMClient]:
    async with AsyncOpenAI(
        api_key="placeholder",
        max_retries=2,
        base_url="https://mock.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as sdk:
        client = OpenAILLMClient(
            sdk=sdk,
            retry=retry or RetryPolicy(),
            rates={"test-snapshot": rates or ModelRates(Decimal("2"), Decimal("1"), Decimal("4"))},
            reasoning_effort=reasoning_effort,
        )
        yield client
        await client.aclose()
        assert not sdk.is_closed()


def test_text_and_structured_request_and_usage(caplog: pytest.LogCaptureFixture) -> None:
    payloads: list[dict[str, Any]] = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        payloads.append(body)
        return response('{"detail":{"note":null}}' if "text" in body else "private completion")

    async def verify() -> None:
        async with client_for(handle) as client:
            plain = await client.generate_text(
                "private prompt",
                model="test",
                max_output_tokens=90,
                instructions="private instructions",
            )
            assert plain.output == "private completion"
            assert plain.metadata == CallMetadata(
                "test-snapshot", 1, "request-test", 100, 20, 40, Decimal("0.00034")
            )
            result = await client.generate_structured(
                "private prompt", Diagnosis, model="test", max_output_tokens=90
            )
            assert result.output == Diagnosis(detail=Detail(note=None))

    with caplog.at_level(logging.INFO, logger="app.llm.client"):
        asyncio.run(verify())
    assert len(payloads) == 2
    for body in payloads:
        assert (
            body["store"] is False and body["model"] == "test" and body["max_output_tokens"] == 90
        )
    assert payloads[0]["instructions"] == "private instructions"
    schema = payloads[1]["text"]["format"]
    assert schema["strict"] is True and schema["type"] == "json_schema"
    assert schema["schema"]["$defs"]["Detail"]["required"] == ["note"]
    assert "private" not in caplog.text
    assert all("reasoning" not in body for body in payloads)  # unset: never sent


def test_reasoning_effort_is_sent_only_when_configured() -> None:
    bodies: list[dict[str, Any]] = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return response("ok")

    async def verify() -> None:
        async with client_for(handle, reasoning_effort="low") as client:
            await client.generate_text("prompt", model="test", max_output_tokens=90)

    asyncio.run(verify())
    assert bodies[0]["reasoning"] == {"effort": "low"}


@pytest.mark.parametrize(
    ("provider_reply", "kind"),
    [
        (lambda: response(refusal=True), "refused"),
        (lambda: response('{"detail":', status="incomplete"), "incomplete"),
        (lambda: response("not-json"), "invalid_output"),
    ],
)
def test_response_failures_preserve_usage_without_retry(
    provider_reply: Callable[[], httpx2.Response], kind: str
) -> None:
    async def handle(request: httpx2.Request) -> httpx2.Response:
        return provider_reply()

    async def verify() -> None:
        async with client_for(handle) as client:
            with pytest.raises(LLMError) as caught:
                await client.generate_structured("x", Diagnosis, model="test", max_output_tokens=32)
            error = caught.value
            assert error.kind == kind and error.metadata.attempts == 1
            assert error.metadata.output_tokens == 40

    asyncio.run(verify())


def test_configuration_and_missing_usage() -> None:
    async def handle(request: httpx2.Request) -> httpx2.Response:
        return response(has_usage=False)

    async def verify() -> None:
        async with client_for(handle) as client:
            with pytest.raises(LLMError) as caught:
                await client.generate_structured(
                    "x", InvalidSchema, model="test", max_output_tokens=32
                )
            assert caught.value.kind == "configuration" and caught.value.metadata.attempts == 0
            result = await client.generate_text("x", model="test", max_output_tokens=32)
            assert result.metadata.input_tokens is None
            assert result.metadata.estimated_cost_usd is None

    asyncio.run(verify())


def test_retries_network_failure_and_marks_possible_billing() -> None:
    attempts = 0

    async def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx2.ConnectError("private transport data", request=request)
        return response()

    async def verify() -> None:
        async with client_for(handle) as client:
            result = await client.generate_text("x", model="test", max_output_tokens=32)
            assert result.metadata.attempts == attempts == 2
            assert result.metadata.earlier_attempt_may_be_billable

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("code", "expected"), [("insufficient_quota", "provider"), ("rate_limit_exceeded", "deadline")]
)
def test_quota_and_retry_after_prevent_extra_sends(code: str, expected: str) -> None:
    attempts = 0

    async def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        return httpx2.Response(
            429,
            headers={"retry-after": "120"},
            json={"error": {"code": code, "message": "private error"}},
        )

    async def verify() -> None:
        async with client_for(handle) as client:
            with pytest.raises(LLMError) as caught:
                await client.generate_text("x", model="test", max_output_tokens=32)
            assert caught.value.kind == expected
            assert attempts == caught.value.metadata.attempts == 1

    asyncio.run(verify())


def test_caller_cancellation_does_not_retry(caplog: pytest.LogCaptureFixture) -> None:
    async def verify() -> None:
        started = asyncio.Event()
        attempts = 0

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal attempts
            attempts += 1
            started.set()
            await asyncio.Future()
            raise AssertionError("Cancelled request returned")

        async with client_for(handle) as client:
            call = asyncio.create_task(
                client.generate_text("x", model="test", max_output_tokens=32)
            )
            await asyncio.wait_for(started.wait(), 2)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            assert attempts == 1

    with caplog.at_level(logging.INFO, logger="app.llm.client"):
        asyncio.run(verify())
    assert "status=cancelled" in caplog.text
    assert "earlier_attempt_may_be_billable=True" in caplog.text


def test_partial_or_malformed_usage_keeps_the_valid_output() -> None:
    async def handle(request: httpx2.Request) -> httpx2.Response:
        body = response().json()
        body["usage"] = {"input_tokens": "bad", "output_tokens": 40}
        return httpx2.Response(200, json=body, headers={"x-request-id": "partial-usage"})

    async def verify() -> None:
        async with client_for(handle) as client:
            result = await client.generate_text("x", model="test", max_output_tokens=32)
            assert result.output == "answer"
            assert result.metadata == CallMetadata(
                model="test-snapshot", attempts=1, request_id="partial-usage", output_tokens=40
            )

    asyncio.run(verify())


def test_overflowing_price_keeps_the_valid_output() -> None:
    async def handle(request: httpx2.Request) -> httpx2.Response:
        return response()

    async def verify() -> None:
        rates = ModelRates(Decimal("9e999999"), Decimal(1), Decimal(4))
        async with client_for(handle, rates=rates) as client:
            result = await client.generate_text("x", model="test", max_output_tokens=32)
        assert result.output == "answer"
        assert result.metadata.input_tokens == 100
        assert result.metadata.estimated_cost_usd is None

    asyncio.run(verify())


def test_total_deadline_stops_a_hung_request() -> None:
    attempts = 0

    async def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        await asyncio.Future()
        raise AssertionError("Timed-out request returned")

    async def verify() -> None:
        retry = RetryPolicy(max_attempts=3, attempt_timeout=5, total_timeout=0.1)
        async with client_for(handle, retry=retry) as client:
            with pytest.raises(LLMError) as caught:
                await client.generate_text("x", model="test", max_output_tokens=32)
            assert caught.value.kind == "deadline"
            assert caught.value.metadata.attempts == attempts == 1

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("mime", "body"),
    [("text/html", "<html>"), ("application/json", "{"), ("application/json", "{}")],
)
def test_invalid_success_envelope(mime: str, body: str) -> None:
    async def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": mime, "x-request-id": "bad-success"}, text=body
        )

    async def verify() -> None:
        async with client_for(handle) as client:
            with pytest.raises(LLMError) as caught:
                await client.generate_text("x", model="test", max_output_tokens=32)
            assert caught.value.kind == "invalid_output"
            assert caught.value.metadata.request_id == "bad-success"
            assert caught.value.metadata.attempts == 1

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("headers", "failure"),
    [({"x-should-retry": "false"}, "provider"), ({"retry-after-ms": "120000"}, "deadline")],
)
def test_provider_retry_hints(headers: dict[str, str], failure: str) -> None:
    async def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, headers=headers, json={"error": {"message": "unavailable"}})

    async def verify() -> None:
        async with client_for(handle) as client:
            with pytest.raises(LLMError) as caught:
                await client.generate_text("x", model="test", max_output_tokens=32)
            assert caught.value.kind == failure and caught.value.metadata.attempts == 1

    asyncio.run(verify())


def test_fake_is_fifo_and_validates_structured_output() -> None:
    fake = FakeLLMClient(["answer", '{"detail":{"note":null}}', "{}"])
    client: LLMClient = fake

    async def verify() -> None:
        assert (
            await client.generate_text("a", model="test", max_output_tokens=32)
        ).output == "answer"
        result = await client.generate_structured(
            "b", Diagnosis, model="test", max_output_tokens=32
        )
        assert result.output.detail.note is None
        with pytest.raises(LLMError, match="invalid_output"):
            await client.generate_structured("c", Diagnosis, model="test", max_output_tokens=32)
        with pytest.raises(AssertionError, match="No scripted"):
            await client.generate_text("d", model="test", max_output_tokens=32)

    asyncio.run(verify())
    assert [call.prompt for call in fake.calls] == ["a", "b", "c", "d"]


def test_real_and_fake_reject_coercible_structured_output() -> None:
    payload = '{"count":"1"}'

    async def handle(request: httpx2.Request) -> httpx2.Response:
        return response(payload)

    async def verify() -> None:
        async with client_for(handle) as real:
            for client in (real, FakeLLMClient([payload])):
                with pytest.raises(LLMError, match="invalid_output"):
                    await client.generate_structured("x", Count, model="test", max_output_tokens=32)

    asyncio.run(verify())


def test_model_rates_come_from_json() -> None:
    assert parse_model_rates("") == {}
    rates = parse_model_rates('{"m": {"input": 1.25, "cached_input": 0.125, "output": 10}}')
    assert rates == {"m": ModelRates(Decimal("1.25"), Decimal("0.125"), Decimal("10"))}


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        "not json",
        '{"m": {"input": 1}}',
        '{"m": {"input": -1, "cached_input": 0, "output": 0}}',
    ],
)
def test_bad_model_rates_are_rejected(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_model_rates(raw)


def test_a_failed_call_is_logged_at_warning_with_its_kind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cloud Run drops INFO, so a failure must log at WARNING to be diagnosable."""

    async def handle(request: httpx2.Request) -> httpx2.Response:
        return response('{"detail":', status="incomplete")

    async def verify() -> None:
        async with client_for(handle) as client:
            with pytest.raises(LLMError):
                await client.generate_text("private prompt", model="test", max_output_tokens=90)

    with caplog.at_level(logging.WARNING, logger="app.llm.client"):
        asyncio.run(verify())
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("status=incomplete" in message for message in warnings)
    assert any("LLM reply incomplete" in message for message in warnings)
    assert "private" not in caplog.text


def two_messages(first: dict[str, object], second: dict[str, object]) -> httpx2.Response:
    """A reply with two assistant messages (GPT-5 models may send a preamble first)."""
    base = response()
    body = base.json()
    body["output"] = [
        {
            "id": f"msg_{n}",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": item.pop("text"), "annotations": []}],
            **item,
        }
        for n, item in enumerate((dict(first), dict(second)))
    ]
    return httpx2.Response(200, headers=base.headers, json=body)


def test_a_commentary_preamble_is_not_part_of_the_structured_reply() -> None:
    async def handle(request: httpx2.Request) -> httpx2.Response:
        return two_messages(
            {"text": "Let me check the logs first.", "phase": "commentary"},
            {"text": '{"count":3}', "phase": "final_answer"},
        )

    async def verify() -> None:
        async with client_for(handle) as client:
            result = await client.generate_structured(
                "x", Count, model="test", max_output_tokens=32
            )
            assert result.output == Count(count=3)

    asyncio.run(verify())


def test_a_split_reply_uses_the_part_that_fits_the_schema() -> None:
    async def handle(request: httpx2.Request) -> httpx2.Response:
        return two_messages({"text": "Checking."}, {"text": '{"count":3}'})

    async def verify() -> None:
        async with client_for(handle) as client:
            result = await client.generate_structured(
                "x", Count, model="test", max_output_tokens=32
            )
            assert result.output == Count(count=3)

    asyncio.run(verify())


def test_a_reply_that_fits_no_schema_logs_why_without_its_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handle(request: httpx2.Request) -> httpx2.Response:
        return response('{"count":"private"}')

    async def verify() -> None:
        async with client_for(handle) as client:
            with pytest.raises(LLMError, match="invalid_output"):
                await client.generate_structured("x", Count, model="test", max_output_tokens=32)

    with caplog.at_level(logging.WARNING, logger="app.llm.client"):
        asyncio.run(verify())
    assert "LLM reply did not match Count: parts=1 problem=int_type at count" in caplog.text
    assert "status=invalid_output" in caplog.text
    assert "private" not in caplog.text


def test_the_first_part_that_fits_wins_so_a_tool_request_is_not_lost(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """GPT-5 can put a tool request in the commentary, then answer as if it had returned."""

    async def handle(request: httpx2.Request) -> httpx2.Response:
        return two_messages(
            {"text": '{"count":1}', "phase": "commentary"},
            {"text": '{"count":2}', "phase": "final_answer"},
        )

    async def verify() -> None:
        async with client_for(handle) as client:
            result = await client.generate_structured(
                "x", Count, model="test", max_output_tokens=32
            )
            assert result.output == Count(count=1)

    with caplog.at_level(logging.WARNING, logger="app.llm.client"):
        asyncio.run(verify())
    assert "LLM reply came in 2 parts; used part 1 for Count" in caplog.text

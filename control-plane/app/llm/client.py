"""Shared asynchronous text and structured generation for control-plane agents."""

import asyncio
import json
import logging
import math
import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, DecimalException
from email.utils import parsedate_to_datetime
from typing import Any, Literal, Protocol

from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, AsyncOpenAI, omit
from openai.types.responses import Response, ResponseTextConfigParam
from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)
type FailureKind = Literal[
    "configuration", "provider", "deadline", "refused", "incomplete", "invalid_output"
]


@dataclass(frozen=True)
class ModelRates:
    input_per_million: Decimal
    cached_input_per_million: Decimal
    output_per_million: Decimal

    def __post_init__(self) -> None:
        rates = (self.input_per_million, self.cached_input_per_million, self.output_per_million)
        if any(not rate.is_finite() or rate < 0 for rate in rates):
            raise ValueError("Model rates must be finite and nonnegative")


@dataclass(frozen=True)
class CallMetadata:
    model: str
    attempts: int
    request_id: str | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    estimated_cost_usd: Decimal | None = None
    earlier_attempt_may_be_billable: bool = False


@dataclass(frozen=True)
class LLMResult[T]:
    output: T
    metadata: CallMetadata


class LLMError(Exception):
    def __init__(self, kind: FailureKind, metadata: CallMetadata) -> None:
        super().__init__(f"LLM call failed: {kind}")
        self.kind = kind
        self.metadata = metadata


class LLMClient(Protocol):
    async def generate_text(
        self, prompt: str, *, model: str, max_output_tokens: int, instructions: str | None = None
    ) -> LLMResult[str]: ...

    async def generate_structured[T: BaseModel](
        self,
        prompt: str,
        schema: type[T],
        *,
        model: str,
        max_output_tokens: int,
        instructions: str | None = None,
    ) -> LLMResult[T]: ...


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    attempt_timeout: float = 15.0
    total_timeout: float = 30.0

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or self.max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        for timeout in (self.attempt_timeout, self.total_timeout):
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("Timeouts must be finite and positive")


def parse_model_rates(raw: str) -> dict[str, ModelRates]:
    """``LLM_MODEL_RATES``: a JSON object of model name to USD per million tokens
    (``input``, ``cached_input``, ``output``). Empty means no prices, so no cost estimates."""
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TypeError
        return {
            str(model): ModelRates(
                Decimal(str(prices["input"])),
                Decimal(str(prices["cached_input"])),
                Decimal(str(prices["output"])),
            )
            for model, prices in data.items()
        }
    except (TypeError, KeyError, ValueError, DecimalException) as error:
        raise ValueError(
            "LLM_MODEL_RATES must map each model to input, cached_input and output prices"
        ) from error


def strict_format(schema: type[BaseModel]) -> ResponseTextConfigParam:
    definition = schema.model_json_schema()

    def validate(node: Any) -> None:
        if not isinstance(node, dict):
            return
        if "default" in node:
            raise ValueError("Structured output fields cannot have defaults")
        if node.get("type") == "object":
            properties = node.get("properties", {})
            if node.get("additionalProperties") is not False or set(properties) != set(
                node.get("required", ())
            ):
                raise ValueError("Structured output objects require all fields and forbid extras")
        for key in ("properties", "$defs"):
            for value in node.get(key, {}).values():
                validate(value)
        for branch in node.get("anyOf", ()):
            validate(branch)
        validate(node.get("items"))

    if definition.get("type") != "object":
        raise ValueError("Structured output requires an object model")
    validate(definition)
    return {
        "format": {"type": "json_schema", "name": "result", "strict": True, "schema": definition}
    }


def retry_after(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            return max(0.0, (date - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0
    return max(0.0, seconds) if math.isfinite(seconds) else 0.0


def is_retryable(error: APIError) -> bool:
    if isinstance(error, APIConnectionError):
        return True
    if not isinstance(error, APIStatusError):
        return False
    if error.response.headers.get("x-should-retry", "").lower() == "false":
        return False
    if error.status_code == 429:
        return error.code not in {"insufficient_quota", "billing_hard_limit_reached"}
    return error.status_code == 408 or 500 <= error.status_code < 600


class OpenAILLMClient:
    def __init__(
        self,
        *,
        sdk: AsyncOpenAI | None = None,
        api_key: str | None = None,
        rates: Mapping[str, ModelRates] | None = None,
        retry: RetryPolicy = RetryPolicy(),
        reasoning_effort: str | None = None,
    ) -> None:
        self._owns_sdk = sdk is None
        # Sent only when set: reasoning models think less (and answer faster) at "low", but a
        # model without reasoning rejects the parameter.
        self._reasoning: Any = {"effort": reasoning_effort} if reasoning_effort else omit
        self._sdk = sdk if sdk is not None else AsyncOpenAI(api_key=api_key, max_retries=0)
        self._rates = dict(rates or {})
        self._retry = retry

    async def aclose(self) -> None:
        if self._owns_sdk:
            await self._sdk.close()

    async def generate_text(
        self, prompt: str, *, model: str, max_output_tokens: int, instructions: str | None = None
    ) -> LLMResult[str]:
        return await self._generate(
            prompt, model, max_output_tokens, instructions, None, self._parse_text
        )

    async def generate_structured[T: BaseModel](
        self,
        prompt: str,
        schema: type[T],
        *,
        model: str,
        max_output_tokens: int,
        instructions: str | None = None,
    ) -> LLMResult[T]:
        return await self._generate(
            prompt,
            model,
            max_output_tokens,
            instructions,
            schema,
            lambda parts, metadata: self._parse_structured(parts, metadata, schema),
        )

    async def _generate[T](
        self,
        prompt: str,
        model: str,
        max_output_tokens: int,
        instructions: str | None,
        schema: type[BaseModel] | None,
        parse: Callable[[list[str], CallMetadata], T],
    ) -> LLMResult[T]:
        loop = asyncio.get_running_loop()
        started = loop.time()
        metadata = CallMetadata(model=model, attempts=0)
        status = "error"

        def report(latest: CallMetadata) -> None:
            nonlocal metadata
            metadata = latest

        try:
            if not model.strip() or type(max_output_tokens) is not int or max_output_tokens < 1:
                raise LLMError("configuration", metadata)
            try:
                format_config = strict_format(schema) if schema is not None else None
            except (TypeError, ValueError, RuntimeError):
                raise LLMError("configuration", metadata) from None
            response, metadata = await self._request(
                prompt,
                model,
                max_output_tokens,
                instructions,
                format_config,
                started + self._retry.total_timeout,
                report,
            )
            try:
                parts = self._completed_text(response, metadata)
            except (AttributeError, TypeError):
                raise LLMError("invalid_output", metadata) from None
            output = parse(parts, metadata)
            status = "completed"
            return LLMResult(output, metadata)
        except LLMError as error:
            metadata = error.metadata
            status = error.kind
            raise
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            # Failures at WARNING so they show in Cloud Run's logs (INFO doesn't).
            log.log(
                logging.INFO if status == "completed" else logging.WARNING,
                "LLM status=%s model=%s attempts=%d request_id=%s elapsed_ms=%.1f "
                "input_tokens=%s cached_input_tokens=%s output_tokens=%s estimated_cost_usd=%s "
                "earlier_attempt_may_be_billable=%s",
                status,
                metadata.model,
                metadata.attempts,
                metadata.request_id,
                (loop.time() - started) * 1000,
                metadata.input_tokens,
                metadata.cached_input_tokens,
                metadata.output_tokens,
                metadata.estimated_cost_usd,
                metadata.earlier_attempt_may_be_billable,
            )

    async def _request(
        self,
        prompt: str,
        model: str,
        max_output_tokens: int,
        instructions: str | None,
        format_config: ResponseTextConfigParam | None,
        deadline: float,
        report: Callable[[CallMetadata], None],
    ) -> tuple[Response, CallMetadata]:
        loop = asyncio.get_running_loop()
        may_be_billable = False
        metadata = CallMetadata(model=model, attempts=0)
        for attempt in range(1, self._retry.max_attempts + 1):
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise LLMError("deadline", metadata)
            timeout = min(remaining, self._retry.attempt_timeout)
            metadata = CallMetadata(model, attempt, earlier_attempt_may_be_billable=may_be_billable)
            report(metadata)
            wait = 0.0
            failure: FailureKind = "provider"
            try:
                async with asyncio.timeout(timeout):
                    client = self._sdk.with_options(timeout=timeout, max_retries=0)
                    raw = await client.responses.with_raw_response.create(
                        model=model,
                        input=prompt,
                        instructions=instructions,
                        max_output_tokens=max_output_tokens,
                        store=False,
                        service_tier="default",
                        reasoning=self._reasoning,
                        text=format_config if format_config is not None else omit,
                    )
                metadata = CallMetadata(
                    model, attempt, raw.request_id, earlier_attempt_may_be_billable=may_be_billable
                )
                report(metadata)
                try:
                    response = raw.parse()
                    if (
                        not isinstance(response, Response)
                        or not isinstance(response.model, str)
                        or not response.model
                        or not isinstance(response.status, str)
                        or not isinstance(response.output, list)
                    ):
                        raise LLMError("invalid_output", metadata)
                    return response, self._metadata(
                        response, attempt, raw.request_id, may_be_billable
                    )
                except (AttributeError, TypeError, ValueError):
                    raise LLMError("invalid_output", metadata) from None
            except TimeoutError:
                failure = "deadline"
                may_be_billable = True
            except asyncio.CancelledError:
                report(CallMetadata(model, attempt, earlier_attempt_may_be_billable=True))
                raise
            except APIError as error:
                if isinstance(error, APITimeoutError):
                    failure = "deadline"
                if isinstance(error, APIStatusError):
                    # OpenAI's own classification, never its message (it can quote the prompt).
                    log.warning(
                        "LLM provider error: http_status=%s code=%s type=%s param=%s",
                        error.status_code,
                        error.code,
                        error.type,
                        error.param,
                    )
                request_id = error.request_id if isinstance(error, APIStatusError) else None
                may_be_billable |= isinstance(error, APIConnectionError) or (
                    isinstance(error, APIStatusError)
                    and (error.status_code == 408 or error.status_code >= 500)
                )
                metadata = CallMetadata(
                    model, attempt, request_id, earlier_attempt_may_be_billable=may_be_billable
                )
                if not is_retryable(error):
                    raise LLMError(failure, metadata) from None
                if isinstance(error, APIStatusError):
                    headers = error.response.headers
                    milliseconds = headers.get("retry-after-ms")
                    try:
                        delay_ms = float(milliseconds) if milliseconds is not None else -1
                    except ValueError:
                        delay_ms = -1
                    wait = (
                        delay_ms / 1000
                        if math.isfinite(delay_ms) and delay_ms >= 0
                        else retry_after(headers.get("Retry-After"))
                    )
            metadata = CallMetadata(
                model, attempt, metadata.request_id, earlier_attempt_may_be_billable=may_be_billable
            )
            report(metadata)
            if attempt == self._retry.max_attempts:
                raise LLMError(failure, metadata)
            wait = max(wait, random.uniform(0, min(0.25 * 2 ** min(attempt - 1, 4), 2.0)))
            if wait >= deadline - loop.time():
                raise LLMError("deadline", metadata)
            await asyncio.sleep(wait)
        raise AssertionError("Retry policy must permit at least one attempt")

    @staticmethod
    def _parse_text(parts: list[str], metadata: CallMetadata) -> str:
        output = "".join(parts)
        if not output.strip():
            raise LLMError("invalid_output", metadata)
        return output

    @staticmethod
    def _parse_structured[T: BaseModel](
        parts: list[str], metadata: CallMetadata, schema: type[T]
    ) -> T:
        # Usually one part. GPT-5 models can split a reply into a "commentary" message and a
        # "final_answer" message, and an agent's tool request can sit in the commentary with a
        # final answer written as if the tool had already returned. The first part that fits the
        # schema is the decision made first, so it wins; the rest is dropped. Then all parts
        # joined, in case one reply was split mid-text. The reply's text is never logged.
        candidates = [*parts, "".join(parts)] if len(parts) > 1 else parts
        problem = "no text"
        for index, candidate in enumerate(candidates):
            if not candidate.strip():
                continue
            try:
                output = schema.model_validate_json(candidate, strict=True)
            except ValidationError as error:
                first = error.errors()[0]
                problem = f"{first['type']} at {'.'.join(map(str, first['loc'])) or 'root'}"
                continue
            if len(parts) > 1:
                log.warning(
                    "LLM reply came in %d parts; used part %d for %s",
                    len(parts),
                    index + 1,
                    schema.__name__,
                )
            return output
        log.warning(
            "LLM reply did not match %s: parts=%d problem=%s output_tokens=%s",
            schema.__name__,
            len(parts),
            problem,
            metadata.output_tokens,
        )
        raise LLMError("invalid_output", metadata)

    @staticmethod
    def _completed_text(response: Response, metadata: CallMetadata) -> list[str]:
        parts: list[str] = []
        for item in response.output:
            if item.type != "message":
                continue
            for content in item.content:
                if content.type == "refusal":
                    raise LLMError("refused", metadata)
                if content.type == "output_text":
                    if not isinstance(content.text, str):
                        raise LLMError("invalid_output", metadata)
                    parts.append(content.text)
        if response.status == "incomplete" or response.incomplete_details is not None:
            details = response.incomplete_details
            log.warning(
                "LLM reply incomplete: reason=%s output_tokens=%s",
                details.reason if details is not None else None,
                metadata.output_tokens,
            )
            raise LLMError("incomplete", metadata)
        if response.status != "completed" or response.error is not None:
            raise LLMError("provider", metadata)
        return parts

    def _metadata(
        self, response: Response, attempts: int, request_id: str | None, may_be_billable: bool
    ) -> CallMetadata:
        def token_count(value: object) -> int | None:
            return (
                value
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0
                else None
            )

        usage = getattr(response, "usage", None)
        input_tokens = token_count(getattr(usage, "input_tokens", None))
        output_tokens = token_count(getattr(usage, "output_tokens", None))
        details = getattr(usage, "input_tokens_details", None)
        cached = token_count(getattr(details, "cached_tokens", None))
        if cached is not None and input_tokens is not None and cached > input_tokens:
            cached = None
        rates = self._rates.get(response.model)
        cost = None
        if (
            rates is not None
            and getattr(response, "service_tier", None) in (None, "default")
            and input_tokens is not None
            and output_tokens is not None
            and cached is not None
            and 0 <= cached <= input_tokens
            and output_tokens >= 0
        ):
            try:
                estimate = (
                    (input_tokens - cached) * rates.input_per_million
                    + cached * rates.cached_input_per_million
                    + output_tokens * rates.output_per_million
                ) / Decimal(1_000_000)
                if estimate.is_finite():
                    cost = estimate
            except DecimalException:
                # An unusable estimate must not discard the provider's output.
                pass
        return CallMetadata(
            response.model,
            attempts,
            request_id,
            input_tokens,
            cached,
            output_tokens,
            cost,
            may_be_billable,
        )

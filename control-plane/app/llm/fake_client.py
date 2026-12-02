"""FIFO fake implementing the real LLM client contract without an SDK transport."""

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from app.llm.client import CallMetadata, LLMError, LLMResult, strict_format


@dataclass(frozen=True)
class FakeCall:
    prompt: str
    model: str
    max_output_tokens: int
    instructions: str | None
    schema: type[BaseModel] | None


class FakeLLMClient:
    def __init__(self, replies: Iterable[str | LLMResult[str] | LLMError] = ()) -> None:
        self.replies = deque(replies)
        self.calls: list[FakeCall] = []

    def _next(self, call: FakeCall) -> LLMResult[str]:
        metadata = CallMetadata(call.model, attempts=0)
        if (
            not call.model.strip()
            or type(call.max_output_tokens) is not int
            or call.max_output_tokens < 1
        ):
            raise LLMError("configuration", metadata)
        if call.schema is not None:
            try:
                strict_format(call.schema)
            except (TypeError, ValueError, RuntimeError):
                raise LLMError("configuration", metadata) from None

        self.calls.append(call)
        if not self.replies:
            raise AssertionError("No scripted LLM response remains")
        reply = self.replies.popleft()
        if isinstance(reply, LLMError):
            raise reply
        if isinstance(reply, str):
            reply = LLMResult(reply, CallMetadata(call.model, attempts=1))
        if not reply.output.strip():
            raise LLMError("invalid_output", reply.metadata)
        return reply

    async def generate_text(
        self, prompt: str, *, model: str, max_output_tokens: int, instructions: str | None = None
    ) -> LLMResult[str]:
        return self._next(FakeCall(prompt, model, max_output_tokens, instructions, None))

    async def generate_structured[T: BaseModel](
        self,
        prompt: str,
        schema: type[T],
        *,
        model: str,
        max_output_tokens: int,
        instructions: str | None = None,
    ) -> LLMResult[T]:
        reply = self._next(FakeCall(prompt, model, max_output_tokens, instructions, schema))
        try:
            return LLMResult(schema.model_validate_json(reply.output, strict=True), reply.metadata)
        except ValidationError:
            raise LLMError("invalid_output", reply.metadata) from None

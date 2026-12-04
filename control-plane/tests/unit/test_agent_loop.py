import asyncio
import json
from dataclasses import replace
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from app.llm.agent_loop import AgentConfig, AgentLoop, AgentTool, StepState
from app.llm.client import CallMetadata, LLMError, LLMResult
from app.llm.fake_client import FakeLLMClient
from app.llm.step_recorder import DatabaseStepRecorder


class FakeClock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


class Journal:
    def __init__(self) -> None:
        self.steps: list[StepState] = []

    async def record(self, step: StepState) -> None:
        self.steps.append(step)


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    query: str


def reply(*calls: tuple[str, str], message: str = "done", tokens: int = 10) -> LLMResult[str]:
    return LLMResult(
        json.dumps(
            {
                "message": message,
                "tool_calls": [{"name": name, "arguments": args} for name, args in calls],
            }
        ),
        CallMetadata("test", 1, input_tokens=tokens, output_tokens=2),
    )


def config(*tools: AgentTool, **changes: Any) -> AgentConfig:
    return replace(
        AgentConfig(
            run_id=1,
            agent="investigator",
            system_prompt="Investigate using saved evidence",
            run_context={"alert": "orders errors"},
            tools=tools,
            model="test",
            token_budget=1000,
        ),
        **changes,
    )


def test_completion_and_immutable_step_snapshots() -> None:
    journal = Journal()
    client = FakeLLMClient([reply(message="All healthy")])
    result = asyncio.run(AgentLoop(client, journal, clock=FakeClock()).run(config()))
    assert result.stop_reason == "completed"
    assert result.message == "All healthy"
    assert result.tokens_used == 12 and result.tool_calls == 0
    assert [s.phase for s in journal.steps] == [
        "started",
        "model_requested",
        "model_returned",
        "stopped",
    ]
    # Each step stores only the entries it added: the context, then the model's reply.
    assert len(json.loads(journal.steps[0].snapshot)["added"]) == 1
    assert json.loads(journal.steps[1].snapshot)["added"] == []
    assert json.loads(journal.steps[2].snapshot)["added"][0]["message"] == "All healthy"
    assert json.loads(journal.steps[-1].snapshot)["added"] == []
    assert (journal.steps[2].tool, journal.steps[2].summary) == ("model", "All healthy")
    assert json.loads(journal.steps[-1].snapshot)["stop_reason"] == "completed"
    assert [s.sequence for s in journal.steps] == [1, 2, 3, 4]
    assert all(s.run_id == 1 and s.loop_id == result.loop_id for s in journal.steps)
    assert "Investigate using saved evidence" in (client.calls[0].instructions or "")


def test_multiple_rounds_and_tools_record_before_execution() -> None:
    journal = Journal()
    seen: list[str] = []

    async def search(args: BaseModel) -> Any:
        assert journal.steps[-1].phase == "tool_requested"
        seen.append(args.model_dump()["query"])
        return [{"id": 42}]

    tool = AgentTool("search", "Find evidence", Arguments, search)
    client = FakeLLMClient(
        [
            reply(("search", '{"query":"pool"}'), ("search", '{"query":"deploy"}')),
            reply(("search", '{"query":"config"}')),
            reply(message="Evidence 42 identifies the issue"),
        ]
    )
    result = asyncio.run(AgentLoop(client, journal).run(config(tool)))
    assert result.stop_reason == "completed" and result.tool_calls == 3
    assert result.tokens_used == 36
    assert seen == ["pool", "deploy", "config"]
    second_prompt = json.loads(client.calls[1].prompt)
    assert second_prompt["tools"][0]["parameters"]["properties"]["query"]["type"] == "string"
    assert second_prompt["conversation"][-1]["result"] == {"output": [{"id": 42}]}
    assert sum(s.phase == "tool_returned" for s in journal.steps) == 3
    assert sum(s.metadata is not None for s in journal.steps) == 3


def test_tool_limit_stops_mid_batch_at_exactly_ten_then_asks_for_a_final_answer() -> None:
    executed: list[str] = []

    def search(query: str) -> str:
        executed.append(query)
        return "ok"

    tool = AgentTool.from_sync("search", "Search", Arguments, search)
    client = FakeLLMClient(
        [reply(*[("search", '{"query":"pool"}')] * 11), reply(message="The pool is full.")]
    )
    journal = Journal()
    result = asyncio.run(AgentLoop(client, journal).run(config(tool)))
    # Runs 54 to 57: triage always used its reads and never got to say what it found.
    assert result.stop_reason == "completed" and result.message == "The pool is full."
    assert result.tool_calls == 10 and len(executed) == 10 and len(client.calls) == 2
    sent = json.loads(client.calls[1].prompt)["conversation"]
    assert sent[-2]["result"] == {"error": "Skipped: no tool calls remain"}
    assert sent[-1]["content"].startswith("No tool calls remain.")
    # Tool steps carry the tool's name and a one-line result for the timeline.
    returned = [s for s in journal.steps if s.phase == "tool_returned"]
    assert {(s.tool, s.summary) for s in returned} == {("search", "ok")}


def test_asking_for_tools_after_the_limit_stops_without_running_them() -> None:
    executed: list[str] = []
    tool = AgentTool.from_sync("search", "Search", Arguments, lambda query: executed.append(query))
    more = reply(*[("search", '{"query":"pool"}')] * 11)
    client = FakeLLMClient([more, more])
    result = asyncio.run(AgentLoop(client, Journal()).run(config(tool)))
    assert result.stop_reason == "tool_limit" and len(executed) == 10 and len(client.calls) == 2


def test_invalid_calls_return_errors_and_count_toward_limit() -> None:
    executed: list[str] = []
    tool = AgentTool.from_sync("search", "Search", Arguments, lambda query: executed.append(query))
    client = FakeLLMClient(
        [
            reply(
                ("forbidden", "{}"),
                ("search", "not json"),
                ("search", '{"query":1}'),
                ("search", '{"query":"x","run_id":2}'),
            ),
            reply(),
        ]
    )
    result = asyncio.run(AgentLoop(client, Journal()).run(config(tool)))
    assert result.stop_reason == "completed" and result.tool_calls == 4
    assert executed == []
    transcript = json.loads(client.calls[1].prompt)["conversation"]
    assert all("error" in entry["result"] for entry in transcript if entry["role"] == "tool")


def test_timeout_after_tool_without_sleeping() -> None:
    clock = FakeClock()

    async def search(args: BaseModel) -> str:
        clock.now = 300
        return "saved result"

    client = FakeLLMClient([reply(("search", '{"query":"pool"}'), ("search", "{}"))])
    journal = Journal()
    result = asyncio.run(
        AgentLoop(client, journal, clock=clock).run(
            config(AgentTool("search", "Search", Arguments, search))
        )
    )
    assert result.stop_reason == "timeout" and result.tool_calls == 1
    assert journal.steps[-2].phase == "tool_returned"
    assert json.loads(journal.steps[-1].snapshot)["elapsed_seconds"] == 300


def test_timeout_after_model_prevents_dispatch() -> None:
    clock = FakeClock()

    class SlowClient(FakeLLMClient):
        def _next(self, call: Any) -> LLMResult[str]:
            clock.now = 300
            return super()._next(call)

    client = SlowClient([reply(("search", "{}"))])
    result = asyncio.run(AgentLoop(client, Journal(), clock=clock).run(config()))
    assert result.stop_reason == "timeout" and result.tool_calls == 0


@pytest.mark.parametrize("budget", [12, 13, 24])
def test_token_budget_counts_input_and_output_and_caps_next_request(budget: int) -> None:
    tool = AgentTool.from_sync("search", "Search", Arguments, lambda query: "ok")
    client = FakeLLMClient(
        [
            reply(("search", '{"query":"pool"}')),
            reply(("search", '{"query":"pool"}')),
        ]
    )
    result = asyncio.run(AgentLoop(client, Journal()).run(config(tool, token_budget=budget)))
    assert result.stop_reason == "token_budget"
    assert result.tool_calls == (0 if budget == 12 else 1)
    assert result.tokens_used == (12 if budget == 12 else 24)
    assert client.calls[-1].max_output_tokens == (12 if budget == 12 else budget - 12)


def test_missing_usage_stops_without_executing_tools() -> None:
    client = FakeLLMClient([reply(("search", "{}")).output])
    result = asyncio.run(AgentLoop(client, Journal()).run(config()))
    assert result.stop_reason == "usage_unavailable" and result.tool_calls == 0


def test_growing_transcript_overshoots_budget_on_return_and_stops() -> None:
    executed: list[str] = []
    tool = AgentTool.from_sync("search", "Search", Arguments, lambda query: executed.append(query))
    client = FakeLLMClient(
        [
            reply(("search", '{"query":"first"}'), tokens=10),  # 12 total; 38 remain.
            reply(("search", '{"query":"must not execute"}'), tokens=45),  # 59 total.
            reply(message="must not be requested"),
        ]
    )
    journal = Journal()
    result = asyncio.run(
        AgentLoop(client, journal, clock=FakeClock()).run(
            config(tool, token_budget=50, max_output_tokens=100)
        )
    )
    assert result.stop_reason == "token_budget" and result.tokens_used == 59
    assert len(client.calls) == 2 and len(client.replies) == 1
    assert [call.max_output_tokens for call in client.calls] == [50, 38]
    assert len(client.calls[1].prompt) > len(client.calls[0].prompt)
    assert executed == ["first"] and result.tool_calls == 1
    assert journal.steps[-2].phase == "model_returned"
    returned = json.loads(journal.steps[-2].snapshot)
    assert returned["tokens_used"] == 59
    assert returned["metadata"]["input_tokens"] == 45
    assert returned["metadata"]["output_tokens"] == 2
    assert returned["added"][-1]["tool_calls"][0]["arguments"] == ('{"query":"must not execute"}')
    assert json.loads(journal.steps[-1].snapshot)["stop_reason"] == "token_budget"


@pytest.mark.parametrize(
    "response",
    [
        "malformed",
        '{"message":"x","tool_calls":[{"name":"search"}]}',
        LLMError("provider", CallMetadata("test", 1, input_tokens=5, output_tokens=2)),
    ],
)
def test_bad_envelope_or_provider_error_stops_cleanly(response: str | LLMError) -> None:
    journal = Journal()
    result = asyncio.run(AgentLoop(FakeLLMClient([response]), journal).run(config()))
    assert result.stop_reason == "llm_error"
    assert journal.steps[-2].phase == "model_error"


def test_tool_exception_is_sanitized_and_model_can_finish() -> None:
    async def broken(args: BaseModel) -> Any:
        raise RuntimeError("private connection credentials")

    client = FakeLLMClient([reply(("search", '{"query":"x"}')), reply()])
    result = asyncio.run(
        AgentLoop(client, Journal()).run(config(AgentTool("search", "Search", Arguments, broken)))
    )
    assert result.stop_reason == "completed"
    assert "private connection" not in result.conversation
    assert "Tool execution failed" in client.calls[1].prompt


def test_recorder_failure_prevents_tool_dispatch() -> None:
    class FailedJournal(Journal):
        async def record(self, step: StepState) -> None:
            if step.phase == "tool_requested":
                raise RuntimeError("journal unavailable")
            await super().record(step)

    seen: list[str] = []
    tool = AgentTool.from_sync("search", "Search", Arguments, lambda query: seen.append(query))
    with pytest.raises(RuntimeError, match="journal unavailable"):
        asyncio.run(
            AgentLoop(FakeLLMClient([reply(("search", '{"query":"pool"}'))]), FailedJournal()).run(
                config(tool)
            )
        )
    assert seen == []


@pytest.mark.parametrize(
    "changes",
    [
        {"max_tool_calls": 11},
        {"timeout_seconds": 301},
        {"token_budget": 0},
        {"timeout_seconds": float("nan")},
        {"max_tool_calls": True},
    ],
)
def test_invalid_limits_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        config(**changes)


def test_cancellation_records_pending_tool_and_propagates() -> None:
    async def scenario() -> None:
        entered = asyncio.Event()

        async def pending(args: BaseModel) -> Any:
            entered.set()
            await asyncio.Event().wait()

        journal = Journal()
        client = FakeLLMClient([reply(("search", '{"query":"x"}'))])
        task = asyncio.create_task(
            AgentLoop(client, journal).run(
                config(AgentTool("search", "Search", Arguments, pending))
            )
        )
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert journal.steps[-2].phase == "tool_requested"
        assert journal.steps[-1].phase == "cancelled"

    asyncio.run(scenario())


def test_database_recorder_allocates_steps_and_commits_snapshots() -> None:
    from unittest.mock import MagicMock

    sessions = MagicMock()
    db = sessions.begin.return_value.__enter__.return_value
    db.scalar.return_value = 7
    step = StepState(
        1,
        "investigator",
        "loop-id",
        2,
        "model_returned",
        '{"message":"ok"}',
        CallMetadata("test", 1, input_tokens=10, output_tokens=2),
    )
    asyncio.run(DatabaseStepRecorder(sessions).record(step))
    row = db.add.call_args.args[0]
    assert row.step_number == 8 and row.run_id == 1
    assert (row.tool, row.result_summary) == ("agent_loop:model_returned", "model_returned")
    assert row.args == {
        "phase": "model_returned",
        "loop_id": "loop-id",
        "sequence": 2,
        "state": {"message": "ok"},
    }
    assert row.tokens_in == 10 and row.tokens_out == 2
    assert db.get.call_args.kwargs == {"with_for_update": True}
    sessions.begin.return_value.__exit__.assert_called_once_with(None, None, None)


def test_database_recorder_rejects_missing_run() -> None:
    from unittest.mock import MagicMock

    sessions = MagicMock()
    db = sessions.begin.return_value.__enter__.return_value
    db.get.return_value = None
    with pytest.raises(ValueError, match="Run not found"):
        asyncio.run(
            DatabaseStepRecorder(sessions).record(
                StepState(1, "investigator", "loop-id", 1, "started", "{}")
            )
        )
    db.add.assert_not_called()


def test_database_recorder_writes_the_timeline_columns() -> None:
    from unittest.mock import MagicMock

    sessions = MagicMock()
    db = sessions.begin.return_value.__enter__.return_value
    db.scalar.return_value = 0
    step = StepState(
        1, "investigator", "loop", 5, "tool_returned", "{}", tool="search_logs", summary="3 rows"
    )
    asyncio.run(DatabaseStepRecorder(sessions).record(step))
    row = db.add.call_args.args[0]
    assert (row.agent, row.tool, row.result_summary) == ("investigator", "search_logs", "3 rows")


@pytest.mark.parametrize(
    ("message", "line"),
    [
        (r'{"status":"inconclusive","reasoning":"Logs were empty.\nMore."}', "Logs were empty."),
        ('{"severity":"high","summary":"Orders is failing."}', "Orders is failing."),
        ("Checking Orders first.", "Checking Orders first."),
        ('{"status":"resolved"}', "finished"),
    ],
)
def test_the_timeline_shows_a_json_handoffs_plain_words(message: str, line: str) -> None:
    from app.llm.agent_loop import AgentReply, _rationale

    assert _rationale(AgentReply(message=message, tool_calls=[])) == line

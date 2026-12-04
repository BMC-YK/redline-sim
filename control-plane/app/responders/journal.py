"""Writes a responder's model replies and tool calls as agent steps (FR-08).

The Live Console streams these steps to the trainee's feed (US-03). Only a real run's tools
carry a run id; with any other tools (unit tests, dry runs) nothing is journaled.
"""

import json
from uuid import uuid4

from app.llm.agent_loop import StepRecorder, StepState
from app.llm.client import CallMetadata
from app.responders.contracts import ResponderTools
from app.responders.tools import AsyncResponderTools


class StepJournal:
    def __init__(self, recorder: StepRecorder, tools: ResponderTools, agent: str) -> None:
        self.recorder = recorder
        self.agent = agent
        self.run_id = tools.tools.run_id if isinstance(tools, AsyncResponderTools) else None
        self.loop_id = uuid4().hex
        self.sequence = 0

    async def record(
        self, phase: str, tool: str, summary: str, metadata: CallMetadata | None = None
    ) -> None:
        if self.run_id is None:
            return
        self.sequence += 1
        await self.recorder.record(
            StepState(
                self.run_id,
                self.agent,
                self.loop_id,
                self.sequence,
                phase,
                json.dumps({"summary": summary}),
                metadata,
                tool,
                summary,
            )
        )

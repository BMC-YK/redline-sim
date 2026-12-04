"""Deterministic checks a generated scenario must pass (RL-49, FR-18, NFR-17).

``ScenarioDefinition`` already enforces the schema rules: exactly one fault from F1-F5 with its
settings in range, at most two decoys from D1-D4 with unique kinds, and an answer key whose fix
is the fault's own Command and that explains every decoy once. ``spec_problems`` adds the rules
the schema can't express. Each problem is a sentence the Red Director can act on when it
regenerates; a spec with any problem is rejected.
"""

import re
from collections.abc import Collection

from app.db.models import Difficulty
from app.scenarios.spec import EXPECTED_FIXES, ScenarioDefinition

MAX_ATTEMPTS = 3  # the first draft, then up to two regenerations (US-11)

DECOYS_BY_DIFFICULTY = {Difficulty.easy: 0, Difficulty.medium: 1, Difficulty.hard: 2}
MAX_TITLE_WORDS = 6

# Phrases the target logs for each fault. A decoy repeating one would look like the fault to
# the runbook and the agents, so it would change the drill's outcome, not just mislead.
FAULT_LOG_PHRASES = (
    "queuepool",
    "limit reached",
    "error calling",
    "timeout calling",
    "memory usage high",
    "out of memory",
    "slow response",
    "connection refused",
    "redis",
)

# Words that name a fault's cause. In a title they give the answer away.
CAUSE_WORDS = {
    "f1_db_failure": ("pool", "database", "connection"),
    "f2_bad_deploy": ("config", "configuration", "broken", "rollback"),
    "f3_crash_loop": ("leak", "memory", "crash"),
    "f4_slow_dependency": ("dependency", "timeout", "fallback"),
    "f5_cache_outage": ("cache", "redis"),
}

# Internal identifiers (fault and decoy kinds, fix commands): never in text a trainee reads.
INTERNAL_NAME = re.compile(r"\b[a-z0-9]+(?:_[a-z0-9]+)+\b", re.IGNORECASE)


def spec_problems(
    spec: ScenarioDefinition, difficulty: Difficulty, existing_titles: Collection[str] = ()
) -> list[str]:
    """Why a schema-valid spec can't be used; empty when it passes every rule."""
    problems: list[str] = []
    expected = DECOYS_BY_DIFFICULTY[difficulty]
    if len(spec.decoys) != expected:
        problems.append(f"a {difficulty.value} scenario needs exactly {expected} decoy(s)")

    texts = {
        "title": spec.title,
        "alert_text": spec.alert_text,
        "learning_goal": spec.learning_goal,
        "true_cause": spec.answer_key.true_cause,
        **{
            f"{kind} explanation": text for kind, text in spec.answer_key.decoy_explanations.items()
        },
    }
    for decoy in spec.decoys:
        if decoy.kind in ("d1_noisy_warnings", "d4_misleading_alert"):
            texts[f"{decoy.kind} message"] = decoy.message
    for field, text in texts.items():
        if match := INTERNAL_NAME.search(text):
            problems.append(f"{field} uses the internal name {match.group(0)!r}; use plain words")

    title_words = re.findall(r"[a-z]+", spec.title.lower())
    if len(spec.title.split()) > MAX_TITLE_WORDS:
        problems.append(f"the title has more than {MAX_TITLE_WORDS} words")
    if revealed := [word for word in CAUSE_WORDS[spec.fault.kind] if word in title_words]:
        problems.append(f"the title gives the cause away ({', '.join(revealed)}); name a symptom")
    if spec.title.strip().lower() in {title.strip().lower() for title in existing_titles}:
        problems.append("the title is already used by another scenario")

    for decoy in spec.decoys:
        if decoy.kind == "d1_noisy_warnings":
            message = decoy.message.lower()
            if phrase := next((p for p in FAULT_LOG_PHRASES if p in message), None):
                problems.append(
                    f"the noisy warning repeats a fault's log phrase ({phrase!r}), so it would "
                    "change the drill instead of misleading"
                )
        elif decoy.kind == "d2_innocent_deploy":
            if "broken" in decoy.version.lower():
                problems.append("an innocent deploy can't use a broken version")
            if spec.fault.kind == "f2_bad_deploy" and decoy.service == "storefront":
                problems.append(
                    "an innocent deploy on Storefront would make the bad-deploy rollback undo "
                    "the wrong deploy; put it on another service"
                )
        elif decoy.kind == "d4_misleading_alert":
            if EXPECTED_FIXES[spec.fault.kind].replace("_", " ") in decoy.message.lower():
                problems.append("the misleading alert names the real fix")
    return problems

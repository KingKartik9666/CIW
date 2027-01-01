"""The AI gateway: the only way to call a language model (TR-ARC-08).

run_task() does, in order:
1. Waits for the organisation's turn: its AI calls run one at a time (K-21). Then it stops
   if one more call, at its reserve, would pass the daily cost limit (TR-AI-07, K-21).
2. Fills the task's versioned prompt with exactly the fields it names (TR-AI-01, TR-AI-04).
3. Asks the provider within 20 s (interactive) or 120 s (background) in total, the wait for
   the turn and one retry after a network error included (TR-AI-05). It stops waiting at
   that deadline even if the provider does not stop. Any other provider error hands over
   at once (provider_error).
4. Accepts only a reply that is one JSON object matching the task's schema (TR-AI-02),
   then runs the task's business check (TR-AI-03).
5. If the reply did not parse or match the schema, asks once more with the repair prompt
   (TR-AI-05), unless the repair's reserve would pass the daily cost limit (TR-AI-07, K-21).
6. Logs every model call in ai_call (TR-AI-06).
7. Stores output that passed as a pending suggestion (REQ-GEN-12). Otherwise it returns
   the reason, and the person does the work by hand.

The gateway never writes a business record. The calling module turns a suggestion into a
record only after a person accepts it (campus.core.ai.suggestions).
"""

import hashlib
import logging
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from django.db import connection
from pydantic import BaseModel, ValidationError
from pydantic_core import ErrorDetails

from campus.core.ai.cost import RESERVE_PAISE_PER_CALL, CostStatus, daily_cost_status, reserve_fits
from campus.core.ai.prompts import PromptTemplate, load_prompt
from campus.core.ai.providers import (
    ModelReply,
    ModelRequest,
    Provider,
    ProviderNetworkError,
    ProviderTimeout,
    StubProvider,
)
from campus.core.models import AiCall, AiCallResult, AiSuggestion, Organization

logger = logging.getLogger(__name__)

INTERACTIVE_TIMEOUT_S = 20.0  # TR-AI-05
BACKGROUND_TIMEOUT_S = 120.0  # TR-AI-05
TURN_RETRY_S = 0.05  # how often a caller waiting for the organisation's turn tries again

REPAIR_PROMPT = load_prompt(Path(__file__).parent / "prompt_files" / "repair_json.v1.txt")

# AiResult.handover when the daily cost limit stopped the task (TR-AI-07). The API
# answers 429 DAILY_AI_LIMIT (docs/03 §5.1) with
# retry_after=campus.core.ai.cost.seconds_until_next_day(...) (TR-API-10), and the person
# continues by hand.
DAILY_AI_LIMIT = "daily_ai_limit"


@dataclass(frozen=True)
class AiTask:
    """One kind of model task, defined by the module that uses it."""

    name: str  # stored in ai_call.task, e.g. "read_document"
    prompt: PromptTemplate  # TR-AI-01
    output_schema: type[BaseModel]  # TR-AI-02: the only reply shape accepted
    # TR-AI-03: problems found in a schema-valid output, [] if none. The problems are
    # logged in ai_call, so they must name the field and rule, not personal values.
    business_check: Callable[[Any], list[str]]
    # TR-ARC-08: what the stub provider replies for these inputs.
    stub_answer: Callable[[Mapping[str, str]], dict[str, Any]]


@dataclass(frozen=True)
class AiResult:
    suggestion: AiSuggestion | None  # set when the output passed every check
    # "" when there is a suggestion; otherwise why a person must do the work by hand:
    # DAILY_AI_LIMIT (no room for the first call's reserve, or for the repair's), "timeout"
    # when the turn did not come before the deadline, or the AiCallResult value of the last
    # call (timeout, network_error, provider_error, invalid_output, failed_business_check).
    handover: str
    problems: list[str]
    cost: CostStatus  # TR-AI-07: today's spend after this task


@dataclass(frozen=True)
class _Run:
    """What each model call of one run_task needs."""

    organization_id: uuid.UUID
    actor_id: uuid.UUID
    task: AiTask
    provider: Provider
    inputs: Mapping[str, str]
    deadline: float  # a time.perf_counter() value (TR-AI-05)


@dataclass(frozen=True)
class _Outcome:
    result: AiCallResult
    reply: ModelReply | None = None
    output: BaseModel | None = None  # the reply validated against the task's schema
    problems: list[str] = field(default_factory=list)
    call: AiCall | None = None


def run_task(
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    task: AiTask,
    inputs: Mapping[str, str],
    interactive: bool,
    subject_type: str,
    subject_id: uuid.UUID,
    provider: Provider | None = None,
) -> AiResult:
    """Run one model task for a person or a job (steps in the module docstring).

    Call it inside the organisation's transaction (a request, or org_transaction in a job).
    `inputs` must hold only data the person may open (TR-AI-04): read it through the
    owning module's selectors first. `actor_id` is the person, or the system user for a job.
    `subject_type` and `subject_id` name the record the suggestion is about.
    """
    timeout_s = INTERACTIVE_TIMEOUT_S if interactive else BACKGROUND_TIMEOUT_S
    deadline = time.perf_counter() + timeout_s
    organization = Organization.objects.get(id=organization_id)
    if not _wait_for_turn(organization_id, deadline):
        # TR-AI-05: hand over at the bound. No model call was made, so ai_call has no row.
        cost = daily_cost_status(organization)
        return AiResult(
            suggestion=None, handover=AiCallResult.TIMEOUT.value, problems=[], cost=cost
        )
    before = daily_cost_status(organization)
    if not reserve_fits(before.spent_paise, before.limit_paise):
        return AiResult(suggestion=None, handover=DAILY_AI_LIMIT, problems=[], cost=before)

    prompt = task.prompt.render(inputs)
    run = _Run(
        organization_id=organization_id,
        actor_id=actor_id,
        task=task,
        provider=provider or StubProvider(task.stub_answer),
        inputs=inputs,
        deadline=deadline,
    )

    outcome = _ask(run, prompt, task.prompt.version)
    paused_before_repair = False
    if outcome.result == AiCallResult.INVALID_OUTPUT and outcome.reply is not None:
        # TR-AI-07, K-21: the repair is a new call with its own reserve. If that would pass
        # the daily limit, AI is paused and no repair call is sent.
        spent = daily_cost_status(organization)
        paused_before_repair = not reserve_fits(spent.spent_paise, spent.limit_paise)
        if not paused_before_repair:
            # TR-AI-05: one repair attempt, then hand over.
            repair_prompt = REPAIR_PROMPT.render(
                {
                    "prompt": prompt,
                    "reply": outcome.reply.text,
                    "problems": "\n".join(outcome.problems),
                }
            )
            outcome = _ask(run, repair_prompt, f"{task.prompt.version}+{REPAIR_PROMPT.version}")

    suggestion = None
    if outcome.result == AiCallResult.VALID:
        assert outcome.output is not None and outcome.call is not None  # always set when valid
        suggestion = AiSuggestion.objects.create(
            organization_id=organization_id,
            created_by=actor_id,
            updated_by=actor_id,
            ai_call=outcome.call,
            task=task.name,
            prompt_version=outcome.call.prompt_version,
            subject_type=subject_type,
            subject_id=subject_id,
            payload=outcome.output.model_dump(mode="json"),  # only the schema's fields
        )

    after = daily_cost_status(organization)
    if after.level != before.level:
        logger.warning(
            "AI daily cost level changed to %s",
            after.level,
            extra={
                "organization_id": str(organization_id),
                "spent_paise": after.spent_paise,
                "limit_paise": after.limit_paise,
            },
        )
    if suggestion:
        handover = ""
    elif paused_before_repair:
        handover = DAILY_AI_LIMIT
    else:
        handover = outcome.result.value
    return AiResult(suggestion=suggestion, handover=handover, problems=outcome.problems, cost=after)


def _wait_for_turn(organization_id: uuid.UUID, deadline: float) -> bool:
    """Take the organisation's AI turn, trying until `deadline` (K-21, TR-AI-05).

    The turn is a PostgreSQL advisory lock that the caller's transaction keeps until it
    ends, when its ai_call rows are committed. So the next caller counts the spend of every
    call before it (PostgreSQL's READ COMMITTED: each statement sees what was committed
    before it began), and callers at the same moment cannot all use the same room (TR-AI-07).
    The try never waits inside PostgreSQL and never fails, so the caller's transaction stays
    usable when the turn does not come in time: then this returns False.
    """
    digest = hashlib.sha256(f"ai_turn:{organization_id}".encode()).digest()
    key = int.from_bytes(digest[:8], "big", signed=True)  # PostgreSQL lock keys are bigint
    with connection.cursor() as cursor:
        while True:
            cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [key])
            if cursor.fetchone()[0]:
                return True
            if time.perf_counter() >= deadline:
                return False
            time.sleep(TURN_RETRY_S)


def _ask(run: _Run, prompt: str, prompt_version: str) -> _Outcome:
    """Send one prompt and check the reply. One retry after a network error (TR-AI-05).
    Every model call is logged in ai_call (TR-AI-06)."""
    for _attempt in range(2):
        started = time.perf_counter()
        time_left = run.deadline - started
        if time_left <= 0:
            return _Outcome(AiCallResult.TIMEOUT)  # no time left for another call
        request = ModelRequest(prompt=prompt, inputs=run.inputs, timeout_s=time_left)
        try:
            reply = _complete_in_time(run.provider, request)
        except ProviderNetworkError:
            # Logged at no cost, so the retry still fits in this call's reserve (K-21).
            _log(run, prompt_version, started, None, AiCallResult.NETWORK_ERROR, [])
            continue
        except ProviderTimeout:
            _log(run, prompt_version, started, None, AiCallResult.TIMEOUT, [])
            return _Outcome(AiCallResult.TIMEOUT)
        except Exception as error:  # never BaseException: SystemExit and Ctrl+C still stop us
            # TR-AI-05: any other provider error hands over to a person, with no retry.
            # Logged with the kind of error only: its text may hold values from the inputs.
            problems = [f"provider: {type(error).__name__}"]
            _log(run, prompt_version, started, None, AiCallResult.PROVIDER_ERROR, problems)
            return _Outcome(AiCallResult.PROVIDER_ERROR, problems=problems)
        if time.perf_counter() > run.deadline:
            # The reply came back just as the wait ended: too late to use.
            _log(run, prompt_version, started, reply, AiCallResult.TIMEOUT, [])
            return _Outcome(AiCallResult.TIMEOUT)

        output, problems = _validate(run.task.output_schema, reply.text)
        if output is None:
            result = AiCallResult.INVALID_OUTPUT
        else:
            problems = run.task.business_check(output)  # TR-AI-03
            result = AiCallResult.FAILED_BUSINESS_CHECK if problems else AiCallResult.VALID
        call = _log(run, prompt_version, started, reply, result, problems)
        return _Outcome(result, reply, output, problems, call)
    return _Outcome(AiCallResult.NETWORK_ERROR)


def _complete_in_time(provider: Provider, request: ModelRequest) -> ModelReply:
    """provider.complete(request), but the caller waits at most request.timeout_s (TR-AI-05).

    The provider runs in a thread of its own, so a provider that ignores its timeout cannot
    hold the person or the job: when the time is up this raises ProviderTimeout and leaves
    the thread to end by itself. It is a daemon thread, so it never keeps the process from
    exiting. The provider must not use the database: its thread would get a connection of
    its own, outside the caller's organisation transaction. What the provider raises is
    raised here, in the caller's thread.
    """
    answer: list[ModelReply | BaseException] = []  # the reply, or what the provider raised

    def call_provider() -> None:
        try:
            answer.append(provider.complete(request))
        except BaseException as error:  # handed to the caller below
            answer.append(error)

    thread = threading.Thread(target=call_provider, daemon=True)
    thread.start()
    thread.join(request.timeout_s)
    if not answer:
        raise ProviderTimeout(f"no reply within {request.timeout_s:.1f} s")
    if isinstance(answer[0], BaseException):
        raise answer[0]
    return answer[0]


def _validate(schema: type[BaseModel], text: str) -> tuple[BaseModel | None, list[str]]:
    """TR-AI-02: the whole reply must be one JSON object that matches the schema.

    Nothing is picked out of surrounding text. strict=True: a number must be a JSON
    number, not text such as "85".
    """
    try:
        return schema.model_validate_json(text, strict=True), []
    except ValidationError as error:
        return None, [_problem(detail) for detail in error.errors()]


def _problem(detail: ErrorDetails) -> str:
    """Where and what kind of problem, e.g. "percent: int_type". Never the value itself."""
    where = ".".join(str(part) for part in detail["loc"]) or "reply"
    return f"{where}: {detail['type']}"


def _log(
    run: _Run,
    prompt_version: str,
    started: float,
    reply: ModelReply | None,
    result: AiCallResult,
    problems: list[str],
) -> AiCall:
    """TR-AI-06: one ai_call row per model call, at the call's real cost."""
    if reply and reply.cost_paise > RESERVE_PAISE_PER_CALL:  # K-21: the reserve was short
        logger.warning(
            "AI call cost more than its reserve",
            extra={
                "organization_id": str(run.organization_id),
                "cost_paise": reply.cost_paise,
                "reserve_paise": RESERVE_PAISE_PER_CALL,
            },
        )
    return AiCall.objects.create(
        organization_id=run.organization_id,
        created_by=run.actor_id,
        updated_by=run.actor_id,
        task=run.task.name,
        model=run.provider.model,
        prompt_version=prompt_version,
        input_tokens=reply.input_tokens if reply else 0,
        output_tokens=reply.output_tokens if reply else 0,
        cost_paise=reply.cost_paise if reply else 0,
        latency_ms=round((time.perf_counter() - started) * 1000),
        validation_result=result,
        problems=problems,
    )

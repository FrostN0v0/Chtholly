"""Assemble product policy at the native runner's public requirement boundary."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from collections.abc import Iterator, Callable, Awaitable

from agno.run.agent import RunOutput
from agno.exceptions import AgentRunException
from agno.run.requirement import RunRequirement
from arclet.entari import Session
from arclet.entari.const import ITEM_SESSION
from arclet.letoderea import Contexts
from entari_plugin_llm.config import ScopedModel
from entari_plugin_llm.runtime import RunOptions, ToolExecutors, execute_requirement
from entari_plugin_llm.sessions import SessionInfo
from entari_plugin_llm.tools import get_agno_tools

from utils.llm_model_core.snapshot import resolve_model_snapshot
from utils.capability_catalog import allowed_command_capabilities
from utils.turn_resolution_core import current_turn_resolution

from .core.delivery import current_llm_chat_delivery
from .core.errors import summarize_exception
from .core.model_audit import sanitize_audit_value
from .core.tool_trace import current_tool_trace, llm_chat_tool_execution_scope
from .core.tool_trace_policy import DeliverySnapshot
from .model_audit_runtime import current_model_audit, model_audit_scope
from .native_image_delivery import check_native_image_delivery, prepare_pending_native_images
from .provider_boundary import configure_product_model
from .reaction_feedback import current_reaction_feedback
from .runtime_context import copy_llm_chat_context
from .steering import SteerPending, check_steer_boundary, current_steering
from .product_skills import product_skills, skill_selections
from .tool_authorization import (
    arguments_have_private_references,
    freeze_authorized_tools,
    registration_is_active,
    scope_turn_tool_arguments,
    tool_is_authorized,
    validate_tool_arguments,
)
from .tool_policy import READ_ONLY_CONCURRENCY, READ_ONLY_TOOLS, current_delivery_lock, current_tool_budget


@dataclass
class _Generation:
    model_config: ScopedModel
    session: Session | None
    ctx: Contexts | None
    active: bool = True


_GENERATION: ContextVar[_Generation | None] = ContextVar("llm_chat_native_generation", default=None)


@contextmanager
def product_generation_scope(
    model_config: ScopedModel, *, session: Session | None = None, ctx: Contexts | None = None
) -> Iterator[None]:
    generation = _Generation(model_config, session, ctx)
    token = _GENERATION.set(generation)
    try:
        yield
    finally:
        generation.active = False
        _GENERATION.reset(token)


def create_run_options(model: str | None = None) -> RunOptions:
    """Freeze authorization before native Function construction, never expose globals."""
    generation = _GENERATION.get()
    budget = current_tool_budget()
    if generation is not None and not generation.active or budget is None or not budget.active:
        raise RuntimeError("Native product generation requires a live tool budget")
    if budget.tools is None:
        budget.tools = freeze_authorized_tools()
    if budget.commands is None:
        command_tool = budget.tools.get("call_plugin")
        allowed = getattr(command_tool.subscriber, "__llm_chat_command_allowlist__", lambda: ()) if command_tool else lambda: ()
        budget.commands = allowed_command_capabilities(allowed())
    active_tools = {
        name: binding for name, binding in budget.tools.items()
        if registration_is_active(binding) and tool_is_authorized(name)
    }
    tools, executors = get_agno_tools(registered=active_tools.values(), include_configured=False)
    context = generation.ctx if generation is not None else copy_llm_chat_context()
    session = context.get(ITEM_SESSION) if context is not None else None
    if session is None and generation is not None:
        session = generation.session
    scope_turn_tool_arguments(executors, session if isinstance(session, Session) else None)
    selected_skills = product_skills(active_tools)
    return RunOptions(
        model_config=generation.model_config if generation is not None else resolve_model_snapshot(model),
        tools=tools,
        executors=executors,
        session=generation.session if generation is not None else None,
        ctx=context,
        run_tools=run_product_tools,
        configure_model=configure_product_model,
        skills=skill_selections(selected_skills),
        document_skills=True,
        tool_call_limit=max(0, budget.limit - budget.used),
        tool_hooks=[partial(run_inline_tool, document_tools={
            skill.name: frozenset(skill.allowed_tools or ()) for skill in selected_skills
        })],
    )


async def run_inline_tool(
    function_name: str, function_call: Callable[..., Awaitable[object]], arguments: dict[str, object],
    *, document_tools: dict[str, frozenset[str]],
) -> object:
    """Count native document reads in the same generation budget as external tools."""
    budget = current_tool_budget()
    generation = _GENERATION.get()
    recorder = current_tool_trace()
    if budget is None or not budget.active or generation is not None and not generation.active:
        raise asyncio.CancelledError("Native tool execution outlived its generation")
    if recorder is None:
        raise RuntimeError("Native tool execution requires the owning tool trace")
    check_steer_boundary()
    resolution = current_turn_resolution()
    if resolution is not None and resolution.explicit:
        raise AgentRunException("The turn has ended; do not execute more tools", stop_execution=True)
    if budget.used >= budget.limit:
        raise AgentRunException("Tool call limit reached. Generation budget exhausted.", stop_execution=True)
    # No await between checking and reserving: concurrent native reads share this limit.
    budget.used += 1
    before = _delivery_snapshot()
    audit = current_model_audit()
    call = recorder.start(function_name, arguments)
    if audit is not None:
        audit.record_tool_start(call)
    try:
        skill_name = arguments.get("skill_name")
        dependencies = document_tools.get(skill_name) if isinstance(skill_name, str) else None
        if dependencies is None or budget.tools is None or any(
            name not in budget.tools or not registration_is_active(budget.tools[name]) or not tool_is_authorized(name)
            for name in dependencies
        ):
            raise AgentRunException("This document is no longer authorized for the current tools", stop_execution=True)
        with llm_chat_tool_execution_scope(call.execution_ref), model_audit_scope(None):
            result = await function_call(**arguments)
        recorder.finish_success(
            call, result, before=before, after=_delivery_snapshot(),
            audit_snapshot=sanitize_audit_value(result),
        )
        return result
    except asyncio.CancelledError:
        recorder.finish_cancelled(call, before=before, after=_delivery_snapshot())
        raise
    except Exception as error:
        recorder.finish_error(call, error, before=before, after=_delivery_snapshot())
        raise
    finally:
        await _flush_tool_events(audit, recorder)


def _delivery_snapshot() -> DeliverySnapshot:
    state = current_llm_chat_delivery()
    if state is None:
        return DeliverySnapshot()
    return DeliverySnapshot(
        active=True, attempts=state.delivery_attempts, confirmed=state.confirmed_deliveries,
        confirmed_media=state.confirmed_media_deliveries,
    )


def _has_replied() -> bool:
    state = current_llm_chat_delivery()
    return state is not None and state.delivery_attempts > 0


def _set_tool_result(requirement: RunRequirement, value: str) -> None:
    if requirement.needs_external_execution:
        requirement.set_external_execution_result(value)
    else:
        # Native execution already resolved this requirement; only its model-facing
        # presentation changes here, never its execution or delivery outcome.
        requirement.external_execution_result = value
        if requirement.tool_execution is not None:
            requirement.tool_execution.result = value


def _reject(requirement: RunRequirement, error: str) -> None:
    _set_tool_result(requirement, json.dumps({"ok": False, "error": error}, ensure_ascii=False))
    if requirement.tool_execution is not None:
        requirement.tool_execution.tool_call_error = True


async def _flush_tool_events(audit, recorder) -> None:
    if audit is None:
        return
    audit.record_tool_events(recorder.events)
    task = asyncio.create_task(audit.flush())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


async def run_product_tools(
    response: RunOutput,
    executors: ToolExecutors,
    llm_session: SessionInfo | None = None,
    session: Session | None = None,
    ctx: Contexts | None = None,
) -> bool:
    """Schedule real requirements; native code alone owns Agent continuation."""
    recorder = current_tool_trace()
    budget = current_tool_budget()
    generation = _GENERATION.get()
    if recorder is None or budget is None or not budget.active or generation is not None and not generation.active:
        raise RuntimeError("Product tool execution outlived its generation")
    if budget.tools is None:
        raise RuntimeError("Product tools were not authorized before model construction")
    context = copy_llm_chat_context()
    if context is None:
        context = Contexts(ctx.copy()) if ctx is not None else Contexts()
    inherited_session = context.get(ITEM_SESSION)
    if inherited_session is not None:
        session = inherited_session
    requirements = [requirement for requirement in response.active_requirements if requirement.needs_external_execution]
    if not requirements:
        return False
    remaining = max(0, budget.limit - budget.used)
    budget.used += min(remaining, len(requirements))
    audit = current_model_audit()
    calls = []
    for requirement in requirements:
        execution = requirement.tool_execution
        name = execution.tool_name or "unknown" if execution is not None else "unknown"
        arguments = execution.tool_args or {} if execution is not None else {}
        private = arguments_have_private_references(name, arguments)
        call = recorder.start(
            name, {} if private else arguments,
            tool_call_id=execution.tool_call_id or "" if execution is not None else "",
        )
        calls.append(call)
        if audit is not None:
            audit.record_tool_start(call)
    finished: set[int] = set()
    should_continue = True

    async def execute_one(index: int) -> None:
        nonlocal should_continue
        requirement = requirements[index]
        execution = requirement.tool_execution
        call = calls[index]
        name = call.tool_name
        before = _delivery_snapshot()
        reaction = current_reaction_feedback()
        try:
            check_steer_boundary()
            if not budget.active or generation is not None and not generation.active:
                raise asyncio.CancelledError("Product generation has closed")
            if index >= remaining:
                raise ValueError(f"Tool call limit reached. Generation budget exhausted after {budget.limit} calls.")
            registered = budget.tools.get(name)
            if execution is None or registered is None or name not in executors or not tool_is_authorized(name):
                raise ValueError("Tool is not allowed in this llm_chat generation")
            if not registration_is_active(registered):
                raise ValueError("Tool is not allowed: its registration is no longer available in this generation")
            arguments = execution.tool_args or {}
            validate_tool_arguments(name, arguments, executors[name][1].parameters)
            refusal = budget.pacing.admit(name, replied=_has_replied()) if budget.pacing is not None else None
            if refusal is not None:
                raise ValueError(refusal)
            if name in {"send_msg", "list_prepared_media"}:
                await prepare_pending_native_images()
            from .questions.runtime import current_question_resume
            from .questions.checkpoint import canonical_arguments_digest
            from .core.tool_trace_policy import _OBSERVATION_TOOLS

            if name not in _OBSERVATION_TOOLS:
                digest = await canonical_arguments_digest(session, name, arguments)
                recorder.record_evidence(call.execution_ref, {"checkpoint_arguments_sha256": digest})
                resume = current_question_resume()
                if resume is not None and any(
                    isinstance(effect, dict)
                    and effect.get("tool") == name
                    and effect.get("arguments_sha256") == digest
                    and (effect.get("status") in {"succeeded", "pending"} or effect.get("effect") in {"confirmed", "partial", "unknown"})
                    for effect in resume.checkpoint.get("effects", [])
                ):
                    raise ValueError(
                        "This task already completed or attempted this tool call; reuse/query its durable result, never replay"
                    )
            if reaction is not None:
                await reaction.tool_started(name)
            # The checks above contain awaits. Recheck the original registration
            # and real input immediately before handing it to the native executor.
            check_steer_boundary()
            if not registration_is_active(registered) or not tool_is_authorized(name):
                raise ValueError("Tool authorization changed before execution")
            with llm_chat_tool_execution_scope(call.execution_ref), model_audit_scope(None):
                outcome = await execute_requirement(
                    requirement, executors, llm_session=llm_session, session=session, ctx=context,
                )
            should_continue = should_continue and not outcome.stop
            payload = json.loads(requirement.external_execution_result or "null")
            if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
                raise RuntimeError("External tool runner returned an invalid result")
            if payload["ok"] is False:
                error = outcome.error or RuntimeError(payload.get("error", "Tool execution failed"))
                if isinstance(error, SteerPending):
                    raise error
                recorder.finish_error(call, error, before=before, after=_delivery_snapshot())
                finished.add(index)
                _reject(requirement, summarize_exception(error))
                if reaction is not None:
                    await reaction.tool_failed()
            else:
                recorder.finish_success(
                    call, payload.get("data"), before=before, after=_delivery_snapshot(),
                    audit_snapshot=sanitize_audit_value(payload.get("data")),
                )
                finished.add(index)
                notice = budget.pacing.notice(replied=_has_replied()) if budget.pacing is not None else None
                if notice is not None:
                    _set_tool_result(requirement, json.dumps({**payload, "host_notice": notice}, ensure_ascii=False))
        except SteerPending:
            if index not in finished:
                recorder.finish_skipped(call, reason="New user input arrived before the external operation started")
                finished.add(index)
            _reject(requirement, "Not executed: apply the pending user input first")
        except asyncio.CancelledError:
            if index not in finished:
                recorder.finish_cancelled(call, before=before, after=_delivery_snapshot())
                finished.add(index)
            if requirement.needs_external_execution:
                _reject(requirement, "Tool execution was cancelled")
            raise
        except Exception as error:
            if index not in finished:
                recorder.finish_error(call, error, before=before, after=_delivery_snapshot())
                finished.add(index)
            _reject(requirement, summarize_exception(error))
            if reaction is not None:
                await reaction.tool_failed()
        finally:
            await _flush_tool_events(audit, recorder)

    def stop_remaining(reason: str = "Tool was not executed because this turn deliberately ended") -> None:
        for index, requirement in enumerate(requirements):
            if index in finished:
                continue
            recorder.finish_skipped(calls[index], reason=reason)
            finished.add(index)
            _reject(requirement, reason)

    try:
        if audit is not None:
            await audit.flush()
        index = 0
        while index < len(requirements):
            steering = current_steering()
            if steering is not None and steering.pending:
                stop_remaining("Not executed: apply the pending user input first")
                return True
            if calls[index].tool_name in READ_ONLY_TOOLS:
                end = index + 1
                while end < len(requirements) and end - index < READ_ONLY_CONCURRENCY and calls[end].tool_name in READ_ONLY_TOOLS:
                    end += 1
                tasks = [asyncio.create_task(execute_one(item)) for item in range(index, end)]
                group = asyncio.gather(*tasks)
                try:
                    await asyncio.shield(group)
                except BaseException:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise
                index = end
            else:
                lock = current_delivery_lock()
                if lock is None:
                    await execute_one(index)
                else:
                    async with lock:
                        await execute_one(index)
                check_native_image_delivery()
                index += 1
            resolution = current_turn_resolution()
            if not should_continue or resolution is not None and resolution.explicit:
                stop_remaining()
                return False
    except asyncio.CancelledError:
        for index, requirement in enumerate(requirements):
            if index in finished:
                continue
            snapshot = _delivery_snapshot()
            recorder.finish_cancelled(calls[index], before=snapshot, after=snapshot)
            if requirement.needs_external_execution:
                _reject(requirement, "Tool execution was cancelled")
        raise
    except BaseException:
        stop_remaining("Tool was not executed because the generation failed")
        raise
    finally:
        await _flush_tool_events(audit, recorder)
    return len(requirements) <= remaining and should_continue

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
from utils.turn_resolution_core import current_turn_resolution

from .core.delivery import current_llm_chat_delivery
from .core.errors import summarize_exception
from .core.tool_trace import current_tool_trace, llm_chat_tool_execution_scope
from .core.tool_trace_policy import DeliverySnapshot
from .model_audit_runtime import current_model_audit, model_audit_scope
from .native_image_delivery import check_native_image_delivery, prepare_pending_native_images
from .operations.telemetry import mark_effect_started, operation_span
from .provider_boundary import configure_product_model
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
from .tool_policy import (
    READ_ONLY_CONCURRENCY, READ_ONLY_TOOLS, DELIVERY_SERIAL_TOOLS, current_delivery_lock, current_tool_execution,
)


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
    execution = current_tool_execution()
    if generation is not None and not generation.active or execution is None or not execution.active:
        raise RuntimeError("Native product generation requires a live tool execution scope")
    if execution.tools is None:
        execution.tools = freeze_authorized_tools()
    active_tools = {
        name: binding for name, binding in execution.tools.items()
        if registration_is_active(binding) and tool_is_authorized(name)
    }
    tools, executors = get_agno_tools(registered=active_tools.values(), include_configured=False)
    context = generation.ctx if generation is not None else copy_llm_chat_context()
    scope_turn_tool_arguments(executors)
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
        tool_hooks=[partial(run_inline_tool, document_tools={
            skill.name: frozenset(skill.allowed_tools or ()) for skill in selected_skills
        })],
    )


async def run_inline_tool(
    function_name: str, function_call: Callable[..., Awaitable[object]], arguments: dict[str, object],
    *, document_tools: dict[str, frozenset[str]],
) -> object:
    """Validate and record native skill reads in their owning generation."""
    execution = current_tool_execution()
    generation = _GENERATION.get()
    recorder = current_tool_trace()
    if execution is None or not execution.active or generation is not None and not generation.active:
        raise asyncio.CancelledError("Native tool execution outlived its generation")
    if recorder is None:
        raise RuntimeError("Native tool execution requires the owning tool trace")
    check_steer_boundary()
    resolution = current_turn_resolution()
    if resolution is not None and resolution.explicit:
        raise AgentRunException("The turn has ended; do not execute more tools", stop_execution=True)
    before = _delivery_snapshot()
    audit = current_model_audit()
    call = recorder.start(function_name, arguments)
    if audit is not None:
        audit.record_tool_start(call)
    try:
        skill_name = arguments.get("skill_name")
        dependencies = document_tools.get(skill_name) if isinstance(skill_name, str) else None
        if dependencies is None or execution.tools is None or any(
            name not in execution.tools or not registration_is_active(execution.tools[name]) or not tool_is_authorized(name)
            for name in dependencies
        ):
            raise ValueError("This document is no longer authorized for the current tools")
        with (
            llm_chat_tool_execution_scope(call.execution_ref), model_audit_scope(None),
            operation_span("tool", dimension=function_name, **{"chtholly.tool.execution_ref": call.execution_ref}),
        ):
            result = await function_call(**arguments)
        recorder.finish_success(
            call, result, before=before, after=_delivery_snapshot(),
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
        active=True,
        attempts=state.delivery_attempts,
        confirmed=state.confirmed_deliveries,
        confirmed_media=state.confirmed_media_deliveries,
    )


def _set_tool_result(requirement: RunRequirement, value: str) -> None:
    if requirement.needs_external_execution:
        requirement.set_external_execution_result(value)
    else:
        # Native execution already resolved this requirement; only its model-facing
        # presentation changes here, never its execution or delivery outcome.
        requirement.external_execution_result = value
        if requirement.tool_execution is not None:
            requirement.tool_execution.result = value


def _add_host_notice(requirement: RunRequirement, notice: str) -> None:
    payload = json.loads(requirement.external_execution_result or "null")
    if isinstance(payload, dict):
        previous = payload.get("host_notice")
        payload["host_notice"] = f"{previous}\n{notice}" if isinstance(previous, str) else notice
        _set_tool_result(requirement, json.dumps(payload, ensure_ascii=False))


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
    tool_scope = current_tool_execution()
    generation = _GENERATION.get()
    if recorder is None or tool_scope is None or not tool_scope.active or generation is not None and not generation.active:
        raise RuntimeError("Product tool execution outlived its generation")
    if (registered_tools := tool_scope.tools) is None:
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
        try:
            check_steer_boundary()
            if not tool_scope.active or generation is not None and not generation.active:
                raise asyncio.CancelledError("Product generation has closed")
            registered = registered_tools.get(name)
            if execution is None or registered is None or name not in executors or not tool_is_authorized(name):
                raise ValueError("Tool is not allowed in this llm_chat generation")
            if not registration_is_active(registered):
                raise ValueError("Tool is not allowed: its registration is no longer available in this generation")
            arguments = execution.tool_args or {}
            validate_tool_arguments(name, arguments, executors[name][1].parameters)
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
            # The checks above contain awaits. Recheck the original registration
            # and real input immediately before handing it to the native executor.
            check_steer_boundary()
            if not registration_is_active(registered) or not tool_is_authorized(name):
                raise ValueError("Tool authorization changed before execution")
            if name not in _OBSERVATION_TOOLS:
                # Executor entry, not the eventually reported result, is the
                # commit fence: even a failed/cancelled tool may have written.
                mark_effect_started()
            with (
                llm_chat_tool_execution_scope(call.execution_ref), model_audit_scope(None),
                operation_span("tool", dimension=name, **{"chtholly.tool.execution_ref": call.execution_ref}) as op,
            ):
                outcome = await execute_requirement(
                    requirement, executors, llm_session=llm_session, session=session, ctx=context,
                )
                payload = json.loads(requirement.external_execution_result or "null")
                if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
                    raise RuntimeError("External tool runner returned an invalid result")
                if not payload["ok"]:
                    op.finish_as("failed")
            should_continue = should_continue and not outcome.stop
            if payload["ok"] is False:
                error = outcome.error or RuntimeError(payload.get("error", "Tool execution failed"))
                if isinstance(error, SteerPending):
                    raise error
                recorder.finish_error(call, error, before=before, after=_delivery_snapshot())
                finished.add(index)
                _reject(requirement, summarize_exception(error))
            else:
                recorder.finish_success(
                    call, payload.get("data"), before=before, after=_delivery_snapshot(),
                )
                finished.add(index)
                if name == "send_msg" and before.confirmed < _delivery_snapshot().confirmed:
                    _add_host_notice(
                        requirement,
                        "The member already sees those messages. Finish if that answers them; otherwise add only "
                        "genuinely new information in your own voice, not a restatement or receipt notice.",
                    )
        except SteerPending as error:
            after = _delivery_snapshot()
            sent = after.confirmed > before.confirmed
            if index not in finished:
                if sent:
                    recorder.finish_error(call, error, before=before, after=after)
                else:
                    recorder.finish_skipped(call, reason="New user input arrived before the external operation started")
                finished.add(index)
            notice = "Apply the pending user input first"
            if sent:
                notice = f"Earlier messages from this call were confirmed; do not resend them. {notice}"
            _reject(requirement, notice)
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
                lock = current_delivery_lock() if calls[index].tool_name in DELIVERY_SERIAL_TOOLS else None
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
    return should_continue

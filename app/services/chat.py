import json
import logging
import time
import uuid

from sqlalchemy.orm import Session

from app.crud.conversation import (
    get_conversation,
    update_conversation_title,
)

from app.crud.message import (
    save_message,
    get_conversation_messages,
    get_conversation_messages as _default_get_conversation_messages,
    iter_conversation_messages_newest_first,
)

from app.services.ai import structured_chat, structured_chat_stream
from app.services.prompt_builder import build_structured_contents, SYSTEM_PROMPT
from app.services.title_generator import generate_title

logger = logging.getLogger(__name__)

_SERVER_TIMING_KEY_MAP = (
    ("auth_setup_ms", "setup"),
    ("user_message_save_ms", "user_msg"),
    ("history_db_ms", "history_db"),
    ("tokenization_ms", "tokenize"),
    ("context_load_ms", "context"),
    ("credit_reservation_ms", "reserve"),
    ("openai_request_start_ms", "pre_stream_total"),
    ("provider_stream_completion_ms", "provider"),
    ("assistant_message_save_ms", "assistant_msg"),
    ("credit_settlement_ms", "settle"),
    ("total_request_ms", "total"),
)


def build_server_timing_header(metrics: dict[str, float | None]) -> str:
    parts: list[str] = []
    for internal_key, header_metric in _SERVER_TIMING_KEY_MAP:
        val = metrics.get(internal_key)
        if isinstance(val, (int, float)):
            parts.append(f"{header_metric};dur={val:.2f}")
    return ", ".join(parts)


def _emit_chat_timing_log(payload: dict) -> None:
    logger.info("chat_timing %s", json.dumps(payload, sort_keys=True))


def _load_bounded_chat_context(
    db: Session,
    conversation_id: int,
    user_message: str,
    system_prompt: str = SYSTEM_PROMPT,
    context_manager=None,
    batch_size: int = 200,
    timing_out: dict | None = None,
) -> tuple[bool, dict]:
    t_context_start = time.perf_counter()
    t_db_init0 = time.perf_counter()
    if get_conversation_messages is not _default_get_conversation_messages:
        history = get_conversation_messages(
            db,
            conversation_id,
        )
        newest_first_iter = iter(reversed(history))
    else:
        newest_first_iter = iter_conversation_messages_newest_first(
            db=db,
            conversation_id=conversation_id,
            batch_size=batch_size,
        )

    first = next(newest_first_iter, None)
    second = next(newest_first_iter, None)
    db_init_s = time.perf_counter() - t_db_init0
    is_first_message = first is not None and second is None

    if context_manager is None:
        from app.services.context_manager import ContextManager
        context_manager = ContextManager()

    db_iter_s = 0.0

    def _prior_messages_newest_first():
        nonlocal db_iter_s
        if second is not None:
            yield {"role": second.role, "content": second.content}
        while True:
            t_iter0 = time.perf_counter()
            msg = next(newest_first_iter, None)
            db_iter_s += time.perf_counter() - t_iter0
            if msg is None:
                break
            yield {"role": msg.role, "content": msg.content}

    t_build0 = time.perf_counter()
    context_data = context_manager.build_context_from_newest_first(
        system_prompt=system_prompt,
        newest_first_messages=_prior_messages_newest_first(),
        user_message=user_message,
    )
    build_total_s = time.perf_counter() - t_build0
    context_total_s = time.perf_counter() - t_context_start

    if timing_out is not None:
        timing_out["history_db_ms"] = round((db_init_s + db_iter_s) * 1000.0, 2)
        timing_out["tokenization_ms"] = round(max(0.0, build_total_s - db_iter_s) * 1000.0, 2)
        timing_out["context_load_ms"] = round(context_total_s * 1000.0, 2)

    return is_first_message, context_data


async def process_chat(
    db: Session,
    user_id: int,
    conversation_id: int,
    user_message: str,
    client_request_id: str | None = None,
    request_start_time: float | None = None,
    timing_out: dict | None = None,
):
    t_req_start = request_start_time if request_start_time is not None else time.perf_counter()
    metrics: dict[str, float | None] = {
        "auth_setup_ms": None,
        "user_message_save_ms": None,
        "history_db_ms": None,
        "tokenization_ms": None,
        "context_load_ms": None,
        "credit_reservation_ms": None,
        "openai_request_start_ms": None,
        "provider_first_chunk_ms": None,
        "provider_metadata_persist_ms": 0.0,
        "first_text_chunk_yield_ms": None,
        "provider_stream_completion_ms": None,
        "assistant_message_save_ms": None,
        "credit_settlement_ms": None,
        "settlement_total_ms": None,
        "total_request_ms": None,
    }

    if not client_request_id:
        client_request_id = str(uuid.uuid4())

    conversation = get_conversation(
        db,
        conversation_id,
    )

    if (
        conversation is None
        or conversation.user_id != user_id
    ):
        raise ValueError("Conversation not found")

    from app.services.ai_request import create_ai_request_log, finalize_ai_request_log
    from app.models.ai_request import RequestStatus, UsageSource
    ai_request = create_ai_request_log(db, client_request_id, user_id, conversation_id)
    # Capture ai_request_id before subsequent commits expire ORM attributes (Stage 1B)
    ai_request_id = ai_request.id
    metrics["auth_setup_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 2)

    t_user_msg0 = time.perf_counter()
    save_message(
        db,
        conversation_id,
        "user",
        user_message,
    )
    metrics["user_message_save_ms"] = round((time.perf_counter() - t_user_msg0) * 1000.0, 2)

    from app.services.context_manager import ContextManager
    from app.services.pricing import calculate_cost
    from app.services.credit_manager import reserve_credits, finalize_and_settle_credits
    from app.core.config import settings

    context_manager = ContextManager()
    is_first_message, context_data = _load_bounded_chat_context(
        db=db,
        conversation_id=conversation_id,
        user_message=user_message,
        system_prompt=SYSTEM_PROMPT,
        context_manager=context_manager,
        timing_out=metrics,
    )

    if is_first_message:
        from app.services.title_generator import dispatch_background_title
        dispatch_background_title(conversation_id, user_message)

    contents = context_data["bounded_history"] + [{"role": "user", "content": user_message}]

    t_reserve0 = time.perf_counter()
    # Calculate max required cost
    max_cost_result = calculate_cost(
        provider="openai",
        model=settings.OPENAI_MODEL,
        prompt_tokens=context_data["estimated_input_tokens"],
        completion_tokens=context_data["available_output_budget"],
        cached_tokens=0  # Safest assumption: nothing is cached
    )

    try:
        # Attempt to reserve credits. This holds a row lock momentarily and commits.
        reserved_amount = reserve_credits(
            db=db,
            user_id=user_id,
            request_id=ai_request_id,
            max_cost=max_cost_result.bazzix_credits
        )
        metrics["credit_reservation_ms"] = round((time.perf_counter() - t_reserve0) * 1000.0, 2)
    except Exception as e:
        metrics["credit_reservation_ms"] = round((time.perf_counter() - t_reserve0) * 1000.0, 2)
        # If reservation fails (e.g. InsufficientCreditsError), request cannot proceed.
        # Mark AIRequestLog as FAILED so it does not remain PENDING forever.
        t_settle0 = time.perf_counter()
        finalize_ai_request_log(db, ai_request, status=RequestStatus.FAILED)
        metrics["credit_settlement_ms"] = round((time.perf_counter() - t_settle0) * 1000.0, 2)
        metrics["settlement_total_ms"] = metrics["credit_settlement_ms"]
        metrics["total_request_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 2)
        if timing_out is not None:
            timing_out.update(metrics)
        _emit_chat_timing_log({
            "event": "chat_timing",
            "endpoint": "/chat",
            "client_request_id": client_request_id,
            "ai_request_id": ai_request_id,
            "conversation_id": conversation_id,
            "user_id": user_id,
            "is_first_message": is_first_message,
            "status": RequestStatus.FAILED.value,
            "error_category": type(e).__name__,
            **metrics,
        })
        raise e

    ai_response = None
    usage_data = None
    provider_error = False
    error_category: str | None = None
    metrics["openai_request_start_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 2)
    t_provider0 = time.perf_counter()

    try:
        ai_response, usage_data = await structured_chat(
            contents,
            SYSTEM_PROMPT,
            return_usage=True
        )
        provider_dur_ms = round((time.perf_counter() - t_provider0) * 1000.0, 2)
        metrics["provider_first_chunk_ms"] = provider_dur_ms
        metrics["provider_stream_completion_ms"] = provider_dur_ms

        t_asst_save0 = time.perf_counter()
        save_message(
            db,
            conversation_id,
            "assistant",
            ai_response,
        )
        metrics["assistant_message_save_ms"] = round((time.perf_counter() - t_asst_save0) * 1000.0, 2)
    except Exception as e:
        if metrics["provider_stream_completion_ms"] is None:
            metrics["provider_stream_completion_ms"] = round((time.perf_counter() - t_provider0) * 1000.0, 2)
        provider_error = True
        error_category = type(e).__name__
        raise e
    finally:
        req_id = None
        prompt_t = None
        comp_t = None
        cached_t = None
        src = None

        if usage_data:
            prompt_t = usage_data.get("prompt_tokens")
            comp_t = usage_data.get("completion_tokens")
            cached_t = usage_data.get("cached_tokens")
            req_id = usage_data.get("provider_request_id")
            src = UsageSource.PROVIDER

        t_settle0 = time.perf_counter()
        final_status = (
            RequestStatus.COMPLETED
            if (not provider_error and ai_response is not None)
            else RequestStatus.FAILED
        )
        finalize_and_settle_credits(
            db, ai_request,
            status=final_status,
            provider_request_id=req_id,
            prompt_tokens=prompt_t,
            completion_tokens=comp_t,
            cached_tokens=cached_t,
            usage_source=src
        )
        metrics["credit_settlement_ms"] = round((time.perf_counter() - t_settle0) * 1000.0, 2)
        asst_ms = metrics["assistant_message_save_ms"] or 0.0
        metrics["settlement_total_ms"] = round(asst_ms + metrics["credit_settlement_ms"], 2)
        metrics["total_request_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 2)
        if timing_out is not None:
            timing_out.update(metrics)
        _emit_chat_timing_log({
            "event": "chat_timing",
            "endpoint": "/chat",
            "client_request_id": client_request_id,
            "ai_request_id": ai_request_id,
            "conversation_id": conversation_id,
            "user_id": user_id,
            "is_first_message": is_first_message,
            "status": final_status.value,
            "error_category": error_category,
            **metrics,
        })

    return ai_response


async def process_chat_stream(
    db: Session,
    user_id: int,
    conversation_id: int,
    user_message: str,
    client_request_id: str,
    request_start_time: float | None = None,
    timing_out: dict | None = None,
):
    t_req_start = request_start_time if request_start_time is not None else time.perf_counter()
    metrics: dict[str, float | None] = {
        "auth_setup_ms": None,
        "user_message_save_ms": None,
        "history_db_ms": None,
        "tokenization_ms": None,
        "context_load_ms": None,
        "credit_reservation_ms": None,
        "openai_request_start_ms": None,
        "provider_first_chunk_ms": None,
        "provider_metadata_persist_ms": 0.0,
        "first_text_chunk_yield_ms": None,
        "provider_stream_completion_ms": None,
        "assistant_message_save_ms": None,
        "credit_settlement_ms": None,
        "settlement_total_ms": None,
        "total_request_ms": None,
    }

    conversation = get_conversation(
        db,
        conversation_id,
    )

    if (
        conversation is None
        or conversation.user_id != user_id
    ):
        raise ValueError("Conversation not found")

    from app.services.ai_request import create_ai_request_log, finalize_ai_request_log
    from app.models.ai_request import RequestStatus, UsageSource
    ai_request = create_ai_request_log(db, client_request_id, user_id, conversation_id)
    # Capture ai_request_id before subsequent commits expire ORM attributes (Stage 1B)
    ai_request_id = ai_request.id
    metrics["auth_setup_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 2)

    t_user_msg0 = time.perf_counter()
    save_message(
        db,
        conversation_id,
        "user",
        user_message,
    )
    metrics["user_message_save_ms"] = round((time.perf_counter() - t_user_msg0) * 1000.0, 2)

    from app.services.context_manager import ContextManager
    from app.services.pricing import calculate_cost
    from app.services.credit_manager import reserve_credits, finalize_and_settle_credits
    from app.core.config import settings

    context_manager = ContextManager()
    is_first_message, context_data = _load_bounded_chat_context(
        db=db,
        conversation_id=conversation_id,
        user_message=user_message,
        system_prompt=SYSTEM_PROMPT,
        context_manager=context_manager,
        timing_out=metrics,
    )

    if is_first_message:
        from app.services.title_generator import dispatch_background_title
        dispatch_background_title(conversation_id, user_message)

    contents = context_data["bounded_history"] + [{"role": "user", "content": user_message}]
    
    t_reserve0 = time.perf_counter()
    # Calculate max required cost
    max_cost_result = calculate_cost(
        provider="openai",
        model=settings.OPENAI_MODEL,
        prompt_tokens=context_data["estimated_input_tokens"],
        completion_tokens=context_data["available_output_budget"],
        cached_tokens=0 # Safest assumption: nothing is cached
    )
    
    try:
        # Attempt to reserve credits. This holds a row lock momentarily and commits.
        reserved_amount = reserve_credits(
            db=db,
            user_id=user_id,
            request_id=ai_request_id,
            max_cost=max_cost_result.bazzix_credits
        )
        metrics["credit_reservation_ms"] = round((time.perf_counter() - t_reserve0) * 1000.0, 2)
    except Exception as e:
        metrics["credit_reservation_ms"] = round((time.perf_counter() - t_reserve0) * 1000.0, 2)
        # If reservation fails (e.g. InsufficientCreditsError), the request cannot proceed.
        # Mark the AIRequestLog as FAILED so it does not remain PENDING forever.
        t_settle0 = time.perf_counter()
        finalize_ai_request_log(db, ai_request, status=RequestStatus.FAILED)
        metrics["credit_settlement_ms"] = round((time.perf_counter() - t_settle0) * 1000.0, 2)
        metrics["settlement_total_ms"] = metrics["credit_settlement_ms"]
        metrics["total_request_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 2)
        if timing_out is not None:
            timing_out.update(metrics)
        _emit_chat_timing_log({
            "event": "chat_timing",
            "endpoint": "/chat/stream",
            "client_request_id": client_request_id,
            "ai_request_id": ai_request_id,
            "conversation_id": conversation_id,
            "user_id": user_id,
            "is_first_message": is_first_message,
            "status": RequestStatus.FAILED.value,
            "error_category": type(e).__name__,
            **metrics,
        })
        raise e

    metrics["openai_request_start_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 2)
    if timing_out is not None:
        timing_out.update(metrics)

    async def sse_generator():
        full_response = ""
        usage_data = None
        stream_provider_request_id: str | None = None
        is_completed = False
        disconnect_interrupted = False
        provider_error = False
        error_category: str | None = None
        t_stream_start = time.perf_counter()
        saw_first_provider_chunk = False
        saw_first_text_chunk = False
        metadata_capture_s = 0.0
        try:
            async for chunk in structured_chat_stream(
                contents, 
                SYSTEM_PROMPT, 
                max_completion_tokens=context_data["available_output_budget"]
            ):
                if not saw_first_provider_chunk:
                    saw_first_provider_chunk = True
                    metrics["provider_first_chunk_ms"] = round((time.perf_counter() - t_stream_start) * 1000.0, 2)

                if isinstance(chunk, dict):
                    if chunk.get("type") == "metadata":
                        # Stage 1C: Capture provider_request_id in memory instead of
                        # committing before the first text chunk is yielded.
                        t_meta0 = time.perf_counter()
                        if chunk.get("provider_request_id"):
                            stream_provider_request_id = chunk.get("provider_request_id")
                        metadata_capture_s += time.perf_counter() - t_meta0
                    elif chunk.get("type") == "content":
                        text = chunk.get("content", "")
                        full_response += text
                        if not saw_first_text_chunk and text:
                            saw_first_text_chunk = True
                            metrics["first_text_chunk_yield_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 2)
                        yield text
                    elif chunk.get("type") == "usage":
                        usage_data = chunk
                else:
                    full_response += chunk
                    if not saw_first_text_chunk and chunk:
                        saw_first_text_chunk = True
                        metrics["first_text_chunk_yield_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 2)
                    yield chunk

            metrics["provider_stream_completion_ms"] = round((time.perf_counter() - t_stream_start) * 1000.0, 2)
            t_asst_save0 = time.perf_counter()
            save_message(
                db,
                conversation_id,
                "assistant",
                full_response,
            )
            metrics["assistant_message_save_ms"] = round((time.perf_counter() - t_asst_save0) * 1000.0, 2)
            is_completed = True
        except GeneratorExit:
            print("Stream interrupted by client disconnect.")
            disconnect_interrupted = True
            error_category = "GeneratorExit"
            if metrics["provider_stream_completion_ms"] is None:
                metrics["provider_stream_completion_ms"] = round((time.perf_counter() - t_stream_start) * 1000.0, 2)
            raise
        except Exception as e:
            print(f"Error during streaming: {e}")
            provider_error = True
            error_category = type(e).__name__
            if metrics["provider_stream_completion_ms"] is None:
                metrics["provider_stream_completion_ms"] = round((time.perf_counter() - t_stream_start) * 1000.0, 2)
            raise e
        finally:
            metrics["provider_metadata_persist_ms"] = round(metadata_capture_s * 1000.0, 2)
            # We must settle the reservation regardless of how the stream ended.
            req_id = stream_provider_request_id
            prompt_t = None
            comp_t = None
            cached_t = None
            src = None
            
            if usage_data:
                prompt_t = usage_data.get("prompt_tokens")
                comp_t = usage_data.get("completion_tokens")
                cached_t = usage_data.get("cached_tokens")
                if usage_data.get("provider_request_id"):
                    req_id = usage_data.get("provider_request_id")
                src = UsageSource.PROVIDER

            final_status = RequestStatus.FAILED
            if is_completed:
                final_status = RequestStatus.COMPLETED
                t_settle0 = time.perf_counter()
                finalize_and_settle_credits(
                    db, ai_request,
                    status=RequestStatus.COMPLETED,
                    provider_request_id=req_id,
                    prompt_tokens=prompt_t,
                    completion_tokens=comp_t,
                    cached_tokens=cached_t,
                    usage_source=src
                )
                metrics["credit_settlement_ms"] = round((time.perf_counter() - t_settle0) * 1000.0, 2)
            elif disconnect_interrupted:
                if full_response.strip():
                    final_status = RequestStatus.PARTIAL
                    t_asst_save0 = time.perf_counter()
                    save_message(db, conversation_id, "assistant", full_response)
                    metrics["assistant_message_save_ms"] = round((time.perf_counter() - t_asst_save0) * 1000.0, 2)
                    t_settle0 = time.perf_counter()
                    finalize_and_settle_credits(
                        db, ai_request,
                        status=RequestStatus.PARTIAL,
                        provider_request_id=req_id,
                        prompt_tokens=prompt_t,
                        completion_tokens=comp_t,
                        cached_tokens=cached_t,
                        usage_source=src
                    )
                    metrics["credit_settlement_ms"] = round((time.perf_counter() - t_settle0) * 1000.0, 2)
                else:
                    final_status = RequestStatus.FAILED
                    t_settle0 = time.perf_counter()
                    finalize_and_settle_credits(
                        db, ai_request,
                        status=RequestStatus.FAILED,
                        provider_request_id=req_id,
                        prompt_tokens=prompt_t,
                        completion_tokens=comp_t,
                        cached_tokens=cached_t,
                        usage_source=src
                    )
                    metrics["credit_settlement_ms"] = round((time.perf_counter() - t_settle0) * 1000.0, 2)
            elif provider_error:
                if full_response.strip():
                    t_asst_save0 = time.perf_counter()
                    save_message(db, conversation_id, "assistant", full_response)
                    metrics["assistant_message_save_ms"] = round((time.perf_counter() - t_asst_save0) * 1000.0, 2)
                final_status = RequestStatus.FAILED
                # Explicitly mark FAILED if provider API threw an exception, even if partial text arrived.
                t_settle0 = time.perf_counter()
                finalize_and_settle_credits(
                    db, ai_request,
                    status=RequestStatus.FAILED,
                    provider_request_id=req_id,
                    prompt_tokens=prompt_t,
                    completion_tokens=comp_t,
                    cached_tokens=cached_t,
                    usage_source=src
                )
                metrics["credit_settlement_ms"] = round((time.perf_counter() - t_settle0) * 1000.0, 2)
            else:
                # Catch-all
                final_status = RequestStatus.FAILED
                t_settle0 = time.perf_counter()
                finalize_and_settle_credits(
                    db, ai_request,
                    status=RequestStatus.FAILED,
                    provider_request_id=req_id,
                    prompt_tokens=prompt_t,
                    completion_tokens=comp_t,
                    cached_tokens=cached_t,
                    usage_source=src
                )
                metrics["credit_settlement_ms"] = round((time.perf_counter() - t_settle0) * 1000.0, 2)

            asst_ms = metrics["assistant_message_save_ms"] or 0.0
            settle_ms = metrics["credit_settlement_ms"] or 0.0
            metrics["settlement_total_ms"] = round(asst_ms + settle_ms, 2)
            metrics["total_request_ms"] = round((time.perf_counter() - t_req_start) * 1000.0, 2)
            if timing_out is not None:
                timing_out.update(metrics)
            _emit_chat_timing_log({
                "event": "chat_timing",
                "endpoint": "/chat/stream",
                "client_request_id": client_request_id,
                "ai_request_id": ai_request_id,
                "conversation_id": conversation_id,
                "user_id": user_id,
                "is_first_message": is_first_message,
                "status": final_status.value,
                "error_category": error_category,
                **metrics,
            })

    return sse_generator()

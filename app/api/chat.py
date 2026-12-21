from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
import json
import time
from sqlalchemy.orm import Session

from app.db.dependencies import get_db
from app.core.dependencies import get_current_user

from app.schemas.message import (
    ChatRequest,
    ChatResponse,
)

from app.services.chat import (
    build_server_timing_header,
    process_chat,
    process_chat_stream,
)
from app.services.ai_request import DuplicateRequestError
from app.services.credit_manager import InsufficientCreditsError
from app.core.rate_limit import rate_limiter

router = APIRouter(
    prefix="/chat",
    tags=["Chat"],
)


def _record_request_start(req: Request) -> None:
    req.state.timing_start = time.perf_counter()


@router.post(
    "",
    response_model=ChatResponse,
    dependencies=[
        Depends(_record_request_start),
        Depends(rate_limiter(limit=20, window=60)),
    ],
)
async def chat(
    request: ChatRequest,
    req_obj: Request,
    response_obj: Response,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    req_start = getattr(req_obj.state, "timing_start", time.perf_counter())
    timing_metrics: dict[str, float | None] = {}

    try:
        response = await process_chat(
            db,
            current_user.id,
            request.conversation_id,
            request.message,
            request.client_request_id,
            request_start_time=req_start,
            timing_out=timing_metrics,
        )
        server_timing = build_server_timing_header(timing_metrics)
        if server_timing:
            response_obj.headers["Server-Timing"] = server_timing

        return ChatResponse(
            response=response,
        )

    except ValueError as e:
        raise HTTPException(
            status_code=404,
            detail=str(e)
        )

    except DuplicateRequestError as e:
        raise HTTPException(
            status_code=409,
            detail=str(e)
        )

    except InsufficientCreditsError as e:
        raise HTTPException(
            status_code=402,
            detail=str(e)
        )

    except RuntimeError as e:
        import traceback

        traceback.print_exc()
        print(f"\nFULL ERROR: {repr(e)}\n")

        raise HTTPException(
            status_code=503,
            detail=str(e)
        )


@router.post(
    "/stream",
    dependencies=[
        Depends(_record_request_start),
        Depends(rate_limiter(limit=20, window=60)),
    ],
)
async def chat_stream(
    request: ChatRequest,
    req_obj: Request,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    req_start = getattr(req_obj.state, "timing_start", time.perf_counter())
    timing_metrics: dict[str, float | None] = {}

    try:
        generator = await process_chat_stream(
            db,
            current_user.id,
            request.conversation_id,
            request.message,
            request.client_request_id,
            request_start_time=req_start,
            timing_out=timing_metrics,
        )
        server_timing = build_server_timing_header(timing_metrics)
        response_headers = {"Server-Timing": server_timing} if server_timing else {}

        async def sse_event_generator():
            try:
                async for chunk in generator:
                    if await req_obj.is_disconnected():
                        print("Client disconnected. Aborting response stream.")
                        break
                    yield f"data: {json.dumps({'content': chunk})}\n\n"
            except Exception as e:
                print(f"Error yielding stream chunks: {e}")
                yield f"event: error\ndata: {json.dumps({'detail': str(e)})}\n\n"

        return StreamingResponse(
            sse_event_generator(),
            media_type="text/event-stream",
            headers=response_headers,
        )

    except ValueError as e:
        raise HTTPException(
            status_code=404,
            detail=str(e)
        )

    except DuplicateRequestError as e:
        raise HTTPException(
            status_code=409,
            detail=str(e)
        )

    except InsufficientCreditsError as e:
        raise HTTPException(
            status_code=402,
            detail=str(e)
        )

    except RuntimeError as e:
        import traceback

        traceback.print_exc()
        print(f"\nFULL ERROR: {repr(e)}\n")

        raise HTTPException(
            status_code=503,
            detail=str(e)
        )

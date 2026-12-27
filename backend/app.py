import asyncio
import contextlib
import json
import logging
import os
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

# Ensure backend directory is importable regardless of launch cwd
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from genie_agent import get_agent_runner
from mcp_server import build_mcp_asgi_app, mcp_server
from models import (
    AddToCartRequest,
    CancelOrderRequest,
    ChatRequest,
    EvalTokenRequest,
    LoginRequest,
    PlaceOrderRequest,
    PreviewOrderRequest,
    ProfileUpdateRequest,
    SignupRequest,
    TitleRequest,
    TTSRequest,
    UpdateCartItemRequest,
)
from store import get_store

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("TwiggyApp")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    store = get_store()
    store._main_loop = asyncio.get_running_loop()
    # Build streamable HTTP app before entering session_manager.run()
    _ = mcp_app  # ensure streamable_http_app has initialized session_manager
    async with mcp_server.session_manager.run():
        logger.info("[APP] Twiggy Genie backend + Streamable HTTP /mcp server started.")
        yield
    logger.info("[APP] Twiggy Genie shutting down.")


fastapi_app = FastAPI(
    title="Twiggy Genie API",
    description="Twiggy Commerce API, Remote Streamable HTTP MCP Server (/mcp), and Genie Web Agent",
    version="1.0.0",
    lifespan=lifespan,
)

fastapi_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@fastapi_app.middleware("http")
async def add_no_cache_header(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.endswith(".js") or path.endswith(".css") or path == "/":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


# ------------------------------------------------------------------ #
# Auth Helpers
# ------------------------------------------------------------------ #

def get_current_user(
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    raw_token = authorization or token
    user = get_store().get_user_by_token(raw_token)
    if not user:
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Provide Authorization: Bearer <token>.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


# ------------------------------------------------------------------ #
# Health & Required Eval Token Contract
# ------------------------------------------------------------------ #

@fastapi_app.get("/api/health")
async def health():
    store = get_store()
    return {
        "status": "ok",
        "service": "twiggy-genie",
        "restaurants": len(store.restaurants),
        "dishes": len(store.dishes),
    }


@fastapi_app.post("/api/eval/token")
async def create_eval_token(req: EvalTokenRequest):
    """
    Required contract for automated evaluation tests:
    Creates a fresh user with the given diet/allergens/city/budget profile
    and returns {"token": "...", "user": {...}} usable as the MCP bearer token.
    """
    res = get_store().create_eval_user(
        diet=req.diet,
        allergens=req.allergens,
        city=req.city,
        budget=req.budget,
        address=req.address,
    )
    return res


# ------------------------------------------------------------------ #
# Auth & Profile Endpoints (M1)
# ------------------------------------------------------------------ #

@fastapi_app.post("/api/auth/signup")
async def signup(req: SignupRequest):
    try:
        return get_store().signup(
            name=req.name,
            email=req.email,
            password=req.password,
            city=req.city,
            address=req.address,
            diet=req.diet,
            allergens=req.allergens,
            budget=req.budget,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@fastapi_app.post("/api/auth/login")
async def login(req: LoginRequest):
    try:
        return get_store().login(email=req.email, password=req.password)
    except ValueError as err:
        raise HTTPException(status_code=401, detail=str(err))


@fastapi_app.post("/api/auth/demo")
async def demo_login():
    store = get_store()
    uid = store.users_by_email.get("demo@twiggy.in")
    if not uid:
        return store.create_eval_user(diet="veg", allergens=["peanut"], city="Bengaluru", budget=500.0)
    user = store.users_by_id[uid]
    return {"token": user["token"], "user": store.public_user(user)}


@fastapi_app.get("/api/auth/me")
@fastapi_app.get("/api/profile")
async def get_profile(user: Dict[str, Any] = Depends(get_current_user)):
    return {"user": get_store().public_user(user)}


@fastapi_app.put("/api/profile")
async def update_profile(req: ProfileUpdateRequest, user: Dict[str, Any] = Depends(get_current_user)):
    try:
        updated = get_store().update_profile(user["user_id"], req.model_dump(exclude_unset=True))
        return {"user": updated}
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@fastapi_app.get("/api/preferences")
async def get_preferences(user: Dict[str, Any] = Depends(get_current_user)):
    return get_store().get_user_preferences(user)


# ------------------------------------------------------------------ #
# Commerce API Endpoints (M2)
# ------------------------------------------------------------------ #

@fastapi_app.get("/api/restaurants")
async def search_restaurants(
    city: Optional[str] = None,
    cuisine: Optional[str] = None,
    query: Optional[str] = None,
    veg_only: Optional[bool] = None,
    diet: Optional[str] = None,
    max_price: Optional[float] = None,
    min_rating: Optional[float] = None,
    max_eta: Optional[int] = None,
    spice_min: Optional[int] = None,
    include_closed: bool = False,
    limit: int = 12,
    user: Dict[str, Any] = Depends(get_current_user),
):
    return get_store().search_restaurants(
        user=user,
        city=city,
        cuisine=cuisine,
        query=query,
        veg_only=veg_only,
        diet=diet,
        max_price=max_price,
        min_rating=min_rating,
        max_eta_minutes=max_eta,
        spice_min=spice_min,
        include_closed=include_closed,
        limit=limit,
    )


@fastapi_app.get("/api/restaurants/{restaurant_id}/menu")
async def get_restaurant_menu(
    restaurant_id: str,
    query: Optional[str] = None,
    max_price: Optional[float] = None,
    max_eta: Optional[int] = None,
    spice_min: Optional[int] = None,
    safe_only: bool = False,
    user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        return get_store().get_menu(
            user=user,
            restaurant_id=restaurant_id,
            query=query,
            max_price=max_price,
            max_eta_minutes=max_eta,
            spice_min=spice_min,
            safe_only=safe_only,
        )
    except ValueError as err:
        raise HTTPException(status_code=404, detail=str(err))


@fastapi_app.get("/api/cart")
async def view_cart(user: Dict[str, Any] = Depends(get_current_user)):
    return get_store().view_cart(user)


@fastapi_app.post("/api/cart/items")
async def add_cart_item(req: AddToCartRequest, user: Dict[str, Any] = Depends(get_current_user)):
    try:
        return get_store().add_to_cart(
            user=user,
            dish_id=req.dish_id,
            quantity=req.quantity,
            replace_cart=req.replace_cart,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@fastapi_app.patch("/api/cart/items/{dish_id}")
async def update_cart_item(
    dish_id: str, req: UpdateCartItemRequest, user: Dict[str, Any] = Depends(get_current_user)
):
    try:
        return get_store().update_cart_item(user=user, dish_id=dish_id, quantity=req.quantity)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@fastapi_app.delete("/api/cart")
async def clear_cart(user: Dict[str, Any] = Depends(get_current_user)):
    return get_store().clear_cart(user)


@fastapi_app.post("/api/orders/preview")
async def preview_order(req: PreviewOrderRequest, user: Dict[str, Any] = Depends(get_current_user)):
    try:
        return get_store().preview_order(
            user=user,
            delivery_address=req.delivery_address,
            confirm_above_2000=req.confirm_above_2000,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@fastapi_app.post("/api/orders/place")
async def place_order(req: PlaceOrderRequest, user: Dict[str, Any] = Depends(get_current_user)):
    try:
        return get_store().place_order(
            user=user,
            confirmation_id=req.confirmation_id,
            delivery_address=req.delivery_address,
            confirm_high_value=req.confirm_high_value,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


@fastapi_app.get("/api/orders/stream")
async def stream_orders(user: Dict[str, Any] = Depends(get_current_user)):
    """SSE endpoint pushing live order status updates into the UI (G3)."""
    store = get_store()
    uid = user["user_id"]
    queue = store.subscribe_orders(uid)

    async def event_gen():
        try:
            # Push initial snapshot
            initial = store.list_orders(user)[:5]
            yield f"data: {json.dumps({'type': 'snapshot', 'orders': initial})}\n\n"
            while True:
                try:
                    order = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps({'type': 'order_update', 'order': order})}\n\n"
                except asyncio.TimeoutError:
                    yield "data: {\"type\": \"ping\"}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            store.unsubscribe_orders(uid, queue)

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@fastapi_app.get("/api/orders")
async def list_orders(user: Dict[str, Any] = Depends(get_current_user)):
    return {"orders": get_store().list_orders(user)}


@fastapi_app.get("/api/orders/{order_id}")
async def track_order(order_id: str, user: Dict[str, Any] = Depends(get_current_user)):
    try:
        return get_store().track_order(user=user, order_id=order_id)
    except ValueError as err:
        raise HTTPException(status_code=404, detail=str(err))


@fastapi_app.post("/api/orders/{order_id}/cancel")
async def cancel_order(
    order_id: str,
    req: Optional[CancelOrderRequest] = None,
    user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        reason = req.reason if req else "Cancelled by user"
        return get_store().cancel_order(user=user, order_id=order_id, reason=reason or "Cancelled by user")
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))


# ------------------------------------------------------------------ #
# Genie Streaming Chat & Thread History (M4 + G1)
# ------------------------------------------------------------------ #

def _thread_key(user_id: str, thread_id: str) -> str:
    return f"{user_id}::{thread_id}"


@fastapi_app.get("/api/threads")
async def get_threads(user: Dict[str, Any] = Depends(get_current_user)):
    store = get_store()
    prefix = f"{user['user_id']}::"
    tids = [k[len(prefix):] for k in store.chat_history.keys() if k.startswith(prefix)]
    return {"threads": tids}


@fastapi_app.post("/api/generate-title")
async def generate_title(req: TitleRequest):
    words = [w for w in req.message.strip().split() if len(w) > 2]
    title = " ".join(words[:3]).title() if words else "Food Order"
    return {"title": title[:32]}


@fastapi_app.get("/api/history/{thread_id}")
async def get_history(thread_id: str, user: Dict[str, Any] = Depends(get_current_user)):
    key = _thread_key(user["user_id"], thread_id)
    msgs = get_store().chat_history.get(key, [])
    return {"messages": msgs}


@fastapi_app.delete("/api/history/{thread_id}")
async def delete_history(thread_id: str, user: Dict[str, Any] = Depends(get_current_user)):
    key = _thread_key(user["user_id"], thread_id)
    get_store().chat_history.pop(key, None)
    get_agent_runner().clear_thread(key)
    return {"success": True}


@fastapi_app.post("/api/chat")
async def chat_endpoint(req: ChatRequest, user: Dict[str, Any] = Depends(get_current_user)):
    store = get_store()
    raw_tid = req.thread_id or f"thread_{uuid.uuid4().hex[:8]}"
    scoped_tid = _thread_key(user["user_id"], raw_tid)
    history = store.chat_history.setdefault(scoped_tid, [])
    history.append(
        {
            "role": "user",
            "text": req.message,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )

    queue: asyncio.Queue = asyncio.Queue()
    runner = get_agent_runner()

    async def event_generator():
        task = asyncio.create_task(
            runner.run_turn(
                user=user,
                message=req.message,
                thread_id=scoped_tid,
                stream_queue=queue,
            )
        )
        while not task.done() or not queue.empty():
            try:
                evt = await asyncio.wait_for(queue.get(), timeout=0.05)
                yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                queue.task_done()
            except asyncio.TimeoutError:
                continue
            except Exception as exc:
                yield f"data: {json.dumps({'type': 'error', 'content': str(exc)})}\n\n"
                break

        try:
            res = await task
            history.append(
                {
                    "role": "assistant",
                    "text": res["response"],
                    "tool_trace": res["tool_trace"],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
            yield f"data: {json.dumps({'type': 'state', 'cart': res['cart'], 'orders': res['orders'], 'tool_trace': res['tool_trace'], 'latency_ms': res['latency_ms']}, ensure_ascii=False)}\n\n"
        except Exception as exc:
            yield f"data: {json.dumps({'type': 'error', 'content': str(exc)})}\n\n"

        yield "data: {\"type\": \"done\"}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@fastapi_app.post("/api/tts")
async def text_to_speech(req: TTSRequest, user: Dict[str, Any] = Depends(get_current_user)):
    """
    Free neural Text-to-Speech endpoint using edge-tts (Microsoft Edge Neural voices)
    with gTTS fallback. Requires no paid API keys.
    """
    import io
    import re

    raw = (req.text or "").strip()
    # Strip markdown tables, code ticks, and symbols for natural speech
    lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("|")]
    clean = " ".join(lines)
    clean = re.sub(r"[`*#_~]", "", clean)
    clean = clean.replace("₹", "rupees ")
    clean = re.sub(r"\s+", " ", clean).strip()[:500]
    if not clean:
        clean = "Ready to help with your food order."

    # 1. Try edge-tts (free neural Indian English voice)
    try:
        import edge_tts

        voice = req.voice or "en-IN-NeerjaNeural"
        communicate = edge_tts.Communicate(clean, voice)
        buf = io.BytesIO()
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                buf.write(chunk["data"])
        audio_bytes = buf.getvalue()
        if audio_bytes:
            return StreamingResponse(io.BytesIO(audio_bytes), media_type="audio/mpeg")
    except Exception as exc:
        logger.warning(f"[TTS] edge-tts failed ({exc}), falling back to gTTS.")

    # 2. Fallback to gTTS (free Google TTS)
    try:
        from gtts import gTTS

        def _synth_gtts() -> bytes:
            out = io.BytesIO()
            gTTS(text=clean, lang="en", tld="co.in").write_to_fp(out)
            return out.getvalue()

        audio_bytes = await asyncio.to_thread(_synth_gtts)
        return StreamingResponse(io.BytesIO(audio_bytes), media_type="audio/mpeg")
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"TTS unavailable: {exc}")


# Static frontend mounted at root
FRONTEND_DIR = os.path.join(os.path.dirname(BACKEND_DIR), "frontend")
os.makedirs(FRONTEND_DIR, exist_ok=True)
fastapi_app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")


# Wrap FastAPI with zero-redirect /mcp Streamable HTTP router
mcp_app = build_mcp_asgi_app()


class MCPRouterMiddleware:
    def __init__(self, main_app: ASGIApp, mcp_asgi: ASGIApp) -> None:
        self.main_app = main_app
        self.mcp_asgi = mcp_asgi

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") in ("/mcp", "/mcp/"):
            new_scope = dict(scope, path="/", raw_path=b"/")
            await self.mcp_asgi(new_scope, receive, send)
            return
        await self.main_app(scope, receive, send)


app = MCPRouterMiddleware(fastapi_app, mcp_app)


def main():
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("backend.app:app", host="0.0.0.0", port=port, reload=False)


if __name__ == "__main__":
    main()

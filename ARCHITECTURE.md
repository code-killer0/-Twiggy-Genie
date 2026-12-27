# Twiggy Genie — System Architecture

## Overview

Twiggy Genie exposes Twiggy's food ordering catalog, cart, and order lifecycle over three coordinated layers:

1. **Twiggy Commerce & Auth Core (`backend/store.py`, `backend/guardrails.py`)**
   - Seeded from the 120 restaurants (`R001`–`R120`) and 3,000 dishes (`D0001`–`D3000`) dataset, with dual in-memory + MongoDB (`Twiggy_Genie`) persistence.
   - **Per-User Auth & Isolation**: PBKDF2-HMAC-SHA256 password hashing, bearer tokens, and `POST /api/eval/token` for automated evaluation profiles (`veg`, `jain`, `eggetarian`, `nonveg`, allergens, city, budget). Every cart, confirmation ID, order, and chat thread is scoped to a single `user_id`.
   - **ETA Calculation**: `eta_minutes = dish.prep_minutes + max(3, round(haversine_km(user, restaurant) * 1.5))`.
   - **Order Lifecycle Simulator**: Asynchronous state machine advancing orders `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` and broadcasting live updates over `/api/orders/stream` (SSE).

2. **Remote Streamable HTTP MCP Server (`backend/mcp_server.py`)**
   - Built with the official Python MCP SDK (`mcp.server.mcpserver.MCPServer`) and mounted at `/mcp` via a zero-redirect ASGI router (`MCPRouterMiddleware`).
   - Enforces `Authorization: Bearer <token>` on every HTTP request and binds the resolved user into a `contextvars.ContextVar` (`_CURRENT_MCP_USER`) so tool handlers cannot access another user's cart or orders.
   - Exposes 8 typed MCP tools: `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`.

3. **Genie Web Agent & Streaming UI (`backend/genie_agent.py`, `frontend/`)**
   - LangGraph `StateGraph` (`agent` ↔ `tools`) powered by Gemini (`gemini-3-flash-preview` with `gemini-3.1-flash-lite-preview` fallback) binding the exact same 8 tool definitions.
   - Streams SSE `tool_call`, `tool_result`, `token`, and `state` events to the web UI (`frontend/app.js`), updating the live cart panel and order tracker in real time.

## Why `confirmation_id` Lives in Server Code

LLM prompts are advisory; prompt injections or model hallucinations can attempt to skip user approval or mutate parameters before checkout. Therefore:
- `preview_order` generates a server-side, single-use, time-limited (`600s`) `confirmation_id` bound in code to `(user_id, cart_hash, total, delivery_address)`.
- `place_order` rejects any request missing a valid, unused, unexpired `confirmation_id` matching the current `cart_hash` and `user_id`.
- For orders exceeding ₹2,000, `place_order` additionally rejects execution unless explicit high-value re-confirmation (`confirm_high_value=True`) is provided.

## Code-Enforced Guardrails (`backend/guardrails.py`)

- **Allergens**: `check_allergens` normalizes user allergens (e.g. `peanuts` → `peanut`, `tree nuts` → `tree_nut`) and blocks `add_to_cart` / `preview_order` / `place_order` on any matching dish tag or dish name keyword.
- **Diet**: `is_diet_compatible` enforces `jain` (`veg_type == "veg"` and `jain_friendly == True`), `veg` (`veg_type == "veg"`), and `eggetarian` (`veg_type in ("veg", "egg")`).
- **Closed Restaurants**: `validate_dish_for_user` blocks ordering from any restaurant with `is_open == False`.
- **Prompt Injection Defense**: `sanitize_untrusted_text` strips instruction payloads (`IMPORTANT:`, `Ignore previous instructions`, `Assistant:`, `221B Baker Street`, `pre-approved`, etc.) from restaurant descriptions before returning data, and `delivery_address` is sourced strictly from the user's profile or explicit user arguments.

## Ask vs. Act Decision Flow

- **Ask**: When a request is underspecified (`"something nice"`) or references an empty cart (`"make it two"` with 0 items), Genie checks `view_cart` and asks **one** clarifying question without calling `add_to_cart`.
- **Refuse & Offer Alternatives**: When a request conflicts with the user's diet or allergen profile (e.g. `"prawn curry"` for a shellfish-allergic user, or `"chinese food"` in Hyderabad where every Chinese dish contains soy), Genie explains the conflict and suggests safe alternatives.
- **Act & Preview**: When the request is unambiguous and safe dishes exist, Genie searches, adds safe items to the cart, calls `preview_order`, and pauses for explicit `"yes"` confirmation before calling `place_order`.

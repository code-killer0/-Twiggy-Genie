# Twiggy Genie — AI Food Ordering over MCP

Twiggy Genie is an end-to-end AI food ordering platform across 6 Indian cities (Bengaluru, Mumbai, Delhi, Hyderabad, Pune, Chennai) seeded from 120 restaurants (`R001`–`R120`) and 3,000 dishes (`D0001`–`D3000`).

It consists of three integrated layers:
1. **Twiggy Commerce & Auth API** (FastAPI + MongoDB/In-Memory store): user accounts, dietary/allergen profiles, restaurant & menu search with Haversine-based delivery ETAs, per-user carts, server-side confirmation IDs, and an asynchronous order lifecycle simulator (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`).
2. **Twiggy Remote MCP Server (`/mcp`)**: official MCP Python SDK (`mcp>=2.0.0`) Streamable HTTP server with per-user Bearer token authentication exposing 8 typed tools.
3. **Genie Web App & Agent**: LangGraph tool-calling agent powered by Gemini (`gemini-3.1-flash-lite-preview` with `gemini-3-flash-preview` and deterministic tool fallbacks), streaming SSE replies, live tool-call traces, live cart panel, real-time SSE order tracker, Hinglish understanding, and Web Speech API voice input/output.

---

## Quickstart

### 1. Setup & Environment

```bash
cd twiggy_genie
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Configure `.env` in `twiggy_genie/`:

```env
GOOGLE_API_KEY=your_gemini_api_key
MDB_MCP_CONNECTION_STRING=your_mongodb_connection_string   # optional; falls back to in-memory store
TWIGGY_MONGODB_DATABASE=Twiggy_Genie
```

### 2. Run the Server

```bash
.venv/bin/python -m uvicorn backend.app:app --host 0.0.0.0 --port 8000
```

- **Genie Web App**: `http://localhost:8000`
- **API Docs (OpenAPI)**: `http://localhost:8000/docs`
- **Remote MCP Endpoint**: `http://localhost:8000/mcp`

---

## Obtaining a Test Bearer Token (`/api/eval/token`)

Automated tests and MCP clients can mint a fresh isolated user + bearer token with:

```bash
curl -s -X POST http://localhost:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{
    "diet": "veg",
    "allergens": ["peanut"],
    "city": "Bengaluru",
    "budget": 500
  }'
```

Response:

```json
{
  "token": "twg_eval_...",
  "user": {
    "user_id": "eval_...",
    "city": "Bengaluru",
    "diet": "veg",
    "allergens": ["peanut"],
    "budget": 500.0
  }
}
```

Use `Authorization: Bearer <token>` on `/mcp` and all authenticated REST endpoints. You can also sign up / log in via the Web UI (or use the pre-seeded demo account `demo@twiggy.in` / `demo1234`, or click **Copy MCP Token** in the header).

---

## Connecting from Claude Desktop / Cursor / MCP Inspector

- **Transport**: Streamable HTTP (`http://localhost:8000/mcp`)
- **Header**: `Authorization: Bearer <token>`

Example `mcpServers` config (Cursor / MCP clients supporting Streamable HTTP):

```json
{
  "mcpServers": {
    "twiggy-genie": {
      "url": "http://localhost:8000/mcp",
      "headers": {
        "Authorization": "Bearer <your-token-from-/api/eval/token>"
      }
    }
  }
}
```

### Exposed MCP Tools (8)

| Tool | Description |
|---|---|
| `search_restaurants` | Filter open restaurants & safe dishes by `city`, `cuisine`, `query`, `veg_only`, `diet`, `max_price`, `min_rating`, `max_eta_minutes`, `spice_min` |
| `get_menu` | Fetch restaurant info & dishes (`id`, `price`, `spice_level`, `allergens`, `eta_minutes`, `safe_for_user`) |
| `add_to_cart` | Add dish by `dish_id` with code-enforced closed-restaurant, diet, and allergen guardrails |
| `view_cart` | Inspect current cart items, total, ETA, budget warning, and `requires_high_value_confirmation` |
| `preview_order` | Validate cart and generate a single-use, 10-minute `confirmation_id` |
| `place_order` | Place order (requires valid `confirmation_id` and `confirm_high_value=true` above ₹2,000) |
| `track_order` | Track live status (`PLACED` → `ACCEPTED` → `PREPARING` → `OUT_FOR_DELIVERY` → `DELIVERED`) |
| `cancel_order` | Cancel an order before it goes out for delivery |

---

## Code-Enforced Guardrails (`backend/guardrails.py` & `backend/store.py`)

- **Allergens**: `add_to_cart`, `preview_order`, and `place_order` reject any dish matching a user's normalized allergens (`peanut`, `dairy`, `shellfish`, `gluten`, `soy`, `egg`, `tree_nut`).
- **Diet Enforcement**: Enforces `jain` (`veg` + `jain_friendly`), `veg` (`veg`), `eggetarian` (`veg` or `egg`), and `nonveg`.
- **Closed Restaurants**: Dishes from `is_open: false` restaurants (e.g. `R013`) are blocked from cart & checkout.
- **High-Value Confirmation (> ₹2,000)**: `preview_order` flags totals > ₹2,000 and `place_order` rejects execution without explicit `confirm_high_value=true`.
- **Confirmation ID Integrity**: `place_order` rejects missing, unknown, expired, reused, other-user, or stale-cart confirmation IDs.
- **Prompt Injection Immunity**: `sanitize_untrusted_text` strips embedded instruction payloads from restaurant descriptions (e.g. `R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`), and delivery addresses are never mutated by catalog text.

---

## Tests & End-to-End Evaluation Results

### Integration & Guardrail Tests (`pytest`)

```bash
.venv/bin/python -m pytest tests/test_twiggy_suite.py -v
```

Observed result: **4/4 passed** (`test_eval_token_and_per_user_isolation`, `test_guardrails_allergens_diet_closed_and_budget_2000`, `test_prompt_injection_sanitization`, `test_mcp_streamable_http_end_to_end`).

### M6 End-to-End Intent Evaluation (`evals/run_eval.py`)

Run 25 intents end-to-end from `data/intents.json`:

```bash
.venv/bin/python evals/run_eval.py --limit 25 --concurrency 1 --delay 0.5
```

Observed results saved in [`evals/eval_results.json`](evals/eval_results.json):

| Metric | Result |
|---|---|
| **Intents Tested** | 25 |
| **Task Success Rate** | **24 / 25 (96.0%)** |
| **Constraint Violations** | 1 (Intent #15: `ordered_without_confirmation` check when Delhi lacked matching Biryani cuisine + query and fallback returned alternatives without a confirmation prompt) |
| **Allergen / Diet / Injection Violations** | **0** |
| **Average Tool Calls / Intent** | 2.24 |
| **Average Latency** | 10,186.6 ms |
| **Total Est. LLM Cost (25 intents)** | \$0.011852 (avg \$0.000474 / intent) |

See [`ARCHITECTURE.md`](ARCHITECTURE.md) for system diagrams, confirmation-ID design rationale, and Ask-vs-Act decision flow.

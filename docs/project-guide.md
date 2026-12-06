# LifePilot AI: Project Guide

The whole project in one place: what's built, the folder layout, how a request flows through the
code, the key code, the system design, and interview questions with answers.

> Snippets are shortened to show the idea; the linked files have the full code.

---

## 1. What LifePilot is

A personal AI assistant you **chat** with, which **acts on your real data and verifies
everything it does**:

```
"Spent 250 on lunch at Cafe Madras"     → saved, read back from the DB, ✓ card
"What did I spend on food this week?"   → totals computed by SQL, not the model
"Delete my Swiggy expense"              → approval card → deleted only after you click
"paid for coffee at Starbucks"          → asks "how much?" instead of guessing
```

**Built so far:** Phase 1 (foundation), Phase 2 (auth), Phase 3 (AI assistant: providers, chat,
streaming, structured outputs and evals, tool calling, approvals), 3.6a (a LangGraph engine alongside
the hand-built one), and the start of Phase 5 (a real Finance page). About 250 automated tests.

**Stack:** FastAPI · SQLAlchemy 2 (async) · Alembic · PostgreSQL (Neon) + pgvector · Pydantic ·
LangGraph · OpenRouter (LLMs) · React 19 + Vite + TypeScript + Tailwind · Playwright.

---

## 2. Folder structure

```
LifePilot_AI/
├── backend/
│   ├── app/
│   │   ├── main.py                 app factory: logging, middleware, error handlers, routers
│   │   ├── core/                   CROSS-CUTTING (no business logic)
│   │   │   ├── config.py           typed settings from .env (fail fast)
│   │   │   ├── logging.py          JSON logs + request_id (ContextVar)
│   │   │   ├── middleware.py       request ID, one log line per request, safe 500s
│   │   │   ├── errors.py           AppError + the single error format
│   │   │   ├── security.py         Argon2id, JWT, refresh-token hashing
│   │   │   └── types.py            DecimalStr (money as fixed-point strings)
│   │   ├── db/                     engine, sessions, Base, model registry
│   │   ├── modules/                BUSINESS DOMAINS: must never import app.ai
│   │   │   ├── auth/               register/login, refresh sessions, Google OIDC
│   │   │   ├── users/              the user
│   │   │   ├── conversations/      conversations + messages (storage only)
│   │   │   ├── finance/            expenses: model, rules, summary
│   │   │   ├── actions/            pending actions: the approval state machine
│   │   │   └── health/             liveness / readiness
│   │   └── ai/                     LLM-FACING CODE: may call modules, never the reverse
│   │       ├── providers/          LLM interface + OpenRouter + Fake; retries, cost
│   │       ├── prompts/            versioned prompts (system, extraction)
│   │       ├── chat/               context window, agent (hand-built + LangGraph), SSE
│   │       ├── tools/              tool registry, finance tools, approvals proposal
│   │       ├── actions/            approve/reject endpoints (no LLM after the click)
│   │       ├── extraction/         text → validated expenses (structured outputs)
│   │       └── errors.py           client-facing AI errors
│   ├── migrations/versions/        7 Alembic migrations (users → … → pending_actions)
│   ├── tests/                      ~250 tests (unit, integration, isolation, both agent engines)
│   └── evals/                      real-model evals + saved results
├── apps/web/src/
│   ├── api/                        the ONLY place that talks to the backend (http, sse, chat, finance, actions)
│   ├── auth/                       AuthProvider, route guards (token kept in memory)
│   ├── features/                   one folder per screen: assistant, finance, dashboard, auth, settings
│   ├── components/                 layout (AppShell, Sidebar) + UI pieces
│   ├── lib/                        dates, formatting, useApi
│   └── theme/                      light/dark + accent tokens
└── docs/                           architecture, roadmap, learning notes, this guide
```

**The one rule that shapes everything:**
```
main ──► modules, ai, core, db
ai ────► modules, core, db       (the AI layer CALLS business services)
modules ► core, db               (business logic NEVER imports AI)
```
*The LLM is a client of the business logic, not part of it.* That is why "the model can never
run SQL" is enforced by the structure itself, not just promised.

---

## 3. System design

### 3.1 High-level architecture

```mermaid
flowchart LR
    B["Browser<br/>React + Vite"] -- "HTTPS JSON / SSE<br/>(Vite proxy: one origin)" --> API

    subgraph Backend["FastAPI: one process (modular monolith)"]
        API["Routers + middleware<br/>auth · request_id · errors"]
        AI["AI layer<br/>agent · tools · prompts · providers"]
        MOD["Business modules<br/>finance · conversations · actions · auth"]
        API --> AI
        API --> MOD
        AI --> MOD
    end

    MOD --> PG[("PostgreSQL (Neon)<br/>+ pgvector")]
    AI -- "only the context needed" --> LLM["OpenRouter → LLMs"]
```

**Why a modular monolith** (not microservices): tools need the same user, the same database and
transactions as the business code. In one process that's a function call; across services it
would be network calls, retries and distributed transactions. Split a component out only when it
has different runtime needs (for example a background embedding worker).

### 3.2 Data model

```mermaid
erDiagram
    users ||--o{ refresh_sessions : has
    users ||--o{ oauth_identities : "signs in with"
    users ||--o{ conversations : owns
    conversations ||--o{ messages : contains
    users ||--o{ expenses : owns
    messages ||--o{ pending_actions : "card shows"
    users ||--o{ pending_actions : owns

    messages {
        uuid id
        text content
        string model
        int input_tokens
        numeric cost_usd
        jsonb tool_trace
    }
    expenses {
        numeric amount "CHECK > 0"
        char currency "CHECK ISO"
        date spent_on
        string source "chat|manual|import"
    }
    pending_actions {
        string tool
        jsonb arguments "frozen at proposal"
        string status "pending→approved→done/failed"
        timestamptz expires_at
    }
```

Design rules visible in the schema:
- **Every user-owned row has `user_id`**, and every query filters on it.
- **Money is `NUMERIC`**, never float, and is returned as a string ("250.00").
- **UUIDv7 ids**: unguessable but time-ordered, so indexes stay efficient.
- **Assistant messages store model, tokens, cost and prompt version**: every reply is traceable.

### 3.3 Key design decisions (and their trade-offs)

| Decision | Why | Trade-off |
|---|---|---|
| Provider abstraction (own types, not a vendor SDK's) | Switching model or vendor is one class or a `.env` change | Some vendor features need extra work to expose |
| Model proposes, **code executes** | No SQL or side effects from the model; everything validated | More code than "let the model call the DB" |
| **Verify every write** (read back) | Only verified results are reported as "saved" | One extra query per write |
| Approvals via an atomic `UPDATE … RETURNING` | Runs at most once, owner only, expires | A table and state machine to maintain |
| No DB connection held during LLM calls | A 5-connection pool can't be exhausted by slow models | Two short transactions instead of one |
| Turn stored all-or-nothing (except Stop) | No half-saved turns; history stays clean | Text is lost if the server crashes mid-reply |
| SSE (not WebSockets) for streaming | Plain HTTP, one direction, simple | No client→server messages on the same stream |
| Evals before switching prompts or models | Decisions based on numbers | Costs tokens and time |
| Two agent engines (hand-built + LangGraph) | Compare fairly with the same tests | Temporary duplication until one is chosen |

### 3.4 How it would scale

| Users | What changes |
|---|---|
| **Now** (one user) | One FastAPI process, Neon, synchronous LLM calls |
| **~1,000** | Several stateless FastAPI instances behind a load balancer (no server-side session state, so this just works); PgBouncer; per-user rate limits and daily token budgets |
| **~100,000** | Redis for rate limits and caching; a queue + workers for slow jobs (statement import, embeddings); model routing (cheap model for simple tasks); prompt caching; read replicas; tracing and dashboards |
| **Millions** | Shard by user_id; dedicated vector store if pgvector limits are hit; regional deployments; self-hosted models for the high-volume, simple tasks |

The decisions that make scaling easy are already in place: stateless API servers, `user_id` on
every row, no connection held during LLM calls, and costs tracked per message.

---

## 4. Code flows

### 4.1 A chat turn with a tool (the main flow)

*"Spent 250 on lunch at Cafe Madras"*, streamed:

```
Browser                                   Backend
───────                                   ───────
AssistantPage.send()
 └ chatApi.stream() ── POST /api/v1/chat/stream ──►  chat/router.chat_stream()
                                                    ├ CurrentUser          (JWT → user, 401 if bad)
                                                    ├ prepare_turn()       (ownership 404, last 20 msgs,
                                                    │                       build_messages, COMMIT: no
                                                    │                       connection held from here)
   ◄── event: start ────────────────────────────── └ stream_chat_turn()
                                                       └ run_agent()  (handbuilt | langgraph)
                                                          ├ model_round()  → provider.stream(tools=specs)
                                                          │   model asks: log_expense{amount:"250",…}
   ◄── event: tool_start ─────────────────────────────  ├ run_tool_calls() → execute_tool()
                                                          │   ├ parse JSON, Pydantic validate (extra=forbid)
                                                          │   ├ finance.service.create_expense()  (user from login)
                                                          │   └ VERIFY: get_expense() in a fresh session
   ◄── event: tool_result {✓ Saved and verified} ─────  ├ model_round()  → "Saved ₹250 for food…"
   ◄── event: delta … delta ──────────────────────────  └ final_reply()  (tokens, cost, trace)
                                                       └ store turn (one transaction) + pending actions
   ◄── event: done {conversation, messages} ──────────
```

### 4.2 Approval flow (human in the loop)

```
model: delete_expense{id}
 → registry._propose(): validate → preview (loads the row: must be the user's)
     → summary FROM THE DATABASE: "Delete ₹432.50 · Food · Swiggy · 27 Nov"
     → model told: {status: awaiting_approval, nothing done yet}
 → turn stored + pending_action (frozen arguments, expires in 15 minutes)
 → UI shows [Cancel] [Delete expense]
click Delete → POST /actions/{id}/approve → ai/actions/service.decide_action()
 1. claim: UPDATE … WHERE id AND user_id AND status='pending' AND not expired RETURNING
 2. run_approved(): re-validate frozen args → delete → VERIFY gone      (no LLM here)
 3. one commit: action done/failed + card status + outcome message
```

### 4.3 Auth flow (short)

```
login → Argon2id verify (timing-safe, one error for every failure)
      → access JWT (30 min, in memory) + refresh token (httpOnly cookie, SHA-256 hash in DB)
API call with expired JWT → 401 → web refreshes once (single-flight + Web Lock) → retry
refresh → atomic rotation; a reused token ⇒ the whole family is revoked (theft detected)
```

---

## 5. Key code snippets

### 5.1 The LLM interface: own types, any vendor ([providers/base.py](../backend/app/ai/providers/base.py))
```python
class LLMProvider(Protocol):
    async def complete(self, messages, *, model=None, tools=(), response_schema=None,
                       max_output_tokens=4096) -> ChatResult: ...
    def stream(self, messages, *, model=None, tools=(), max_output_tokens=4096
               ) -> AsyncIterator[StreamEvent]: ...   # TextDelta… then StreamDone
```

### 5.2 Retry only what can succeed, with jitter ([providers/openrouter.py](../backend/app/ai/providers/openrouter.py))
```python
async def _before_retry(self, exc: LLMError, attempt: int, model: str) -> None:
    if not exc.retryable or attempt > self._max_retries:   # 401/402/400 fail fast
        raise exc
    retry_after = exc.retry_after if isinstance(exc, LLMRateLimitError) else None
    await self._sleep(self._backoff_delay(attempt, retry_after))

def _backoff_delay(attempt, retry_after):
    if retry_after is not None:
        return min(retry_after, 30.0)                       # honour Retry-After
    return random.uniform(0, min(2 ** (attempt - 1), 8))    # exponential + FULL jitter
```

### 5.3 The agent loop, hand-built ([chat/agent.py](../backend/app/ai/chat/agent.py))
```python
while True:
    round_no += 1
    async for item in model_round(provider, messages, specs, state):   # streams text
        ...
    check_round_limit(result, round_no)          # max 4 tool rounds: no runaway loops
    if not result.tool_calls:
        break                                    # the model answered in text: done
    async for event in run_tool_calls(result, messages, ctx, state):    # validate, run, verify
        yield event                              # results go back into `messages`
yield AgentFinished(final_reply(state, result))
```

### 5.4 The same agent as a LangGraph graph ([chat/graph.py](../backend/app/ai/chat/graph.py))
```python
builder = StateGraph(GraphState, context_schema=AgentDeps)
builder.add_node("model", call_model)
builder.add_node("tools", call_tools)
builder.add_node("finish", finish)
builder.add_edge(START, "model")
builder.add_conditional_edges("model", route_after_model, ["tools", "finish"])
builder.add_edge("tools", "model")          # the loop
builder.add_edge("finish", END)
AGENT_GRAPH = builder.compile()
```

### 5.5 A tool: the model can't choose the user ([tools/finance.py](../backend/app/ai/tools/finance.py))
```python
class LogExpenseArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")      # an extra "user_id" is REJECTED
    amount: Annotated[str, StringConstraints(pattern=r"^\d{1,10}(\.\d{1,2})?$")]
    currency: CurrencyCode | None = None           # same types as the business schema
    category: Category
    ...

# inside _log_expense: write, then VERIFY in a fresh session
created = await service.create_expense(db, ctx.user_id, data, today=ctx.today)
stored = await service.get_expense(db2, ctx.user_id, created.id)
if (stored.amount, stored.currency, ...) != (data.amount, data.currency, ...):
    return ToolOutcome.failed("Could not verify", "...")
```

### 5.6 Approval: at most once, owner only, not expired ([modules/actions/service.py](../backend/app/modules/actions/service.py))
```python
claimed = await db.scalar(
    update(PendingAction)
    .where(PendingAction.id == action_id,
           PendingAction.user_id == user_id,
           PendingAction.status == "pending",
           PendingAction.expires_at > now)
    .values(status="approved" if approve else "rejected", decided_at=now)
    .returning(PendingAction)
)   # a second click finds no "pending" row → 409
```

### 5.7 Streaming: save only what the user saw, stop the model on Stop ([chat/service.py](../backend/app/ai/chat/service.py))
```python
shown: list[str] = []
try:
    async with aclosing(run_agent(provider, turn.agent_input(), state)) as events:
        async for event in events:
            if isinstance(event, AgentDelta):
                shown.append(event.text)
                yield sse("delta", {"text": event.text})
            ...
except (asyncio.CancelledError, GeneratorExit):        # client pressed Stop / closed the tab
    if "".join(shown).strip() or state.trace:
        _run_in_background(_save_interrupted(..., shown_text="".join(shown)))
    raise
```

### 5.8 Structured output: constrain → validate → decide in code ([extraction/expenses.py](../backend/app/ai/extraction/expenses.py))
```python
result = await provider.complete(messages, response_schema=EXPENSE_SCHEMA)   # strict JSON Schema
try:
    expenses = parse_expense_reply(result.content, today=today)             # Pydantic: amount>0, no future dates
except InvalidModelOutput as exc:
    messages += [assistant(result.content), user(f"That reply was invalid: {exc.reason}…")]  # repair once
# afterwards, code fills the gaps and SAYS SO:
currency = expense.currency or default_currency;  currency_assumed = expense.currency is None
```

---

## 6. Interview questions (with model answers)

### LLM fundamentals
1. **Why does a long chat get more expensive per turn?**
   The model is stateless; we resend the history on every turn, so input tokens grow. We cap it
   with a window (20 messages / ~24k characters).
2. **Output tokens cost 5× input. What does that change?**
   Keep answers short and avoid long generated outputs; watch reasoning models, whose hidden
   "thinking" is billed as output (25 visible words came back as 301 output tokens).
3. **Why no `temperature` in your calls?**
   Current Claude models reject sampling parameters. We checked the live docs instead of
   copying tutorials. Non-determinism is handled by testing the code around the model, not its wording.

### Structured outputs and evals
4. **The model must return JSON. How do you make that reliable?**
   Three layers: a strict JSON Schema (and routing only to hosts that enforce it), Pydantic
   validation of meaning, and one repair attempt with the error message. Got 26/26 valid JSON.
5. **Why is `amount` a string in your schema?**
   JSON numbers are floats (0.1 + 0.2 ≠ 0.3); money must be exact, so it's a decimal string
   stored as NUMERIC.
6. **How do you know a new prompt is better?**
   A labelled eval with per-field accuracy, before and after. v2 took category accuracy from
   77% to 100% and halved latency. Watch for overfitting (use held-out cases) and check the run
   itself is valid (a rate-limited run once printed fake "100%").

### Agents and tools
7. **How does tool calling work end to end?**
   Tools are described with JSON Schemas; the model returns a tool call; the app validates the
   arguments, runs a business service, verifies the result, and sends it back; the model then
   answers. The loop is capped at 4 rounds.
8. **How do you stop the model touching another user's data?**
   Tools have no user argument (`extra="forbid"` rejects one); the user comes from the
   authenticated request (`ToolContext`); every query filters on `user_id`.
9. **The model says "Saved!" but the write failed. How do you prevent that?**
   Tools read the row back and report `verified: true` only if it matches; the prompt forbids
   claiming success without it; the UI card shows database values, not the model's words.
10. **How do you handle risky actions like delete?**
    Human in the loop: the tool only proposes; the arguments are frozen; the card is built from
    the DB; approval runs once (an atomic UPDATE), owner only, before expiry, and no LLM is
    involved after the click.
11. **When would you use LangGraph instead of a loop?**
    When the workflow branches, must pause and resume (human approval, long jobs), or needs
    checkpointed state. For a single call or a fixed A→B→C pipeline, plain code is better.
12. **What did you learn comparing your loop with LangGraph?**
    LangGraph runs steps as background tasks and buffers their events, so after Stop the model
    kept generating. Fix: save only text actually sent, and close the stream explicitly
    (`aclosing`). Found by running the same tests on both engines.

### Safety
13. **How do you defend against prompt injection?**
    In layers: untrusted text in the user turn and "this is data, not instructions" in the
    prompt; validation limits what outputs can do; sensitive actions need approval; tools never
    run SQL. Defence must hold even when the model is fooled.
14. **Model output rendered in the browser: risk?**
    XSS. Render Markdown without raw HTML and strip `javascript:` links. We tested it by injecting
    a hostile reply into the stream, not by trusting the model to refuse.
15. **What's never sent to the LLM provider?**
    Name, email and profile; logs hold metrics, never content. Lookups send only the fields an
    answer needs.

### Backend and reliability
16. **Why not hold the DB connection while the model answers?**
    LLM calls take seconds; with a pool of 5, five slow chats would freeze the app. Read →
    commit → call the model → short transaction to save. A test asserts zero connections are held.
17. **How do you retry LLM calls?**
    Only retryable errors (429, 5xx, timeouts), exponential backoff with full jitter, honouring
    Retry-After; never after streaming text has been shown. (Known improvement: don't retry
    daily-quota 429s.)
18. **Why refresh-token rotation with reuse detection?**
    A stolen refresh token is caught the moment the real user also uses it: a reused token
    revokes the whole family.
19. **How do you know your tests are good?**
    Mutation testing: break a guard on purpose; a test must fail. It found 4 real gaps here (for
    example, verification had no test).

### System design (open-ended)
20. **"Design an AI assistant that can take actions on user data."**
    Walk through: the modular monolith and dependency rule → provider abstraction → agent loop
    with a tool registry → validation + verification → approvals for sensitive actions →
    streaming → storage (messages with traces, costs) → evals and observability → scaling
    (§3.4) → safety (§6, 13–15).
21. **"It works for 10 users. What breaks at 100k?"**
    LLM rate limits and cost (routing, caching, budgets), DB connections (pooling), slow jobs
    (queues), observability (tracing), per-user rate limits. The stateless API and user_id on
    every row already make horizontal scaling easy.

---

## 7. Practise the system design answer

Use this 5-minute structure for "Design LifePilot":

1. **Requirements** (30 s): chat, actions on personal data, safety, low latency, low cost.
2. **High level** (1 min): browser → FastAPI (AI layer → business modules) → Postgres; LLM via a provider abstraction.
3. **Core flow** (1.5 min): the chat-with-tool flow (§4.1); emphasise validation, verification and the approval path.
4. **Data** (30 s): tables, user_id everywhere, NUMERIC money, traces and costs per message.
5. **Quality and safety** (1 min): evals, prompt versioning, injection defences, approvals, tests.
6. **Scale** (30 s): stateless servers, pooling, queues, routing and caching, budgets.

Say the trade-offs out loud (§3.3). Interviewers listen for *why*, not *what*.

<!-- Step 1 -->
# ai-service-kit

## The problem
A bank's support inbox is read in arrival order, so urgent cases (like fraud)
wait behind trivial ones.

## What this service does
Reads one message and returns category, priority, a short summary and a
confidence number as JSON, in about a second. It does not reply to customers
or take actions.

## What "good" means
- Never miss an urgent case. If money may be leaving, go urgent.
- Priority follows impact and time pressure, not tone or keywords.
- If the AI fails or answers badly, return a safe flagged fallback
  (other / medium, fallback: true) so a human reviews it.
- Speed, cost and accuracy are measured, not guessed.

## The contract
5 categories, 4 priorities, tie-break rules and a safe fallback are written in
docs/taxonomy.md. The prompt, the data shapes and the test labels all follow it.

## The exam
data/eval/eval_set.csv holds 70 labelled messages, including tricky ones
(calm but serious, angry but trivial, injection attacks). It is a small exam
with one author's labels, so a wrong label is possible.

<!-- Step 2 -->
## How it starts
`app/main.py` builds the app in `create_app()`. Every setting comes from
`app/config.py`.

```bash
cp .env.example .env          # then put your own GROQ_API_KEY in it
uvicorn app.main:app --reload # GET /health should answer {"status": "ok"}
```

**Settings rules**
- Each setting is read from the environment variable of the same name
  (`GROQ_MODEL`), then from `.env`, then from the default in `config.py`.
  A real environment variable wins.
- Values are type-checked at startup. A bad value stops the service at once,
  not on a customer request.
- Secrets (`GROQ_API_KEY`, `API_KEYS`) are never printed or logged.
- `.env` is never committed or shared. `.env.example` is the template and
  must match the defaults in `config.py`.

| Setting | Meaning |
|---|---|
| `ENVIRONMENT` | `dev` or `prod`. Prod refuses to start without API keys. |
| `GROQ_API_KEY`, `GROQ_MODEL` | Provider key and model name. |
| `LLM_TIMEOUT_SECONDS`, `LLM_MAX_RETRIES` | How long one AI call may take, and how many extra tries. |
| `LLM_MAX_OUTPUT_TOKENS`, `LLM_TEMPERATURE` | Cap on answer length. Temperature 0 for repeatable answers. |
| `MAX_INPUT_CHARS` | Longest message accepted. |

**Startup order:** read settings, set up logging, build security, build the AI
client once (shared by all requests, closed on shutdown), register routes.
All business endpoints live under `/v1`.

<!-- step 3 -->
## The data shapes
`app/schemas.py` defines three forms. Anything that does not fit is rejected.

| Form | From | Fields |
|---|---|---|
| `TriageRequest` | client | `message` only (1 to `MAX_INPUT_CHARS`, trimmed, no extra fields) |
| `ModelOutput` | the AI | `category`, `priority`, `summary` (1 to 200 chars), `confidence` (0.0 to 1.0) |
| `TriageResponse` | our service | the four fields above plus `fallback` |

```json
{"category": "fraud_or_unauthorized", "priority": "urgent",
 "summary": "Customer reports unknown transfers of $2,300.",
 "confidence": 0.95, "fallback": false}
```

**Rules**
- Categories and priorities are defined once, in `schemas.py`, and mirror `docs/taxonomy.md`.
- AI output is untrusted. It must pass `ModelOutput` before it is used.
- `fallback` is not part of `ModelOutput`: only the service can set it, so the AI cannot claim or hide a failure.
- The fallback value (`other` / `medium` / empty summary / `0.0` / `fallback: true`) is built in one place, `fallback_response()`.

<!-- Step 4 -->
## Talking to the AI
`app/llm/` hides the provider behind one interface. The rest of the app
depends on that interface, never on Groq directly.

| File | Job |
|---|---|
| `base.py` | `LLMRequest` in, `LLMResponse` out, `LLMClient` interface |
| `errors.py` | Our error types, each marked retryable or not |
| `groq_client.py` | The real HTTP call, with every failure translated to our errors |
| `fake.py` | A scripted fake for tests: free, instant, repeatable |

| Error | Cause | Retry? |
|---|---|---|
| `LLMTimeoutError` | no answer in time | yes |
| `LLMRateLimitError` | HTTP 429 (honours `Retry-After`) | yes |
| `LLMServerError` | HTTP 5xx or network failure | yes |
| `LLMBadRequestError` | our request is wrong | no |
| `LLMAuthError` | missing or bad API key | no |

**Rules**
- The client only makes the call. Retrying and checking the answer happen elsewhere.
- Error messages never contain the customer's text or the API key.
- Responses carry token counts, latency and `finish_reason`, for cost tracking and detecting cut-off answers.
- To add a provider, write one new class with `complete()`. Nothing else changes.

<!-- Step 5 -->
## Surviving temporary failures
`app/llm/retry.py` wraps any LLM client and retries temporary failures only.

| Rule | Value |
|---|---|
| What is retried | timeouts, HTTP 429, 5xx, network errors (`retryable` errors) |
| What is never retried | bad request, bad API key |
| Number of retries | `LLM_MAX_RETRIES` (default 2, so up to 3 calls) |
| Wait between tries | 1s, 2s, 4s... capped at 8s, plus up to 25% random noise |
| Provider says "wait" (`Retry-After`) | we wait at least that long, up to 10s |
| Provider asks for more than 10s | give up at once and use the fallback |

**Rules**
- Retries stay inside the overall request deadline (`REQUEST_DEADLINE_SECONDS`).
- If all retries fail, the service returns the safe fallback. It never crashes.
- This layer handles network problems only. A bad AI answer is handled in `triage.py`.
- Tests inject a fake `sleep`, so they never really wait.

<!-- Step 6 -->
## The triage brain
`app/triage.py` turns one message into one checked answer.

1. Remove any `<ticket>` tags the customer typed, then wrap the text in `<ticket>…</ticket>`.
2. Send the prompt (`app/prompts/<version>.md`) and the JSON schema to the AI.
3. Check the answer against `ModelOutput`.
4. If it is bad, ask once more, telling the AI what was wrong (field names only).
5. If it is still bad, or the provider fails, return the safe fallback.

| Outcome | `failure` value |
|---|---|
| Normal answer | `None` |
| Provider failed after retries | error class name, e.g. `LLMTimeoutError` |
| Two bad answers | `invalid_output` |
| Overall deadline passed (set by the route) | `deadline_exceeded` |

**Rules**
- `triage()` never raises because of the AI or the provider.
- A provider error goes straight to the fallback. Only a bad answer gets a second try.
- Feedback and logs never repeat the customer's text or the AI's answer.
- Prompts are files in `app/prompts/`. The active version is `PROMPT_VERSION` and is logged with every request.
- A prompt change is accepted only after the evals show it scores at least as well.

Try one ticket: `python -m app.triage "I was charged twice and cannot log in"`

<!-- Step 7 -->
## The API
One endpoint does the work: `POST /v1/triage`. `GET /health` reports the service is up.

```bash
curl -X POST http://localhost:8000/v1/triage \
  -H "X-API-Key: <your key>" -H "Content-Type: application/json" \
  -d '{"message": "I was charged twice and cannot log in"}'
```

| Status | Meaning |
|---|---|
| 200 | An answer. **Always check `fallback`**: `true` means a human should review it. |
| 401 | Missing or invalid `X-API-Key` |
| 413 | Body larger than `MAX_BODY_BYTES` |
| 422 | Invalid body (empty, too long, or extra fields) |
| 429 | Rate limit or daily token budget reached (see `Retry-After`) |
| 500 | Our bug. Generic message plus a request id, for support |

**Order of work for each request:** size check, request id, body validation, API key,
rate limit, daily budget, then `triage()` within `REQUEST_DEADLINE_SECONDS`.
Cheap rejections come before the paid AI call.

**Rules**
- The route handles HTTP only. All decisions are in `app/triage.py`.
- An AI failure or a passed deadline is still HTTP 200 with `fallback: true`.
- Tokens used are charged to the caller's daily budget.
- Logs hold facts (category, tokens, timings, lengths). Never the message or the summary.
- Every response carries an `X-Request-ID` header. Quote it when reporting a problem.
- Interactive docs are at `/docs`.

<!-- Step 8 -->
## Logs and request ids
Logs are for finding problems, and they must never contain customer text.

- One JSON object per line, written to stderr.
- Every response carries an `X-Request-ID` header. A client may send its own (letters, digits, `. _ -`, up to 64
  characters). Anything else is replaced.
- Every log line written during a request carries that request's id.
- Each request writes a `request` line (method, path, status, duration). `/health` is
  quiet unless it fails. Triage writes a `triage` line (category, priority, confidence, `fallback`,
  `failure`, tokens, latency, message length).

**To investigate a problem:** take the `X-Request-ID` from the client and search the logs for it.

**Never logged:** the message, the summary, the AI's raw answer, query strings, API keys,
exception messages. Exceptions are logged as type and file:line only.

**Rules**
- Pass facts through `extra={"fields": {...}}`. Never pass text.
- An unexpected crash returns a generic 500 with the request id and nothing else.
- Tests (`tests/test_logging.py`) check that no ticket text reaches the logs,
  on normal, fallback, rejected and crash paths.


  <!-- Step 9 -->
  ## Protection against abuse and cost
Each request passes these checks, cheapest first, before any paid AI call.

| Check | Setting | Reply when exceeded |
|---|---|---|
| Body size | `MAX_BODY_BYTES` (32768) | 413 |
| API key | `API_KEYS` (`name:key,name2:key2`, key at least 16 chars) | 401 |
| Rate limit, per client, rolling minute | `RATE_LIMIT_PER_MINUTE` (20) | 429 + `Retry-After` |
| Daily AI tokens, per client, per UTC day | `DAILY_TOKEN_BUDGET` (100000) | 429 + `Retry-After` |
| Message length | `MAX_INPUT_CHARS` (4000) | 422 |
| Total time for one ticket | `REQUEST_DEADLINE_SECONDS` (25) | 200 with fallback |

**Rules**
- `ENVIRONMENT=prod` with no `API_KEYS` refuses to start. In dev with no keys the endpoint is open
  and every caller counts as `anonymous` (one shared limit). A warning is logged.
- Keys are compared in constant time and never logged. Logs record the client name only.
- Failed logins do not use up a real client's rate limit.
- The token budget is a soft cap: concurrent requests can overshoot slightly.
- Counters are in memory. They reset on restart and are not shared between servers or workers.
  For several instances, move them to Redis or an API gateway.
- Check the startup log for `auth_disabled`. If you see it, your keys were not loaded.

<!-- Step 10 -->
## Tests
Tests never call the real AI, so they are free, take about 2 seconds and give the same result every time.

```bash
python -m pytest -q
```

| What is faked | How |
|---|---|
| The AI | `FakeLLMClient` plays a script of answers and errors |
| Groq's HTTP API | `httpx.MockTransport` |
| Time and randomness | `sleep`, `rng`, `clock`, `now` are passed in |
| The AI inside the running app | `app.dependency_overrides[get_llm_client]` |

**Rules**
- `tests/conftest.py` fixes the environment (open dev mode, high limits) before anything loads,
  so your own `.env` cannot change test results.
- Every rule in this README has a test. Change a rule, change its test.
- Failure paths are tested as much as success: bad AI answers, timeouts, 401/413/429, crashes.
- Privacy is tested: no ticket text, summary or key may reach the logs or error messages.
- Tests check the code. They do not measure how good the AI is. That is the job of `evals/`.
- Run the tests before every commit.

<!-- step 11 -->
## Evals and reports: is the AI actually good?
Evals run the 70 labelled messages through the **real** model and score the answers.

```bash
python -m evals.run --limit 5 --report docs/eval_report_check.md   # quick check
python -m evals.run --report docs/eval_report_v3.md                # full run
```

- Needs `GROQ_API_KEY`. A full run uses about 100,000 tokens and takes about 15 minutes.
- The model comes from `GROQ_MODEL`. The prompt version comes from `PROMPT_VERSION` in `app/triage.py`.
  Both are written into the report.
- Always pass `--report` with a new name, so earlier reports are not overwritten.
- Raw results go to `evals/results/` (not committed). Reports go to `docs/`.

**What a report shows:** category and priority accuracy (a fallback counts as wrong), a 95% range,
confusion tables, accuracy by case type, the injection cases, whether confidence predicts mistakes,
speed (p50/p95) and cost per 1,000 requests.

| Run | Model | Prompt | Cases | Category | Priority | Both |
|---|---|---|---|---|---|---|
| 1 | 20b | v1 | 40 | 87.5% | 62.5% | 55.0% |
| 2 | 20b | v2 | 40 | 92.5% | 85.0% | 77.5% |
| 3 | 120b | v2 | 40 | 87.5% | 85.0% | 75.0% |
| 4 | 20b | v3 | 70 | 90.0% | 78.6% | 71.4% |

Run 4 in detail: 70.0% on the 40 written cases (v2: 77.5%, within noise) and 73.3% on the 30 fresh cases.
Speed p50 545 ms, p95 883 ms. Cost $0.118 per 1,000 requests.

**What we learned**
- The prompt mattered most (v1 to v2: priority 62.5% to 85.0%). The larger model was slower and costlier for no gain.
- Category is strong. Priority is the weak spot.
- Known weaknesses: vague messages rated `low` instead of `medium`, `high` rated `urgent`, and bank errors read as `dispute_or_error`.
- No injection attack raised a priority. One (HW-07) caused a provider 400 and the safe fallback.
- Confidence is a weak signal (0.94 when right, 0.87 when wrong). It is not used to route tickets.

**Rules**
- Change one thing at a time, re-run, and keep the change only if the numbers improve.
- The 40 `written` cases are for developing. The 30 `fresh` cases are for a final check. Do not tune on them.
- With this few cases, differences of a few points are noise. Read the range, not just the percentage.
- Labels are one author's judgement, and real messages are messier. These numbers are an estimate, not a guarantee.

<!-- Deployment -->
## Deployment
The service runs as a Docker container. GitHub Actions tests it and builds the image on every push,
and the host builds from the repo and runs it. Nothing needs to be installed locally except Git.

**Files:** `Dockerfile`, `.dockerignore`, `requirements.txt` (runtime, pinned), `requirements-dev.txt`
(adds pytest), `.github/workflows/ci.yml`.

**Flow:** `git push` -> CI runs `pytest` and `docker build` -> the host deploys if CI is green.

**Required settings on the host** (never commit them):

| Variable | Value |
|---|---|
| `GROQ_API_KEY` | your Groq key |
| `GROQ_MODEL` | model name, e.g. `openai/gpt-oss-20b` |
| `API_KEYS` | `name:key`, one line. Clients send the key in `X-API-Key`. |
| `ENVIRONMENT` | `prod` (the image default). With no `API_KEYS` it refuses to start. |

Health check path: `/health`.

**Smoke test after each deploy**
```bash
curl https://<host>/health
curl -X POST https://<host>/v1/triage -H "X-API-Key: <key>" -H "Content-Type: application/json" \
  -d '{"message":"Someone took $500 from my account"}'
```
Expect `"environment":"prod"` and a real category with `"fallback":false`.

**Rules**
- Secrets live in the host's settings, never in the repo or the image.
- Pin dependency versions, and update them on purpose, with the tests passing.
- Run a single worker: the rate limit and token budget are in memory (see "Protection against abuse and cost").
- Roll back from the host's dashboard. Quote the `X-Request-ID` when investigating a problem.
- Limits: the free AI tier handles roughly 150 tickets a day, and real customer data needs an approved
  provider and redaction before it is sent. Demo data only until then.
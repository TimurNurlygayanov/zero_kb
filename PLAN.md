# ZeroKB — Knowledge Base Generation Framework

A generic, local-first framework that turns an undocumented microservice codebase into a
verified knowledge base: per-service descriptions, user stories, test cases, a coverage
matrix, and a list of suspected bugs/conflicts — produced by many small iterations of a
local LLM (Ollama) over days, with aggressive anti-hallucination controls.

Status: **implemented** (M0–M6 plus later additions: glossary, infra repos,
narrative service cards, feedback loop, conflict review, challenge pass,
state-transition test cases, live dashboard, dependency graph). This file
remains the design reference; where code and plan disagreed the code has been
brought back in line — see README for the operator view.

---

## 1. Design decisions (agreed)

| Decision | Choice |
|---|---|
| Runtime target | Mac M4 Pro, 48 GB unified memory (develop on any OS — pure Python, cross-platform) |
| LLM runtime | Ollama (native MLX runner on Apple Silicon) |
| Models | Two-role setup: **fast extractor** = Qwen3-Coder 30B MoE (`qwen3-coder:30b`), **smart judge/writer** = dense Qwen 3.6 27B. Both configurable per role; embeddings via `nomic-embed-text`. |
| Verification | Static + citations only. No code execution. Every claim must cite exact `file:line` evidence with quoted snippets, validated programmatically. |
| Storage | Single SQLite file per project (claims, graph, tasks, chunks, FTS5 index, embeddings as blobs). No external DB. |
| UI | FastAPI local server (live progress + browsable KB + Q&A) **and** one-command static HTML export (`out/index.html`, openable without a server). |
| Output language | English — **plain, short, simple** (see §10 style rules; enforced programmatically, not just prompted) |
| Privacy | Ollama locked down by setup script: `OLLAMA_ANALYTICS=false`, `OLLAMA_NO_TELEMETRY=1`, `OLLAMA_HOST=127.0.0.1:11434`, `OLLAMA_ORIGINS=http://127.0.0.1:*`. After `ollama pull`, zero network traffic; inference is fully offline. |
| Write sandbox | The framework writes **only** inside `workspace/` (kb.sqlite, out/). Source repos and docs are opened read-only and guarded by a path-check layer. The LLM itself has **no** filesystem or tool access at all — it only ever returns JSON to the orchestrator. |
| Freshness | Incremental by design: `zerokb update` re-maps, invalidates only claims whose cited code changed, archives decommissioned services, queues new/changed entities (see §11). |
| Dependencies | pip-only: `fastapi, uvicorn, jinja2, pydantic, pyyaml, httpx, numpy`. Everything else stdlib (`ast`, `sqlite3`, `json`, `pathlib`). No Docker, no Neo4j, no LangChain. |

## 2. Core principles

1. **Deterministic skeleton first, LLM semantics second.** Before any LLM call, pure-Python
   parsers build the "ground truth" map: services, files, functions/classes (via `ast`),
   HTTP routes (FastAPI/Flask/aiohttp decorators), Kafka topics (producer/consumer call
   sites + string literals), DB models/tables (SQLAlchemy/raw SQL), periodic jobs
   (celery/cron/APScheduler), Dockerfiles, helm/k8s YAML (env vars, ports, dependencies).
   The LLM may only attach meaning to entities that exist in this map — a claim referencing
   a non-existent entity is auto-rejected without spending any model time.
2. **Everything is a Claim.** The atomic unit of knowledge. A claim has: text, subject
   entity(ies), type (behavior / flow / story / test-case / bug-suspicion / doc-fact),
   citations (file, line range, exact quoted snippet), provenance (which task, model,
   prompt version, round), status (`unverified → confirmed / refuted / conflicting`),
   confidence, and verification votes. **Nothing enters a rendered page unless confirmed.**
3. **Small tasks, many iterations.** No "summarize the whole service" prompts. The
   orchestrator maintains a persistent task queue (SQLite); each task fits comfortably in
   a small context (one module, one topic, one flow, one claim to verify). The pipeline is
   resumable at any point — kill it, restart it, it continues.
4. **Adversarial verification.** Verifier tasks never see the producer's reasoning — only
   the claim and freshly-retrieved code — and are prompted to *refute*. A claim needs
   K confirmations (default 2) from independent verifier runs (smart model, different
   retrieval seeds) to be confirmed; one solid refutation sends it back with the
   refuting evidence attached.
5. **Conflicts are first-class output.** When two confirmed claims contradict (or code
   contradicts docs/comments, or a Kafka producer's message shape doesn't match its
   consumer's expectations), the framework records a Conflict item — these become the
   "suspected bugs" report rather than being silently resolved.
6. **All inputs are untrusted.** Source-typed provenance: `code` > `test-code` >
   `config` > `human-doc` > `cloud-llm-summary` > `code-comment`. Docs and pre-generated
   cloud-LLM summaries seed hypotheses; they never confirm anything by themselves.
7. **Missing puzzle pieces are first-class.** Some dependencies are closed repos (top
   secret). They become `external` entities, known only by their observed interface:
   the API calls we make to them, the Kafka messages we send them, the responses and
   messages we expect back. The LLM is **forbidden** to describe or imagine their
   internals — claims about externals may only state our side of the contract ("we send
   X and expect Y"). Flows may terminate at an external boundary; pages render it as an
   explicit "external service" box with the observed contract, never invented logic.
   External response variants (200/4xx/5xx/timeout, message fields we branch on) are
   exactly the factors that feed branch coverage (§14).

## 3. Anti-hallucination mechanisms (explicit checklist)

- **Citation validator (deterministic):** the model never produces file paths or line
  numbers (local models are bad at both). Retrieval hands it chunks with stable IDs; it
  cites `chunk_id + short quote`. The framework locates the quote inside that chunk
  (fuzzy, whitespace-tolerant) and computes file:line itself. Quote not found ⇒ claim
  rejected, task re-queued with the error. This alone kills most hallucinated
  "imaginary features" — and keeps the model's citation job easy enough to succeed.
- **Structured outputs:** every LLM call uses Ollama's JSON-schema `format` parameter with
  Pydantic-validated schemas. Free-text answers are never parsed heuristically.
- **Entity grounding:** claims must reference entity IDs from the deterministic map.
- **Independent K-vote verification** (principle 4) with refutation-biased prompts.
- **Challenge rounds:** after convergence, a "red team" pass samples confirmed claims and
  tries to break them with different retrieval context.
- **Coverage accounting, not vibes:** the orchestrator tracks which entities/edges have
  zero claims — "unexplored" is visible on the dashboard, so silence is never mistaken
  for "nothing there."
- **Provenance on every rendered sentence** — the UI shows evidence links for each fact.

## 4. Architecture

```
zero_kb/
├── zerokb/                     # the Python package (generic, project-agnostic)
│   ├── cli.py                  # zerokb init | map | run | status | serve | export | ask
│   ├── config.py               # loads project.yaml (Pydantic models)
│   ├── db.py                   # SQLite schema + migrations + DAO helpers
│   ├── mapper/                 # deterministic extractors (no LLM)
│   │   ├── python_ast.py       # modules, classes, funcs, calls, imports
│   │   ├── http_routes.py      # FastAPI/Flask/aiohttp/DRF route decorators
│   │   ├── kafka_usage.py      # produce/consume call sites, topic literals
│   │   ├── datastores.py       # SQLAlchemy models, raw SQL, ClickHouse clients
│   │   ├── jobs.py             # celery beat, cron, APScheduler periodic jobs
│   │   ├── deploy.py           # Dockerfile, docker-compose, helm values/templates
│   │   ├── externals.py        # outbound HTTP calls & topics with no local counterpart
│   │   │                       #   ⇒ external-service boundary entities (closed repos)
│   │   └── tests_map.py        # discover existing tests, map to entities (imports/calls)
│   ├── index/
│   │   ├── chunker.py          # code/doc chunking with stable IDs
│   │   ├── search.py           # FTS5 keyword + embedding cosine (numpy), hybrid merge
│   │   └── embed.py            # Ollama /api/embed batching
│   ├── llm/
│   │   ├── client.py           # Ollama HTTP client: retries, JSON-schema format, model roles
│   │   └── schemas.py          # Pydantic output schemas per task type
│   ├── tasks/
│   │   ├── queue.py            # persistent priority queue, leases, budgets, rounds
│   │   ├── orchestrator.py     # main loop; spawns tasks by phase; convergence detection
│   │   └── types/              # one module per task type (see §5)
│   ├── verify/
│   │   ├── citations.py        # deterministic snippet validator
│   │   ├── verifier.py         # refutation-biased claim verification task logic
│   │   └── conflicts.py        # contradiction & contract-mismatch detection
│   └── web/
│       ├── app.py              # FastAPI: dashboard, KB pages, claims browser, /ask
│       ├── templates/          # Jinja2 (shared by live server AND static export)
│       ├── static/             # one small CSS file, vanilla JS; no CDN deps
│       └── export.py           # render all templates to out/ as static HTML
├── prompts/                    # editable Jinja2 prompt templates, versioned (v1, v2…)
├── templates/                  # OPERATOR-EDITABLE output templates (user_story.md,
│                               #   test_case.md, bug_report.md) — schemas & rendering
│                               #   are generated from these; edit freely
├── scripts/
│   ├── setup_mac.sh            # install/verify Ollama, pull models, create venv
│   └── setup.ps1               # same for Windows (dev host)
├── config.example.yaml
├── workspace/                  # gitignored default project workspace
│   ├── repos/                  # INPUT: clone all microservice repos here
│   ├── docs/                   # INPUT: wiki pages, human docs, cloud-LLM summaries
│   ├── kb.sqlite               # OUTPUT: the knowledge base
│   └── out/                    # OUTPUT: static HTML export
├── pyproject.toml
└── PLAN.md
```

**Config (`project.yaml`)** — everything an operator may want to change:
paths (repos/docs/workspace), Ollama URL, model per role
(`extractor`, `judge`, `writer`, `embedder`), context/num_ctx per role, K votes required,
max rounds, per-phase task budgets, language, service auto-discovery rules
(one repo = one service by default, override map), include/exclude globs,
prompt template version.

## 5. Task types (the workflows)

Phase-ordered **per service, not globally**: each service advances through phases
independently as its previous phase converges (no new confirmed claims for a full round,
or budget reached), and services are processed in priority order (§12). Result: the
top-priority services have full pages, stories, and tests within the first day, while
the long tail is still being explored. All LLM tasks get retrieval-selected context,
never whole repos.

| # | Task type | Model role | Produces |
|---|---|---|---|
| 0 | `map` (deterministic) | none | entity graph, chunks, FTS+embeddings, existing-test inventory |
| 0b | `prioritize` (deterministic) | none | importance score per entity/flow — drives queue order (see §12) |
| 1 | `module_summary` | extractor | claims: what each module/class does (cited) |
| 2 | `entity_semantics` | extractor | claims: purpose of each route, topic, table, job |
| 3 | `service_card` | writer | draft 1-page service description from confirmed claims only |
| 4 | `cross_service_flow` | extractor | claims: end-to-end flows (topic produced in A → consumed in B → writes table C) seeded by graph edges |
| 5 | `contract_check` | judge | claims: producer payload shape vs consumer expectations; REST client calls vs server routes; env vars set vs read |
| 5b | `tests_as_source` | extractor | scenario hypotheses mined from existing automated tests (tests encode intended behavior — strong seed, still verified & enriched like everything else) |
| 6 | `user_story` | writer | user stories derived from confirmed flows + routes ("As X, when Y, then Z"), each linked to supporting claims and assigned to a business-flow group |
| 7 | `story_verify` | judge | confirm/refute each story against code; dedup gate (§10) |
| 7b | `branch_model` | extractor + judge | decision points per flow: branches on external responses/data (status codes, payload fields, timeouts, retries, entity status fields) ⇒ condition tables & state-transition models (§14) |
| 8 | `test_case` | writer | test cases per story **plus** branch/combination cases from the branch model, using test-design techniques (§14); priority P0–P3 |
| 9 | `test_case_verify` | judge | confirm feasibility & correctness of expected results against code; dedup gate (§10) |
| 10 | `coverage_map` | judge + heuristics | link existing automated tests ↔ test cases, split by test level ⇒ automated: no / unit / integration / e2e / partial |
| 10b | `categorize` | heuristics + judge | assign stories/tests/bugs to business-flow groups (deterministic via flow linkage where possible; judge resolves the rest) |
| 11 | `bug_hunt` | judge | **raw suspicions only** (never shown as bugs): race conditions (shared state, non-idempotent consumers, missing locks/transactions), error-handling gaps, conflicting logic |
| 12 | `bug_confirm` (funnel) | judge | suspicions pass a strict funnel before becoming bug reports — see below |
| 12b | `conflict_review` | judge | contradiction pairs & contract mismatches enter the same funnel |
| 13 | `challenge` (red team) | judge | sample confirmed claims, attempt refutation with alternate context |
| 14 | `render` (deterministic) | none | final pages + static export |

Verification tasks (`verify_claim`) are interleaved continuously: any `unverified` claim
schedules K verification tasks automatically.

**The bug funnel (note 7 — few real bugs, not millions of "LLM got confused" reports):**

```
raw suspicion (task 11/12b, cheap, high recall)
  → dedup/cluster similar suspicions (deterministic: same entities + same category)
  → adversarial verify: 2 independent judge passes try to PROVE IT'S FINE
      (find the lock, the idempotency key, the transaction, the schema-version check…)
  → reproducibility gate: judge must state a concrete, plain trigger scenario
      ("consumer B crashes between DB write and offset commit ⇒ duplicate row") —
      no concrete trigger ⇒ stays a suspicion, never a bug
  → severity + confidence scoring; final report caps at the top N (config, default 30)
      per project, sorted by severity — everything else lives in a hidden
      "raw suspicions" page for the curious
```

A bug report is rendered only from the survivors, using `templates/bug_report.md`.

## 6. Web UI pages

- **Dashboard:** phase progress, queue depth, claims by status, unexplored-entity count,
  tasks/hour, per-model throughput, recent refutations.
- **Services index → service page:** 1-page description, its routes/topics/tables/jobs,
  dependencies in/out (graph rendered as inline SVG), stories, tests, bugs — every fact
  with an evidence popover linking to cited code lines.
- **User stories / Test cases / Bugs pages are grouped by business flow:** groups
  ordered by flow priority, items ordered by priority within each group. Filters by
  service/status stay available. **Coverage matrix** (stories × test cases,
  green/yellow/red, with separate unit and integration/e2e columns), **Claims browser**
  (search, status filters, provenance).
- **UI style: deliberately basic.** Plain HTML, one small CSS file, readable typography
  (comfortable line length, clear headings), left sidebar navigation + breadcrumbs,
  no JS frameworks, no animations. Every page reachable in ≤ 2 clicks from the index.
- **/ask:** question box → hybrid retrieval over confirmed claims + chunks → judge model
  answers with citations (clearly marked "generated answer").
- Static export renders all of the above except the live dashboard and /ask.

## 7. Milestones (execution order)

- **M0 — Scaffolding (½ day):** pyproject, package layout, `config.py`, `db.py` schema
  (entities, edges, chunks, claims, citations, tasks, votes, conflicts), CLI skeleton,
  Ollama client with JSON-schema outputs + retry, citation validator, **path-guard write
  sandbox**, `templates/` with the three output templates, unit tests for the above.
  `scripts/setup_mac.sh` (install/verify Ollama, write telemetry-off + localhost-only env
  config, `ollama pull` the three models, venv, `pip install -e .`, smoke-test one
  structured call, verify no listener on non-loopback interfaces).
- **M1 — Deterministic mapper + index (1 day):** all `mapper/*` extractors, chunker,
  FTS5 + embedding index, `zerokb map` command, mapper unit tests against a bundled tiny
  fake-microservices fixture project (2 toy services with Kafka+REST+SQL — also our demo).
- **M2 — Orchestrator + first workflows (1–2 days):** task queue with leases/budgets/rounds,
  convergence detection, tasks 1–3 + `verify_claim`, prompt templates v1,
  `zerokb run` (resumable) and `zerokb status`. Includes a **throughput benchmark**
  (tasks/hour per role, measured on the first hour of any run) feeding a live ETA on the
  dashboard — so the real total cost is known after ~1 hour, not on day 5.
- **M3 — Flows, stories, tests, coverage (1–2 days):** tasks 4–10, priority scoring
  (task 0b) driving queue order, style gate on all rendered text.
- **M4 — Bug hunting & conflicts (1 day):** tasks 11–13, conflict detector, the full
  bug funnel (dedup → adversarial verify → reproducibility gate → top-N cap).
- **M5 — Web UI + export + ask (1–2 days):** FastAPI app, templates, static export,
  `zerokb serve` / `zerokb export` / `zerokb ask`.
- **M6 — Hardening & docs (1 day):** end-to-end run on the fixture project, `zerokb update`
  incremental flow (change a fixture service, verify only affected claims re-verify),
  budget/ETA tuning, README with Mac quickstart, config reference, prompt-tuning guide,
  .gitignore workspace, license.

## 8. Operator quickstart (target UX)

```bash
git clone <this repo> && cd zero_kb
./scripts/setup_mac.sh                  # installs Ollama if missing, pulls models, venv
cp config.example.yaml project.yaml     # edit paths/models if needed
# put inputs in place:
#   workspace/repos/<service-*>/        # git clones of all microservices
#   workspace/docs/                     # wiki exports, cloud-LLM summaries, human notes
zerokb map                              # deterministic skeleton (minutes)
zerokb run                              # the long loop — run for hours/days, Ctrl-C safe
zerokb update                           # later: re-map after code changes, refresh stale claims
zerokb serve                            # http://localhost:8642 — watch progress live
zerokb export                           # workspace/out/index.html — shareable static KB
zerokb ask "What happens when a payment event is retried?"
```

## 9. Risks / notes

- Exact Ollama model tags for Qwen 3.6 / Qwen3-Coder may differ at install time; the setup
  script must verify tags against the local Ollama registry and the config keeps them as
  plain strings.
- 48 GB fits one big model + embedder comfortably; the orchestrator batches tasks by model
  role to minimize swaps (Ollama keeps one loaded; swap ≈ seconds).
- Multi-day runs: all state in SQLite (WAL mode); the queue uses leases so a crashed task
  is retried; nothing is held only in memory.
- Non-Python code (helm/YAML/docker) is covered by dedicated parsers; other languages can
  be added later as new `mapper/` plugins — the claim/verify pipeline is language-agnostic.

## 10. Output style & templates

**Style rules (apply to every rendered artifact — service pages, stories, tests, bugs):**

- Plain English. Short sentences (target ≤ 20 words). Common words only — no jargon
  beyond the project's own domain terms, no "utilize/leverage/facilitate" filler.
- Hard length caps, enforced by a deterministic **style gate** (not just prompts):
  service page ≤ 1 screen (~400 words), story ≤ 80 words, test case ≤ 120 words,
  bug report ≤ 150 words. Text over the cap is sent back to the writer model with a
  "shorten this" task — it never ships long.
- No hedging boilerplate ("it seems", "possibly", "it is worth noting"). If confidence
  is low, the item simply isn't confirmed and isn't rendered.
- Style gate checks: word count, sentence length, banned-phrase list (editable file
  `prompts/banned_phrases.txt`), template field completeness.

**Templates** live in `templates/` and are operator-editable (edit the markdown, the
framework derives the JSON schema and rendering from the field list):

- `templates/user_story.md` — ID, Title, Service(s), Priority, Story (As/I want/So that),
  Main steps, Evidence.
- `templates/test_case.md` — ID, Title, Priority, Story link, Preconditions, Steps,
  Expected result, Automated (yes/no/partial + link to existing test).
- `templates/bug_report.md` — ID, Title, Severity, Services, What is wrong,
  How to trigger it, Expected vs actual, Evidence.

No other fields. Adding/removing a field in the template changes what the LLM is asked
to produce and what the pages show. All three carry a **Flow** field — the business-flow
group used for page grouping (§6).

**Scenario granularity & dedup (no duplicates, no long reads):**

- One story = one feature or one piece of logic, 3–7 main steps. Long flows are split
  at feature boundaries — never into arbitrary overlapping sub-scenarios.
- Before any new story/test/bug is accepted, a deterministic dedup gate runs:
  embedding similarity + shared-entity overlap against existing items. If its steps are
  a subset of an existing item ⇒ rejected (or merged, keeping the more focused one).
  Same trigger + same outcome ⇒ duplicate ⇒ rejected.
- The flow page links all its stories, so splitting never loses the big picture.

## 11. Keeping the KB up to date (incremental updates)

The KB must track a living codebase: services get decommissioned, features change.

- Every mapped file stores a content hash + git commit; every claim's citations pin
  file + line range + snippet.
- `zerokb update`:
  1. `git pull` is the operator's job (or a wrapper flag `--pull`); then re-run the mapper.
  2. Diff old map vs new map. Unchanged files ⇒ claims untouched (cheap).
  3. Changed files ⇒ claims citing changed line ranges become `stale` ⇒ re-verification
     tasks queued (verify against new code; refuted ⇒ archived with reason "code changed").
  4. New entities ⇒ normal exploration tasks queued, prioritized by §12 scoring.
  5. Repo removed from `workspace/repos/` ⇒ service marked **decommissioned**: its pages
     move to an archive section; cross-service flows touching it get re-verified
     (a dangling producer/consumer is itself a bug-funnel candidate).
- Dashboard shows freshness: last update time per service, count of stale claims.
- Designed to run on a schedule (cron/launchd weekly) — `zerokb update --run --budget 4h`
  does map-diff + refresh + re-render in one command.

## 12. Business-flow prioritization (focus where it matters)

Rare/imaginary cases must not eat days of compute. A deterministic `prioritize` pass
scores every entity and flow **before** LLM exploration, and the task queue is
strictly priority-ordered:

- **Graph centrality:** fan-in/fan-out of topics, routes, tables. A topic consumed by
  5 services outranks a helper used once.
- **Git churn:** commit frequency + recency per file (`git log`) — actively changed
  code is what the team actually works on.
- **Entry-point weight:** public/user-facing routes and Kafka entry topics rank above
  internal utilities.
- **Domain keywords:** payment/order/user/auth-style terms (configurable list per
  project) boost score.
- **Doc mentions:** flows referenced in `workspace/docs/` get a boost — humans wrote
  about them for a reason.
- Existing-test density is used the other way: well-tested areas can wait; hot,
  untested flows go first.

Stories and test cases inherit the priority of their flow (P0–P3). Budgets are
priority-weighted: P0/P1 flows get exploration + verification first; P3 only runs if
budget remains. The writer prompts explicitly forbid inventing edge cases that have no
grounding in code paths — every story step must map to real entities.

## 13. Known pitfalls & mitigations (reviewed before implementation)

1. **Wall-clock blowup.** Naive math: ~9,000 tasks for module summaries alone across 20
   services ⇒ weeks, not days. Mitigations baked in: per-service phase progression (§5),
   priority-ordered services (§12), **adaptive K** (K=1 for low-stakes descriptive
   claims, K=2 for claims feeding stories/bugs, K=3 for bug-funnel survivors),
   deterministic skipping (exclude globs: migrations, vendored/generated code; batch
   trivial modules), and the M2 throughput benchmark + live ETA so cost is known after
   the first hour.
2. **Citation mechanics.** Never ask the model for file paths or line numbers — chunk-ID
   + quote citations with framework-side fuzzy location (§3). High validation pass-rate
   is a design goal, not luck; dashboard tracks citation rejection rate.
3. **Rubber-stamp verifier.** K votes from same-family models are not independent.
   Mitigation: **canary claims** — the orchestrator continuously injects deliberately
   false claims (real entities, wrong statements) into the verify queue. Dashboard shows
   canary catch-rate; below threshold (default 80%) verification pauses and flags the
   operator to tune the verifier prompt. Verifier confirm-rate >95% is itself a warning.
4. **Kafka topology uncertainty.** Topic names hide in env vars / helm values /
   f-strings. Mapper resolves the config chain deterministically (helm → env →
   settings); unresolved topics are marked `dynamic` and become targeted LLM resolution
   tasks. **Edges with uncertain linkage are excluded from bug reporting** — they render
   as coverage gaps ("topic linkage unresolved"), never as bugs.
5. **Contract checks need real schemas.** Producer/consumer payload checks run only
   where both shapes are explicit (Pydantic / dataclass / avro / JSON-schema). Dynamic
   dicts ⇒ reported honestly as "unknown contract" gaps, not invented mismatches.
6. **Constrained JSON hurts reasoning.** All non-trivial LLM tasks are two-step:
   free-text analysis over the code first, then a small extraction call producing ONE
   claim object (never long lists — they truncate). Slower per item, far fewer retries,
   better content.
7. **Stories will read system-flavored at first.** Code says what, not why. Stories
   anchor only at real entry points; role vocabulary comes from config + `docs/`
   (cloud-LLM business summaries are the intended seed). Quality of "business language"
   scales with the docs folder — set expectations accordingly.
8. **Multi-day run ops.** `num_ctx` set explicitly per role (Ollama default is tiny);
   tasks sized for 8–16K context (KV cache RAM is real); scheduler enforces minimum
   role-batch durations to avoid model-swap thrashing; Ollama watchdog (health ping +
   auto-restart; task leases make this safe); WAL-mode SQLite.
9. **Prompt tuning is the hidden time sink.** The fixture project ships a **golden set**
   of expected claims/stories/bugs; `zerokb eval` runs the pipeline on the fixture and
   diffs against the golden set — prompt changes are regression-tested, not
   vibes-tested.
10. **Coverage matrix is advisory.** Mapping existing tests to generated test cases is
    a judgment call; it renders with evidence links and is labeled as approximate —
    treat it as a heat map, not an audit.

## 14. Branch & combination coverage (test design techniques)

Backend logic branches on data and on responses from services we do not control.
These branches are where real bugs live, so they get systematic treatment:

- **Decision-point extraction** (`branch_model` task, deterministic seed + LLM):
  the AST already marks candidate sites — `if`/`match` on response status codes or
  payload fields, `try/except` around external calls, timeout/retry wrappers, checks
  on entity status/state fields. The LLM turns each site into a named **factor** with
  its **levels** (e.g. `billing-api response: 200 / 402 / 5xx / timeout`;
  `order.status: new / paid / cancelled`). External factors use only observed levels
  (what the code actually handles) plus one explicit "anything else" level — never
  imagined internals (§2.7).
- **Per-flow condition table:** factors × levels for every decision point in the flow.
- **State-transition models:** entities with a status field get a transition diagram
  (states, allowed transitions, and the code sites that perform them). Invalid or
  unreachable-but-unguarded transitions are bug-funnel candidates.
- **Test-design techniques applied by the `test_case` task:**
  - each-branch coverage: at least one test case per level of every factor;
  - **pairwise** combinations across factors when the full cartesian product is too
    large (small own implementation, no external dependency);
  - boundary values for numeric/size/time conditions;
  - state-transition coverage: every valid transition + representative invalid ones.
- The coverage matrix shows branch coverage per flow (levels covered / total), so
  "we tested the happy path only" is visible at a glance.

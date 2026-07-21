# ZeroKB

Turn an undocumented microservice codebase into a verified knowledge base — using a
local LLM (Ollama), running on your own machine, for free, with no data leaving it.

ZeroKB reads your source code and docs, then runs many small LLM iterations over hours
or days to produce:

- an engaging **description of every service** — what problem it solves and how,
  with a concrete worked example; the depth adapts to the service (small services
  get a short summary, complex ones a workflow-by-workflow narrative);
- a **glossary** of domain terms mined from the code — terms are linked inside
  descriptions, click one to jump to its verified definition;
- **user stories** grouped by business flow, ordered by priority;
- **test cases** with priorities, branch/combination coverage, and whether each one is
  already automated (unit / integration / e2e);
- a **coverage matrix** (which stories are covered by which tests);
- a **page per Kafka topic**: who produces and consumes it, which scenarios push
  messages there, and sample messages reconstructed from the producing code;
- **end-to-end chain flows**, including the tricky indirect ones — a row written
  to a table, picked up by a scheduled worker, published to Kafka, consumed by
  another service and stored elsewhere — with how often each hop runs (per
  request, every N minutes, continuous consumer) and an SVG diagram per flow;
- **answers to your questions**: seed the things you want to find out
  (`workspace/questions.yaml` or the web UI) and read detailed, code-cited
  answers as the pipeline works through them;
- a short list of **confirmed bugs and logic conflicts** (race conditions, contract
  mismatches, conflicting logic) — only real, reproducible concerns, not LLM noise.

Every fact is backed by code citations and verified by independent adversarial LLM
passes before it appears on a page. Unverified guesses never ship. Three extra
safety nets run continuously: planted-false **canary claims** measure whether the
verifier actually catches lies (verification pauses if it stops catching them);
a **challenge pass** re-attacks confirmed claims with fresh context after a
service is done; and claims that gather contradictory votes become **conflict
reviews** instead of silently picking a side. When a code change refutes a
previously confirmed fact, everything built on it (stories, tests, cards) is
pulled back and re-verified — refuted facts never keep rendering.

> See [PLAN.md](PLAN.md) for the full architecture, the anti-hallucination
> design (claims, citations, adversarial verification, canaries), and known
> pitfalls.

## Requirements

- macOS on Apple Silicon (built for M-series, 48 GB RAM recommended) — or any
  machine that runs Ollama; everything is pure Python.
- Python 3.11+.
- ~40 GB of free disk for models.

## Quick start

```bash
git clone <this repo> && cd zero_kb
./scripts/setup_mac.sh          # installs Ollama (telemetry off, localhost only),
                                # pulls models, creates venv, installs zerokb
cp config.example.yaml project.yaml   # edit if needed

# Put your inputs in place:
#   workspace/repos/<service>/   git clones of your microservices
#   workspace/docs/              wiki pages, notes, LLM-generated summaries (optional)
#   workspace/data_samples/      DB dumps from a test env (.sql/.csv/.json, optional) —
#                                reference for what real rows look like
#   workspace/questions.yaml     questions you want answered in detail (optional,
#                                see questions.example.yaml)

zerokb map        # build the deterministic code map (minutes, no LLM)
zerokb run        # start the long analysis loop — safe to stop/resume anytime
zerokb serve      # open http://localhost:8642 to watch progress and browse results
```

## Seeing the results

- `zerokb serve` — live dashboard (auto-refreshing: per-role throughput, stale
  claims, citation rejection rate, recent refutations), per-service pages with an
  inline dependency graph, stories, tests, a coverage matrix split by unit vs
  integration/e2e, bugs and conflicts, glossary. Every fact links to the code
  that proves it, and hovering an evidence link shows the exact quoted lines.
  Dark mode follows your system preference.
- `zerokb export` — writes a static site to `workspace/out/`; open `index.html`
  directly or share the folder. No server needed.
- `zerokb ask "how are payments retried?"` — ask questions, answered from verified
  knowledge with citations.

## Keeping it fresh

Code changes over time. Re-run:

```bash
zerokb update     # re-map, re-check only claims whose code changed,
                  # explore new code, archive removed services
```

## Boundary triggers (things your services react to but do not own)

Your services often sit downstream of systems you cannot see: you consume an
`iam-user-registered` topic without owning registration. Scenarios should still
start from the business action, not the raw message:

> A user registers a new account (assumed); a message arrives in
> `iam-user-registered`; the service sends a welcome email.

ZeroKB detects these inbound boundaries automatically and drafts a business
meaning from your docs and the payload fields the code reads — always labeled
**(assumed)** in stories, tests, and on service pages. To replace a guess with
the truth, put one line in `workspace/boundaries.yaml`
(see `boundaries.example.yaml`):

```yaml
iam-user-registered: A user registered a new account (web or mobile)
```

Operator-provided meanings are the highest-trust source and always win.
Variation dimensions the code actually branches on (like an account `domain`
field) feed the branch models, so different registration domains become test
combinations — not invented sub-scenarios.

## Reviewing descriptions (feedback loop)

Select any text anywhere in the KB and press **Shift twice** — a popup
appears with the selected text quoted. Add an optional note ("rephrase",
"wrong — we retry 5 times, not 3", "drop this") and send:

- if Ollama is reachable, the affected description is rewritten immediately;
- otherwise the feedback is queued and applied on the next `zerokb run` round.

The popup records the selected text and the page it came from, so the writer
knows exactly which sentence you meant. Feedback from non-service pages is
collected on the dashboard's "Review feedback" list.

Feedback is treated as the highest-trust input (like `boundaries.yaml`): the
writer must follow it even when it contradicts an extracted fact, and every
non-dismissed instruction is re-applied on all future regenerations — so your
corrections survive `zerokb update`. The page lists past feedback with its
status; dismiss an item to stop applying it.

## Repos that are not services

Some folders under `workspace/repos/` are not services: CI pipeline repos,
deployment/helm/terraform repos, shared config. ZeroKB detects these
automatically (infra tooling markers + almost no Python) and treats them
differently: they get a description page explaining what they manage and how,
cross-linked with the services they deploy or configure — but no user stories,
tests, or bug hunting. Force the classification with `discovery.infra_repos`
if a repo is misdetected. Separate e2e-test suites go in
`discovery.test_repos` as before.

## Customizing

- `project.yaml` — paths, models, budgets, priorities, language.
- `templates/` — the exact fields of user stories, test cases, and bug reports.
  Edit the markdown; the pipeline follows it.
- `prompts/` — all LLM instructions, plain editable text.

## Privacy

Everything runs locally. Ollama is configured with telemetry disabled and bound to
localhost. After the initial model download, no network access is needed or used.
ZeroKB only ever writes inside `workspace/` — your source repos are read-only to it.

## Development

- `scripts/setup.ps1` (Windows) or `scripts/setup_mac.sh` (macOS) sets up a venv.
- `python -m pytest` — the full suite runs in seconds. The pipeline tests use a
  fake LLM client (`tests/fakellm.py`), so no Ollama is needed for development.
- `fixtures/shopdemo/` — a tiny two-service demo project with planted bugs
  (a Kafka contract mismatch and a check-then-act race). The integration tests
  run the whole pipeline against it and assert both bugs are found.
- `zerokb eval` — runs the real pipeline (real models) on the fixture and scores
  it against `fixtures/shopdemo/golden.yaml`. Use it after editing `prompts/` to
  check you did not break extraction quality.

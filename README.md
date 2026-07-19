# ZeroKB

Turn an undocumented microservice codebase into a verified knowledge base — using a
local LLM (Ollama), running on your own machine, for free, with no data leaving it.

ZeroKB reads your source code and docs, then runs many small LLM iterations over hours
or days to produce:

- a short, clear **1-page description of every service**;
- **user stories** grouped by business flow, ordered by priority;
- **test cases** with priorities, branch/combination coverage, and whether each one is
  already automated (unit / integration / e2e);
- a **coverage matrix** (which stories are covered by which tests);
- a short list of **confirmed bugs and logic conflicts** (race conditions, contract
  mismatches, conflicting logic) — only real, reproducible concerns, not LLM noise.

Every fact is backed by code citations and verified by independent adversarial LLM
passes before it appears on a page. Unverified guesses never ship.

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

zerokb map        # build the deterministic code map (minutes, no LLM)
zerokb run        # start the long analysis loop — safe to stop/resume anytime
zerokb serve      # open http://localhost:8642 to watch progress and browse results
```

## Seeing the results

- `zerokb serve` — live dashboard: progress, per-service pages, stories, tests,
  coverage, bugs. Every fact links to the code that proves it.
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

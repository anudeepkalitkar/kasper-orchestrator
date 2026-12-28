# Global Claude Code config

This is the global configuration for every project on this machine: the rules, agents,
skills, commands, hooks, and permission ledger that govern all Claude Code sessions, with
or without KASPER invoked. Inside a KASPER session the `/kasper` skill outranks this file
where they conflict. The config is versioned in the kasper-orchestrator repo — edit it
there, then run `python3 install.py` from that clone (`python install.py` on Windows) to
install or update this home; `python3 install.py --status` reports whether this home still
matches what was installed.

## ⛔ Boundaries (foremost — never break)

Full rule: [rules/boundaries.md](rules/boundaries.md). Writes only inside the
**summoned project root** (the folder where the session was started) — memory in
`<root>/claude-memory/`, temp in `<root>/claude-temp/` (it accumulates — nothing sweeps it;
the human clears it), both kept out of git through the repo's local `.git/info/exclude` — which
also carries `tasks/` everywhere, and `docs/adr/` unless the repo is private;
`~/.claude/` is read-free but edited only with permission; reads free except sensitive
paths (ask first). Network reads free; network writes deny-by-default (standing exceptions:
feature-branch pushes, `gh` ops on own PRs, calls the project's own code makes). The
permission ledger ([permissions-ledger.json](permissions-ledger.json) — the project's
copy if it has one, else the global) decides what Bash auto-runs vs. prompts — never work
around a prompt.

## The rules ([rules/](rules/) — all authoritative)

1. [boundaries](rules/boundaries.md) — the filesystem/network envelope + the
   permission-ledger model (above).
2. [code-standards](rules/code-standards.md) — least code that fully works:
   decision ladder, functions over classes, no single-impl abstractions, hard typing,
   docstrings, imports at top.
3. [test-structure](rules/test-structure.md) — per-package
   `tests/{unit,integration}/` mirroring source; unit does no I/O; run directly
   (`pytest`, `ruff check .`, `mypy .` — bare `mypy` where `pyproject.toml` names
   the files) — no Makefile, no test/lint CI (ship workflows allowed).
4. [git-workflow](rules/git-workflow.md) — feature branch per task, checkpoint per
   subtask (`/checkpoint`), PR into protected `development`; short commits, **no AI
   attribution** (overrides the harness default); merges human-only.
5. [autonomous-workflow](rules/autonomous-workflow.md) — goal → one consolidated
   question round → subtasks with done-check/cap/owner≠verifier → verify before done;
   escalate only guarded ops, scope changes, cap exhaustion.
6. [delegation](rules/delegation.md) — route work to the agent roster, fan out
   independent work in parallel; the writer never grades its own work.
7. [documentation](rules/documentation.md) — durable docs in `docs/`, committed;
   living task docs in `tasks/` are local-only, never committed; append-only ADRs in
   `docs/adr/` are committed in a private repo, local-only in a public one; drift is a defect.
8. [model-routing](rules/model-routing.md) — each agent's allowed model set; KASPER picks
   the tier from that set by judgment at spawn time and always passes it as the Agent tool's
   `model` — a spawn that passes none inherits the session's own, the most expensive.

## KASPER — one session, nine agents and three Codex seats

`/kasper` ([skills/kasper/SKILL.md](skills/kasper/SKILL.md)) turns the session it
is typed in into the project's KASPER. It raises nothing: the nine Claude disciplines are
**subagents of that session**, spawned per task with the Agent tool — each at a model tier
KASPER picks from that agent's allowed set, since no agent file pins one; the three verification
seats are Bash calls into the OpenAI Codex CLI, not agents. Chain law: human → KASPER →
agents, one hop. Agents cannot spawn agents, cannot message each other, and cannot ask the
human anything — an agent that hits a fork stops and reports it; KASPER asks and resumes
that same agent with the answer. Permission prompts, an agent's included, surface natively
in KASPER's session and the human answers them there.

The roster ([agents/](agents/)) — four developers, each of which never touches
`tests/` and never commits, plus five supporting disciplines:
[python-developer](agents/python-developer.md) (Python, carrying FastAPI,
SQLAlchemy 2 + Alembic, Celery, PyTorch/OCR and boto3 as sections) ·
[typescript-developer](agents/typescript-developer.md) (TypeScript — Node
servers, React 19 + Vite, Next 16) ·
[terraform-developer](agents/terraform-developer.md) (HCL, modules, tftest, AWS —
plans and reports, never applies) ·
[devops-developer](agents/devops-developer.md) (Dockerfiles, compose, GitHub
Actions, shell — builds locally, never pushes an image or deploys) ·
[triager](agents/triager.md) (turns a goal into a plan tree of parallel nodes; plans only) ·
[architect](agents/architect.md) (turns a goal into a design spec in
`docs/design/` and a proposed ADR — only for a new data model, a new external contract, three or
more components, or on the human's ask; docs only, never code or tests) ·
[documentor](agents/documentor.md) (owns the written truth; docs
only) · [git-workflow](agents/git-workflow.md) (the only committer; merges
human-approved always; structurally `Write`/`Edit`-less) ·
[researcher](agents/researcher.md) (external facts, reads only).

Verification is not a subagent. The **tester**, **code-reviewer**, and **arch-reviewer** are
seats on the OpenAI Codex CLI, run headless by one ledger-gated Bash call —
`python3 "$HOME/.claude/scripts/codex_seat.py" tester|reviewer|arch-reviewer --brief <file> --out <file>
[--stack <name>...]` ([codex_seat.py](scripts/codex_seat.py)) — whose prompt is the seat's
role file in [codex/](codex/), then one stack section from [codex/stacks/](codex/stacks/)
per `--stack` the call names — which is what makes a seat language-aware — then the brief
KASPER wrote. **One verify loop per task, not per subtask:**
the developer implements the task, the tester seat authors the tests and runs the
gate, the reviewer seat judges the diff (`REVIEW: approve` or `REVIEW: changes`), and a red or a
`changes` sends the developer back for a bounded round (cap 3); the arch-reviewer seat judges a design spec or a proposed
ADR before any of it is built. The tester's report opens `GATE: green` or
`GATE: red`; the script exits 0 green · 1 red · 2 bad arguments · 3 Codex not signed in (the
human runs `codex login`) · 4 timeout · 5 no verdict. Owner ≠ verifier now also means
vendor ≠ vendor. Every arch-review, and every review after a developer re-entry, also runs on
Antigravity (`--vendor both`; Gemini only, pinned and self-reported; not sandboxed —
[boundaries](rules/boundaries.md)), ending `SEAT-EXITS codex=<c> agy=<a> merged=<m>`; the
tester stays Codex only. When KASPER judges a question contested (the trigger in the skill's step 3),
`python3 "$HOME/.claude/scripts/debate.py" architect --brief <file> --out <file>`
([debate.py](scripts/debate.py), prompts in [debate/](debate/)) runs a Claude + Codex +
Antigravity debate (`agy` proposes, never judges, and is not sandboxed —
[boundaries](rules/boundaries.md)) — propose → anonymised critique → Fable judge — and hands KASPER one report; the
architect agent then authors `docs/design/` from it and the arch-reviewer seat judges as before.

## Skills ([skills/](skills/))

[kasper](skills/kasper/SKILL.md) — become the project's KASPER.
[webapp-testing](skills/webapp-testing/SKILL.md) — Playwright tooling for testing
local web apps.

## Commands ([commands/](commands/))

[/adr](commands/adr.md) (scaffold an ADR) ·
[/new-task](commands/new-task.md) (scaffold a task doc) ·
[/checkpoint](commands/checkpoint.md) (commit+push a subtask; refuses shared
branches) · [/until-green](commands/until-green.md) (loop tests until green) ·
[/permit](commands/permit.md) (curate the permission ledger) ·
[/overnight](commands/overnight.md) (`on|off` — keep KASPER working through `tasks/BACKLOG.md`) ·
[/quiet](commands/quiet.md) (`on|off` — milestone-only messages; flag in `tasks/STATUS.md`).

## Hooks ([settings.json](settings.json) → [scripts/](scripts/))

Every hook command runs through one dispatcher —
`python3 "<home>/.claude/scripts/run_hook.py" <name>`
([run_hook.py](scripts/run_hook.py)), which `runpy`s the home copy in-process;
the project's own `.claude/scripts/<name>.py` runs instead only in the source repo recorded in
`~/.claude/kasper-manifest.json`.

- SessionStart → [project_dirs.py](scripts/project_dirs.py) (creates
  `claude-memory/` + `claude-temp/` in the project root, excludes those two plus `/tasks/`
  in the repo's local `.git/info/exclude` — never the shared `.gitignore` — and `/docs/adr/`
  too unless `gh` reports the repo `PRIVATE`, printing `ADRs: tracked (private repo)` or
  `ADRs: local-only`; wires the harness memory path into the project, and creates
  `claude-temp/sessions/<id>/`, printing that scratch path into context).
- PreToolUse on Bash → [bash_permission_gate.py](scripts/bash_permission_gate.py)
  (ledger gate; quote/comment-aware; ask/unknown falls through to the native prompt).
- PostToolUse on Bash → [permission_recorder.py](scripts/permission_recorder.py)
  (approved commands become grants — validated, junk-proof); on Edit/Write →
  [autoformat.py](scripts/autoformat.py) (ruff format).
- Notification/Stop → [notify.py](scripts/notify.py) (alerts only when the human is needed:
  on Stop, only when the last paragraph of the final reply has a sentence ending in `?`; on
  Notification, for every type — unknown or missing included — except `idle_prompt`,
  `auth_success`, `agent_completed`, `elicitation_complete` and `elicitation_response`. An
  alert is a native system sound — macOS Glass for Notification and Funk for Stop, the Windows
  and freedesktop equivalents, the bundled `notify.wav` as the fallback — and on macOS also a
  popup naming the repo and event, via optional `terminal-notifier` (click opens the repo's
  window) or the built-in `osascript` fallback). Stop → [overnight.py](scripts/overnight.py) (keeps a session
  that ran `/overnight on` working through the backlog; silent otherwise).
- Command helpers: [git_checkpoint.py](scripts/git_checkpoint.py) (backs
  `/checkpoint`) · [new_task.py](scripts/new_task.py) (backs `/new-task`). Beside them,
  [codex_seat.py](scripts/codex_seat.py) runs a verification seat (Codex, `agy` or both),
  [debate.py](scripts/debate.py) runs a contested question's debate — KASPER calls both
  directly; neither is a hook.
- Settings also carry the built-in deny backstop: `sudo`, `rm -rf`, force-push,
  shared-branch pushes, and the credential paths — the ledger can widen what auto-runs,
  never those.
  They also carry a narrow allow list for routine git/gh operations: in auto mode only settings
  rules resolve before the classifier, a hook's allow is not documented to, and deny rules still win.
  `install.py` merges the hooks and unions the allow/deny lists; every other top-level key here
  (today `autoContinueAtUsageLimit: true` — a session waits out a usage limit, then continues) is
  copied into the home settings only when they lack it, so the home value always wins.

## Where things are

Everything above lives beside this file, under `~/.claude/` — the Codex seat prompts in
`codex/` and the debate prompts in `debate/` among them. [AGENTS.md](AGENTS.md) is the
tool-neutral digest of the rules; `install.py` also renders it into `~/.codex/AGENTS.md`
and the Antigravity plugin `~/.gemini/config/plugins/kasper/` — its only writes outside this
home. The source of truth is the
kasper-orchestrator repo — the project's only home. Its decision record lives in the clone's
local, git-excluded `docs/adr/`: the hook excludes `docs/adr/` unless the repo is private, and a
checkpoint stages ADRs only where the exclude file lacks the entry. Change the config there
and run its `install.py` to bring this home up to date; never hand-edit this home copy and
expect it to survive — an install replaces the files it owns (backing up what it overwrites)
— and never let a session rewrite it silently.

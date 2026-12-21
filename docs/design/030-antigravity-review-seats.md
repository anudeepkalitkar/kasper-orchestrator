# Design 030: Antigravity as a second reviewer and arch-reviewer, Gemini only

- **Status:** accepted with ADR-0018 (2026-12-18), revision 3. This is the smaller scope the human chose on
  2026-12-18, and it replaces the strict revision 2 in full.
- **ADR:** [ADR-0018](../adr/0018-antigravity-review-seats.md) (accepted 2026-12-18). It amends ADR-0017.

## What and why

The human's fixed decisions:

1. Every **arch-review** runs on Codex **and** Antigravity (`agy`) in parallel.
2. The **reviewer** runs on Codex alone at `Rounds: 0/3` and on both from `Rounds` ≥ 1. Either
   `REVIEW: changes` means changes.
3. agy runs **Gemini** and never starts Claude. This covers every agy call, the debate included.
4. The **tester** stays Codex only.
5. One recorded agy spike sets which read tools a review seat may use. Web search stays allowed
   in the debate seat only.

**Done:**

- `codex_seat.py reviewer|arch-reviewer --vendor both` runs both CLIs at once, writes two
  reports, prints `SEAT-EXITS codex=<c> agy=<a> merged=<m>`, and exits `<m>`.
- Every agy call pins a numbered Gemini id, and a run that reports another model or shows a
  subagent does not count.
- A call without `--vendor` behaves exactly as today.

## Modules touched

**`.claude/scripts/debate.py`**

- **Import of `codex_seat` (l.73–81).** `from codex_seat import (...)` becomes `import codex_seat`.
  The six names (`launch`, `kill_and_wait`, `NO_SUBAGENTS`, `RUN_LOG_SUFFIX`, `describe_argv`,
  `resolve_executables`) are read as `codex_seat.<name>` at call time. No module-level statement
  reads a `codex_seat` attribute, so `codex_seat.py` can `import debate` at its top without a
  cycle failure.
- **Model id check.** `AGY_MODEL_PREFIX` (l.123) becomes
  `AGY_MODEL_PATTERN = re.compile(r"^gemini-\d")`, which `parse_seat` (l.309) checks with
  `.match`. Routers (`gemini-pro-orchestrator*`) and non-Gemini ids exit 2.
- **`agy_argv` (l.586).** It keeps `--model seat.model` and the deny set. Its `--settings` gain no
  `orchestrator` key: the spike could not verify that pin (§Spike).
- **New `agy_model_problem(raw) -> str | None`.** Uses `agy_events`. The first `init` event's
  `init.model` must be a string matching `AGY_MODEL_PATTERN`.
- **New `agy_step_problem(raw, tools: frozenset[str] | None) -> str | None`.** Rejects a step
  whose `step_type` or `tool_name` contains `subagent`, or that carries `subagent_info`. When
  `tools` is given, it also rejects a `tool` step whose `tool_name` is not in `tools`.
- **New `extract_gemini_response(log)`.** Reads the transcript once and returns `(None, problem)` for
  the model problem or `agy_step_problem(raw, None)`; otherwise `(text, None)` from `agy_seat_text`
  (task 031: no `extract_agy_response`, no `out` argument). `RESPONSE_EXTRACTORS` (l.833) points `agy` at it. A rejected
  debate seat becomes `empty`, which the quorum rule already handles; there is no new debate
  exit code.
- **`run_call` (l.922).** Gains a keyword `cwd: Path | None = None`, forwarded to
  `codex_seat.launch`.
- **Docstring and comment** (l.29, l.43, l.139). "subagents stay available" becomes "a subagent
  step invalidates the seat", and "`gemini-*`" becomes "a numbered `gemini-<digit>` id".
- **Unchanged:** `agy_seat_text`, `agy_events`, `agy_response_step`,
  `agy_result`, `agy_stdin`.

**`.claude/scripts/codex_seat.py`** (no new module, no new class)

- **Imports.** `import debate` at the top, after the same `sys.path.insert` debate.py uses
  (l.73). No module-level statement reads a `debate` attribute.
- **New names:** `Vendor = Literal["codex", "agy", "both"]`; `AGY_REVIEW_TOOLS: frozenset[str]`
  (provisionally `{"read_file"}`, final after the spike); `AGY_VENDOR_NOTE`;
  `GIT_TIMEOUT_SECONDS = 60`.
- **New functions:** `agy_report_path(out)` (`review.md` → `review.agy.md`, transcript
  `review.agy.md.log`); `fence(text)` (a backtick fence one longer than the text's longest run,
  at least 3); `change_under_review(project, base)` and `attached(project, paths)`, both `-> str`
  and raising `ValueError` (§Diff hand-off); `run_agy(...) -> tuple[int, str, str | None]` (code, reason, the report
  text kept only for a verdict), which prints nothing; and the pure `merge_exits(codex, agy) -> int`.
- **`run_codex(...)`** is today's `run_seat` body from `which("codex")` on, moved, plus a keyword
  `unreadable_exit` (default 5) for a report that exists but cannot be read or decoded.
  `run_seat` sequences the vendors (§Flow).
- **`parse_args`** gains `--vendor` (default `codex`), `--agy-model` (checked against
  `debate.AGY_MODEL_PATTERN`, default `debate.DEFAULT_AGY_PROPOSER`), `--diff-base REF`, and a
  repeatable `--attach PATH`.
- **`main`** exits 2 for: a `tester` with any vendor but `codex`; an agy flag with
  `--vendor codex`; a `reviewer` with agy and no `--diff-base`; an `arch-reviewer` with agy and
  no `--attach`; `--diff-base` on an arch-reviewer or `--attach` on a reviewer. It prints the
  report paths last, Codex first. The docstring gains the vendor flag, the second report and
  `SEAT-EXITS`.

**Docs (documentor).** Each item gives today's text, then the change.

- **`.claude/rules/boundaries.md` l.28–34**, the second scoped exception. "Accepted for the
  debate proposer role only; any other Antigravity role needs a new decision" becomes "Accepted
  for the debate proposer and critic, the reviewer from round 1 and the arch-reviewer
  (ADR-0018); never the tester or a judge. A subagent step invalidates any agy run; web search
  stays allowed in a debate seat and invalidates a review seat after it has happened." **This is
  the human's decision record, so it lands only once ADR-0018 is accepted.**
- **"Codex seats" / "agy proposes" wording** in `rules/delegation.md` l.18,
  `rules/autonomous-workflow.md` §3, `.claude/CLAUDE.md` l.51 and l.83–98,
  `docs/ARCHITECTURE.md` l.14, l.38, l.107–120, l.135–138, l.179 and l.195, and `README.md` l.8,
  l.86–90 and l.115. The reviewer from round 1 and the arch-reviewer also run on agy; agy is never
  the tester or a judge. Document `SEAT-EXITS`, the second report, and agy's `~/.gemini` state.
- **`skills/kasper/SKILL.md` l.16, l.44 and l.123–134**: the forms and table in §Verify loop.
  **`commands/overnight.md` l.45**: agy 3 parks the item (a task with no arch-review and no re-entry never runs agy); Codex 3
  still ends the night. **`docs/design/agy-vendor.md`**: one line pointing here for the subagent
  rule. **`.claude/AGENTS.md`**: no line names agy or the seats (checked with grep), so no change
  is expected; the documentor confirms.
- **Unchanged:** `.claude/codex/reviewer.md` and `arch-reviewer.md` (the Vendor note goes into
  agy's prompt only), `install.py`, the ledger, and `settings.json`.

## Data and flows

### The Gemini pin

- **`--model <id>`**, where `<id>` matches `^gemini-\d`. The default is `gemini-4-neon-high`. An
  unknown id fails loudly in headless agy, per the researcher's reading of the docs.
- **The model check.** `init.model`, the stream's only model field, must match `^gemini-\d`.
- **Subagents.** Any subagent step rejects the run. There is no global switch to turn subagents
  off, and the browser subagent defaults to Gemini Flash.

### Diff hand-off

agy cannot run git (`command(*)` is denied), so the input goes into its prompt.

**Reviewer (`--diff-base <mainline>`).** Run at `project` with `GIT_TIMEOUT_SECONDS`:

1. `git status --porcelain --untracked-files=all --ignore-submodules=none`. Any output exits 2
   ("commit the task branch before a dual review"). This turns "KASPER checkpoints first" into a
   check, so untracked files need no handling of their own. Excluded scratch, `tasks/` and
   memory never show up; an ignored file is never committed, so it is not part of the change.
2. `git diff --no-color --no-ext-diff --no-textconv --no-relative --ignore-submodules=none REF...HEAD`. A failure, a
   timeout, an unknown `REF`, or an empty result exits 2.

Every flag that a user's git config could otherwise change is pinned on the command line:
`status.showUntrackedFiles`, `diff.ignoreSubmodules`, `color.*`, `diff.external`, textconv
drivers and `diff.relative`. Prefix and rename settings change only how the patch is written,
not what it contains.

The patch is appended as `## Change under review` inside `fence()`. Codex runs `git diff` itself
on the same clean tree.

**Arch-reviewer (`--attach PATH`, repeatable).** Each path must lie inside `project` after
`resolve()` (which follows symlinks) and must read as strict UTF-8. Anything else exits 2. Each
is appended as `## Attached: <relative path>` inside `fence()`. KASPER attaches the spec and the
proposed ADR. ADRs are git-excluded here, so attaching them is the only reliable way agy sees
them.

### Prompt

agy's prompt is `build_prompt(seat, brief, stacks)` (byte-identical to Codex's, which does not
change), then this note, then the input:

```
## Vendor note
You run read-only: no commands, no git, no web search, no subagents, no edits. Any of
those invalidates your review. Where the sections above say to run `git diff` or another
command, do not: the change (or the attached documents) is below and is authoritative.
Read other repository files for context only. Your first-line contract above still holds.
```

### Flow

```
run_seat: project, paths, build_prompt                    → 2 on failure (as today)
  agy requested: framed stdin, deny rules, output preflight → 2 on failure, no child of either vendor started
  --dry-run: print Codex argv, then agy argv; exit 0
  ThreadPoolExecutor(1).submit(run_agy)                   → (code, reason, report|None), prints nothing
  Codex requested: "== codex ==" (both only); run_codex() prints as today; in both, its 2 → 3
  agy result: "== agy ==" (both only); echo the report text run_agy returned (display only, no re-read); reason on stderr
  both: print "SEAT-EXITS codex=<c> agy=<a> merged=<m>"; exit m; else that vendor's code
```

Each vendor has its own timeout and process group, and one never cancels the other. Each
vendor deletes its own report before it starts (`run_call` does this for agy), so a
single-vendor retry with the same `--out` touches only that vendor's files.

Every report and transcript is read exactly once per run (`read_once`, a `FileRead` value
carried forward); a failed first read decides the exit and nothing is re-read, so an I/O failure
cannot turn into a retryable 5 on a second look. Undecodable (non-UTF-8) input no longer
crashes: a Codex report is 5 alone and 3 under `both`, the brief is 2, an agy report is 5.

`run_agy`, in order:

Every exit 2 (deny rules, `--out .`, a bad `--attach` symlink loop, an unusable output path) is
decided in `run_seat`/`main` before any child process of either vendor starts; `run_agy` itself
never returns 2. The output preflight (`output_paths`, `probe_outputs`) clears and proves
creatable every file the run writes — agy's report, `.log` and `.prompt`, plus Codex's report
and `.log` under `both` — so a directory or an unwritable location at any of them is 2 with
nothing launched. Under `both`, a 2 Codex still returns after that can only be its own files
failing mid-run, so it is reclassified as Codex 3 (blocked, no retry); a Codex-only call is
unchanged. `debate.run_call` writes every seat's `.prompt` with `newline=""`, so the bytes on
disk are exactly the bytes measured against the cap (no CRLF translation on Windows).

0. The size check (§Spike): a framed stdin over `AGY_MAX_PROMPT_BYTES` returns 5 before
   anything else, so an oversized input gives 5 even when agy is missing.
1. `which("agy")`, `debate.vendor_ready("agy", exe, taskkill)` (`agy usage`), and `taskkill`
   on Windows. Any of these missing → 3.
2. `debate.load_deny_rules(Path.home(), project)`, then `debate.agy_argv(exe,
   debate.Seat("agy", model, "R"), "architect", out_agy, deny)`. The role argument is unused.
   The deny rules were loaded (a problem → 2) before any vendor started.
3. `debate.run_call(argv, debate.agy_stdin(prompt), out_agy, log_agy, timeout, True, no_sections,
   taskkill, extract=<agy extractor>, timeout_exit=debate.AGY_TIMEOUT_EXIT,
   cwd=project)`. `no_sections` is a local function that returns `None`.
4. Classify the run (next section).

### Exit codes

There is no new code. Each vendor maps onto the existing table:

| Code | Codex (unchanged) | agy |
|---|---|---|
| 0 | approve / non-empty arch report | the same |
| 1 | `REVIEW: changes` | `REVIEW: changes` |
| 2 | bad call or input | bad call, the diff hand-off, deny rules, the output preflight (a directory or unwritable location at any of the run's files), `--out .`, an `--attach` symlink loop — all before any child of either vendor starts |
| 3 | not on PATH, not signed in, not runnable; under `both` also a Codex 2 after the preflight, or a Codex report that exists but cannot be read or decoded (Codex-only: 5) | not on PATH, `agy usage` not ready, no `taskkill`, launch error, an `OSError` on agy's own files after launch (blocked, no retry: `run_call` `failed` with `output unreadable`, or an unreadable transcript or report), non-zero exit other than its own timeout 3, **`agy_model_problem`**, a non-verdict report that could not be removed (the leftover path named) |
| 4 | timeout | `run_call` `timeout` (our kill or agy's exit 3) |
| 5 | no verdict / empty report | **`agy_step_problem(raw, AGY_REVIEW_TOOLS)`** (subagent, web search, unlisted tool), `run_call` `empty` (status, denied actions, empty message), no verdict, empty arch report, a framed stdin over `AGY_MAX_PROMPT_BYTES` (never sent) |

The agy order is: `failed` → 3, `timeout` → 4, model problem → 3, step problem → 5, `empty` → 5,
then the verdict, taken from the extracted text (codex_seat does not read agy's report back from disk). Every agy
exit other than 0 or 1 removes agy's report (`discard_report`), so none survives one; the
transcript stays. A wrong model is 3 (stop) rather
than 5 (retry), because it points to configuration, not to one bad run.

**`merge_exits`:** if either code is 1, the result is 1. Otherwise both 0 gives 0. Otherwise the
result is the first non-zero code, Codex before agy. The arch-reviewer never yields 1.

### Verify loop (SKILL.md)

- **tester, and the reviewer at `Rounds: 0/3`:** unchanged.
- **reviewer at `Rounds` ≥ 1:** git-workflow checkpoints on the tester's recorded green, then
  `--vendor both --diff-base <mainline>`.
- **arch-reviewer:** always `--vendor both --attach <spec> [--attach <adr>]`. A P1 from either
  report goes to the architect.

| `SEAT-EXITS` | Action |
|---|---|
| merged 0 | As today. For the arch-reviewer, read both reports. |
| merged 1 | Re-entry by class using both reports (agy's may be absent). Round +1. Nothing is retried. |
| either 2 | Fix the call and rerun once. A second 2 → blocked. |
| Codex 3 | As today. Under `both` it also covers a Codex 2 after the preflight, or an unreadable Codex report: blocked, no retry. |
| agy 3 | **Blocked.** By day, stop and give the human the reason (not signed in, a launch or own-file failure, or a non-Gemini model). Overnight, park the item. |
| a vendor's 4 or 5 | Retry that vendor alone (`--vendor codex` or `--vendor agy`, same `--out`, today's remedy for the code). The other vendor's code stands; merge it with the retry's code. A second 4 or 5 from the same vendor → **blocked**. An agy 5 for an oversized prompt (§Spike) is not retried; it is blocked at once. |

Retries never use a round. There is at most one retry per vendor per review.

**Decided by the human (2026-12-18): when agy alone fails, the review is blocked.** Merged 0
needs both codes to be 0, so a Codex approve never certifies a dual review by itself. A blocked
review stops by day: KASPER asks the human, who may answer "land on Codex alone", and only that
answer lands it. Overnight the item is parked. The same holds for an arch-review whose agy half
fails.

## Spike

**Node A, done 2026-12-18** (evidence: `claude-temp/sessions/d07df72a-3eee-497e-9c8b-b90279d430de/reports/030-spike-a.md`):

- **Model pin.** `--model gemini-4-neon-high` gives `init.model` = `gemini-4-neon-high`.
- **Planner and executor.** The nested `orchestrator: {planner, executor}` setting was silently
  accepted even with the fake id `gemini-0-probe`, and the dotted keys were rejected
  (`unknown setting "orchestrator.executor"`). The pin was unverifiable, so the human chose
  `--model` only: `agy_argv` carries no `orchestrator` key.
- **Input size.** At about 0.5 MB, agy silently cut stdin to about 191 KB and still exited 0 with
  `SUCCESS`. A probe at 128 KB passed: the diff was 131072 bytes, the prompt 131248 bytes, and the
  sentinel was quoted. So `codex_seat.py` sets `AGY_MAX_PROMPT_BYTES = 131248`. `run_agy` measures
  the framed bytes written to agy's stdin (`debate.agy_stdin`, larger than the prompt it
  escapes), counting the diff and `--attach` content alike. An input over the cap is never sent: it returns agy 5 "change exceeds the probed input size" and
  is blocked with no retry, and the human decides (for example, land on Codex alone).

**Still to do (plan node C): the seat-run spike.** After a checkpoint, run
`python3 .claude/scripts/codex_seat.py reviewer --vendor agy --diff-base master --stack python --brief <scratch>/030-spike-brief.md --out <scratch>/reports/030-spike.md`
with `AGY_REVIEW_TOOLS = {"read_file"}`. Record the exit code, `init.model` and every
`tool_name` in the task doc. `AGY_REVIEW_TOOLS` becomes `read_file` plus the read-family tools
seen (`view_file`, `list_dir`, `grep_search`, `find_by_name`), and nothing else. **Stop and
report** if `init.model` is not the pinned id, or if a non-read tool or a subagent appears.

## Boundaries

- **Writes.** Two reports, their `.log` files and agy's `.prompt`, all beside `--out` in scratch.
  `git status` and `git diff` are read-only.
- **agy is not OS-sandboxed.** It is read-only only through its own `--settings` denies, the
  debate's set. It may still write under `~/.gemini`. A subagent may add `.git` worktree entries
  and `subagent-*` branches. A web search can run before the review is rejected. Rejection
  throws away the verdict, not the side effect.
- **Permissions.** Extending this risk to review roles needs ADR-0018 accepted and the
  boundaries text above. No ledger or settings change is needed.

## Test plan by tier

Gate: `ruff check . && mypy && pytest tests/unit`.

**unit/** (no I/O; fakes as in `tests/conftest.py`)

- `test_debate_agy.py`: `agy_model_problem` accepts `gemini-4-neon-high` and rejects no `init`,
  no model, `claude-…` and `gemini-pro-orchestrator`. `agy_step_problem` rejects a subagent step
  type, a subagent tool name and `subagent_info`; with a set it rejects `search_web`, and with
  `None` it allows it. `extract_gemini_response` delegates only when both checks pass and is
  wired into `RESPONSE_EXTRACTORS`. `parse_seat` refuses a router. `agy_argv` carries no
  `orchestrator` key. `run_call` forwards `cwd`.
- `test_codex_seat.py` (or a sibling `test_codex_seat_agy.py`): `merge_exits` over codex
  {0,1,3,4,5} × agy {0,1,3,4,5} against an oracle; every `main` refusal exits 2;
  `agy_report_path`; `fence` with backticks inside; `change_under_review` with git faked (a dirty
  tree, the exact argv, an empty diff, a git failure or timeout); `attached` (an outside path, a
  symlink pointing outside, non-UTF-8); the prompt order, with Codex's prompt unchanged; the
  `run_agy` mapping (`failed`→3, `timeout`→4, a model problem→3 even when the run was `empty`, a
  step problem→5, `empty`→5, changes→1, approve→0, an empty arch report→5); the `both` output
  order; one vendor's timeout not stopping the other; and no `--vendor` giving today's argv,
  output and codes. Patch targets are `codex_seat_under_test.debate.<name>`, and the launch
  inside `run_call` is `codex_seat_under_test.debate.codex_seat.launch`.

**Existing tests that change:**

- `tests/unit/scripts/test_debate.py` l.531, l.604, l.632: `setattr(debate, "launch", …)` →
  `setattr(debate.codex_seat, "launch", …)`. l.583: `debate.kill_and_wait` →
  `debate.codex_seat.kill_and_wait`.
- `tests/integration/scripts/test_debate.py` l.368, l.377: `debate.launch` →
  `debate.codex_seat.launch`.
- `tests/unit/scripts/test_debate_agy.py` l.173: `agy:gemini-test` → `agy:gemini-4-neon-high`.
  Otherwise the stricter `parse_seat` exits before the judge check this test exists for. l.23 and
  l.30 call `agy_argv` directly, which does not validate, so they stay.
- `tests/helpers/debate.py` `agy_events`: add a leading `init` event with
  `"model": "gemini-4-neon-high"`, so fake debate agy seats pass the model check.
- `tests/integration/scripts/test_debate.py` l.98, mode `empty`: the fake agy child
  (`tests/helpers/debate_child.py`) writes a stream with no `init`. The model check now runs
  before extraction, so the expected `propose empty (no result event)` becomes
  `propose empty (no init model)`. Its stale-output assertions (l.96 and l.101–106) stay.
- Swept for other streams that lack an `init`: `debate_child.py` builds every other agy stream
  through the helper, which gains the `init`. The unit stream tests call `extract_gemini_response`
  and `agy_seat_text` directly, which do not run the model check. No test drives
  `RESPONSE_EXTRACTORS` with a hand-built stream. The `sys.modules["codex_seat"]` patches stay
  valid, because that module is `debate.codex_seat`.
- New unit case: a framed agy stdin over `AGY_MAX_PROMPT_BYTES` gives agy 5 without a launch.

**integration/** (`tests/integration/scripts/test_seat_imports.py`, real subprocess; command
`pytest tests/integration`):

- both scripts' `--help` exit 0, and both modules import in either order in a fresh interpreter;
- `change_under_review` on a temporary repo gives the branch's diff when clean, and the
  dirty-tree error when there is an untracked file. This runs both under default config and with
  `status.showUntrackedFiles=no`, `diff.external` and `diff.relative=true` set in the temporary
  repo's config, and the results must be the same.

**e2e** (interactive; needs both sign-ins and the human's go): the spike, then one
`arch-reviewer --vendor both --attach <this spec> --attach <ADR-0018>` that prints
`SEAT-EXITS codex=0 agy=0 merged=0`.

## What is not guaranteed

- **Gemini is pinned and self-reported, not proven.** agy emits no per-step model and no
  provider signal. A fallback or model switch that leaves no trace in the stream is invisible.
  No quota failover is documented, and no account setting restricts agy to Google models.
- **Subagents and web search are rejected after the fact**, together with their side effects.
- **Silent read denials.** `spike/ev6/c2.jsonl` (task 029) shows a denied read ending in
  `SUCCESS` with no `denied_actions`. agy may miss a context file. The change itself is in the
  prompt, so it cannot be lost this way.
- **Parsing is lenient**, as in the debate: non-JSON lines are skipped, so a marker inside a
  malformed line is missed.
- **Only the main model is pinned.** `--model` is pinned and `init.model` is self-reported. The
  planner and executor could not be pinned (node A spike), so the models they use are unknown.
- **Truncation above the cap is silent.** agy cut an oversized stdin to about 191 KB with exit 0
  and `SUCCESS`, and `run_call` (debate.py l.996) checks the response, not the input. The
  131248-byte cap is one passing probe, not a per-run check. Sizes between the cap and about
  191 KB are untested and are never sent. First real occurrence, 2026-12-18: this task's own
  diff framed to 143,982 stdin bytes, agy returned 5 without being sent, and the human chose to
  land on the Codex review alone — the designed behaviour.
- **Orphans.** A killed KASPER Bash call can leave a vendor running, and that vendor can rewrite
  its own report later. Isolating each attempt's output was dropped with the strict design.

## Open questions

None. The earlier question (agy alone fails) was decided by the human on 2026-12-18: the review
is blocked (§Verify loop). Any stop condition in §Spike comes back to the human as a new
question.

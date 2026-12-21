# Design: Antigravity (`agy`) as a third vendor — shared rules and an unsandboxed debate proposer

- **Status:** built 2026-12-06 (task 029). Replaces this file's earlier draft, which specified
  confined `agy` verification seats; that design was abandoned on the spikes' findings below.
- **ADR:** ADR-0017 (accepted, local-only — this repo is public)
- **Scope:** `install.py` (one shared rules file for Claude Code, Codex and Antigravity) and
  `.claude/scripts/debate.py` (an `agy` debate seat). The Codex seats (`codex_seat.py`,
  `.claude/codex/`) are unchanged.

## What and why

The human asked for Google's Antigravity CLI (`agy`, version 1.5.24 in the spikes) as a third
vendor beside Claude and Codex. Four spikes (2026-12-04 to 2026-12-05) showed that `agy` cannot be
confined the way a Codex seat is: no setting closes every route by which a run writes outside its
workspace or reaches the network. The human's decision (2026-12-06):

1. The Codex seats stay exactly as they are.
2. One shared rules file, `.claude/AGENTS.md`, is installed for all three tools.
3. `agy` joins `debate.py` as a headless **proposer** (it also critiques, like every proposer),
   read-only by its own deny settings and **not sandboxed**. It never judges.

## Decisions (chosen first, then rejected)

| Point | Chosen | Rejected |
|---|---|---|
| `agy` role | Debate proposer and critic only, never judge (pre-flight exit 2 for an `agy` judge). | Confined `agy` tester/reviewer seats: not achievable — see the findings below. Unconfined `agy` seats or developer: not now. |
| Confinement | `agy`'s own `--settings` deny rules, plus `--mode accept-edits`; no OS sandbox. | `agy --sandbox`: the findings below leave routes it does not cover. |
| Rules delivery | One hand-written `.claude/AGENTS.md`, rendered by `install.py` into Codex's and Antigravity's global locations. | Concatenating subsets of `.claude/rules/`: needs section markers and parsing, and the whole files carry Claude-only material (the ledger, hooks, `/checkpoint`). |
| Default roster | `codex:gpt-6-astra`, `agy:gemini-4-neon-high`, `claude:sonnet` ×2; judge `claude:fable`; 9 calls. | The previous default, one Codex and three `claude:sonnet`: no third vendor in a default debate. |

The findings that rule out a confined seat, each with its evidence (session scratch
`claude-temp/sessions/75f8dd82-6082-4e18-9e17-35866c95f86e/reports/`, local-only):

- **Hooks run outside the sandbox and outside deny rules**, cannot be disabled, and a hook file
  written mid-run is picked up later in the same run — `029-spike.md` (hooks row),
  `029-spike-3.md` §A.
- **Web search cannot be denied**: `read_url(*)`, `execute_url(*)` and `search_web(*)` all failed
  to stop `search_web` — `029-spike-3.md` §C.
- **The subagent tool is not a permission action**, so it cannot be denied — `029-spike-2.md`.
- **A subagent with a `branch`/`share` workspace makes `agy` itself run `git worktree add`**: it
  writes `subagent-*` worktree entries, branches and reflogs into the project's `.git` and copies
  the working tree (tracked and untracked, not ignored files) to
  `~/.gemini/antigravity-cli/worktrees/`; `write_file` denies on both paths did not stop it, and a
  subagent read a read-denied file through its copy — `029-spike-4.md` (C11, C14).
- **The default mode `auto` reads outside the workspace without asking** (agy reference,
  `agentMode`, v1.5.14+) — `029-developer.md` look-up (e).

## The seat as built

### argv

`agy_argv` in `debate.py` builds, with the `shutil.which`-resolved executable as head:

```
<agy> -p "" --model <gemini-*> --input-format stream-json --output-format stream-json
      --print-timeout 0s --disable-slash-commands --mode accept-edits --settings <json>
```

`--settings` is passed inline (never saved by `agy`):

```json
{"toolPermission": "request-review", "allowNonWorkspaceAccess": false,
 "permissions": {"deny": ["write_file(*)", "command(*)", "mcp(*)", "<read_file(...) per Read deny>"]}}
```

- `--print-timeout 0s` is `agy`'s documented "wait until the turn completes", so the debate's own
  `--timeout` group kill is the only deadline.
- `--mode accept-edits` because `auto` reads outside the workspace; deny rules hold in every mode.
- Web search stays available, by the human's decision. Since design 030 a subagent step, or a
  stream whose `init.model` is not a numbered Gemini id, voids the seat (it becomes `empty`).
- `parse_seat` refuses an `agy` seat whose model does not match `gemini-<digit>` (exit 2; a
  router id is refused too): `agy` also serves non-Google models, and only a Gemini id keeps the
  vendor mix real.

### Prompt in, answer out

- The prompt goes in on stdin as one stream-json line,
  `{"event": "user", "message": {"content": <prompt>}}` (`agy_stdin`), written to `<out>.prompt`
  and fed from that file like every other seat. `agy` reads stdin only with
  `--input-format stream-json` (`029-spike.md`, C11).
- stdout and stderr both go to `<out>.log`. After exit 0, `extract_gemini_response` reads the whole
  transcript once (undecodable bytes kept via `surrogateescape`) and hands it to `agy_seat_text`, the
  one boundary for untrusted `agy` output, which never raises: it returns the text or the reason
  there is none. A line that is not UTF-8, not JSON, nested too deep or not an object is skipped.
  The text is the highest-`step_index` `agent_response` step of the result's own
  `conversation_id` (interim messages and subagent streams are not the answer); its chunks are
  joined (a surrogate pair split across chunks is rejoined) and must be non-blank and valid
  Unicode — nothing is replaced. A closing step with no `text_delta` and a result with no
  `denied_actions` are normal shapes; a field present with the wrong type is malformed. The text
  is written to `<out>` and the usual section validation then runs.

### Readiness and exit mapping

- Readiness: `<agy> usage`, which exits 0 without a model call when signed in. Not on PATH or not
  ready → the debate exits 3 before any seat runs.
- Per call: the debate's timeout → `timeout` (group killed); `agy` exit 3 (its own print deadline)
  → `timeout`; any other non-zero exit → `failed exit N`. After exit 0 the call is `empty`, with
  the reason, when the stream has no `result` event, the result status is not `SUCCESS` (reason
  `result status <status>`, the status passed through `safe_text` — one bounded printable line), the result
  lists `denied_actions` (an auto-denied Ask cut the turn short), or the final message is blank.
  A malformed stream — a `step_update` or `result` payload of the wrong shape — is also `empty`
  with its reason; any other failure inside the parse is `empty` with
  `malformed agy stream: <exception type>`, never an exception. A final message that is not valid
  Unicode (a lone surrogate) is `empty` (`final message is not valid Unicode`). A seat file that
  exists but cannot be stat'd or read is `failed` (`output unreadable: …`), never `empty`: it is
  no proposal or critique and counts against quorum, and a failed judge ends the debate with 5.
  A deny-rule hit is a tool error inside the turn, not a `denied_actions` entry, so a seat whose
  write was refused still answers.

### Deny translation — fail closed

Pre-flight loads the session's `permissions.deny` when a Claude **or** `agy` seat is in the roster
(none → exit 2) and translates every Claude `Read(...)` rule for `agy` (`agy_read_denies`):

- `Read(~/x/**)` → `read_file(<home>/x)`, `Read(//etc/**)` → `read_file(/etc)`; the trailing `/**`
  is dropped because `agy`'s directory form covers the subtree. Each target is emitted as written
  and, when it differs, resolved (`/etc` and `/private/etc` on macOS). A bare `Read` → `read_file(*)`.
- A relative or settings-relative path, or one with a glob, has no faithful `agy` form: pre-flight
  refuses the whole debate with exit 2 rather than run a seat with a missing deny.
- `Edit`/`Write` rules are covered by `write_file(*)`, `Bash` by `command(*)`; other rules are
  skipped.

## Shared rules (`install.py`)

- `.claude/AGENTS.md` is an owned path (installed to `~/.claude/AGENTS.md`, where Claude Code does
  not read it) and the source of the shared rules. It opens by ranking a task prompt's own
  instructions and output contract above itself, and carries no output-format instruction, because
  it is loaded into every Codex seat and every Codex and `agy` debate seat.
- `render_shared` writes it, relative to the folder the Claude home sits in (`~` by default), to:
  `.codex/AGENTS.md` (verbatim), `.gemini/config/plugins/kasper/rules/AGENTS.md` (with
  `---\ntrigger: always_on\n---\n\n` prepended — the source carries no frontmatter) and
  `.gemini/config/plugins/kasper/plugin.json` (name, displayName, version, description).
- Overwritten files are backed up under `shared/` in the run's backup directory; the manifest
  records their hashes under a `shared` key, which `--status` and `--uninstall` read. That key is an
  exact allowlist of the three paths — any other key is refused. Uninstall prunes only the emptied
  `kasper` plugin directory, never `~/.codex` or `~/.gemini`.
- Every shared path is checked before any read, hash, backup, write, delete or prune: no component
  below the home folder (leaf and dangling links included) may be a symlink, and the resolved path
  must stay inside it. A refused path stops install and uninstall with exit 1 before anything is
  written or deleted; `--status` prints `blocked  ~/<path>  <reason>` and exits 1.

## Accepted risks (the human, 2026-12-06, debate proposer role only)

An `agy` debate seat is not sandboxed. A run may write under `~/.gemini` (conversation history,
worktree copies of the repository), may add worktree entries and `subagent-*` branches to the
project's `.git`, and may use web search. File writes, shell and MCP are denied by `agy`'s own
settings — the tool's setting, not an OS sandbox. A subagent can read the worktree copy of a file
a project-local deny covers; today's session denies all name paths outside the project, so no copy
holds them. Any other `agy` role needs a new decision. Recorded in `.claude/rules/boundaries.md`.
The reviewer and arch-reviewer roles were added on 2026-12-18: see
`docs/design/030-antigravity-review-seats.md` (it also owns the subagent and model rules).

## Unverified

- That `agy` loads the `kasper` rules plugin live (`agy plugin list` after the human's install).
- Windows: the inline `--settings` JSON through a `.cmd` shim may be mangled by quoting.
- `agy usage`'s exit code when signed out.

## Not built / later

- An `agy` tester seat (the reviewer and arch-reviewer were built by design 030).
- "Every vendor in every role" — parked by the human; no decisions made.

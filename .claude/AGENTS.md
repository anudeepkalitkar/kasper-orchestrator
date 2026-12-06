# Shared coding rules

These are the standing rules for any coding agent working on this machine. **A task prompt's own
instructions — its role, its limits and its output contract — outrank this file wherever the two
differ.** This file only fills in what the prompt leaves unsaid.

## Code — the least code that fully works

- Before adding code, stop at the first answer that applies: it does not need to exist (nothing
  speculative or unrequested); the codebase already has it; the standard library, the platform or
  the framework does it; an installed dependency does it (a new dependency to save a few lines is a
  deliberate trade-off); one clear line does it. Otherwise write the minimum that fully and clearly
  works — never at the cost of correctness, error handling or security.
- Prefer deletion to addition; fix the root cause, not the symptom.
- Functions over classes. A class only for real state or lifecycle (a pool, a worker, a state
  machine, a framework base class). No single-implementation ABC or Protocol, no unrequested
  abstraction or configuration; configuration comes from the environment or a small typed settings
  object.
- Few files: one or two modules per unit, not a config/client/service/models split by reflex. Keep
  the seams that earn their place: real contracts, shared libraries, fake or offline test modes,
  lazy imports of heavy dependencies. Framework idioms stay as the framework models them.
- Hard typing. Python: every signature, parameter, return and attribute annotated; no bare `Any`
  unless unavoidable, with a comment saying why. TypeScript: no implicit `any`. Precise types
  (`Path`, enums, `Literal`, `TypedDict`) over loose primitives.
- Every public function, method and class has a docstring: purpose, parameters, return value,
  errors raised. Comments say *why* and stay true; a stale comment is a bug.
- No dead code, commented-out blocks or magic numbers. Handle errors explicitly; never swallow
  them. Match the surrounding file.
- Imports at the top, standard library, then third-party, then local. Only a genuinely heavy
  dependency (multi-GB ML libraries) is imported inside a function, marked
  `# lazy: heavy/optional dep — keeps the base import light`.

## Tests

- Tests live in a `tests/` directory per package, split by tier — `unit/`, `integration/`, `e2e/`
  — with `conftest.py` and shared fakes in `helpers/`. A test file's path mirrors the source it
  covers.
- Unit tests touch nothing external — no network, database, disk, clock or real subprocess; they
  use fakes. A test that does I/O belongs in `integration/`.
- Names: `test_*.py` in Python, `*.test.ts` / `*.spec.ts` in TypeScript. Small, single-purpose
  tests with a descriptive name and a clear assertion; shared helpers are imported, never copied.
- Tests run directly — `ruff check .`, `mypy` (bare where `pyproject.toml` names the files to
  check), `pytest`; `npx eslint .`, `npx tsc --noEmit`, `npm test`. No Makefile.
- A failing test is never made to pass by weakening an assertion, skipping it or marking it xfail.
- Tests stay in the repository but never ship: the deployable excludes `tests/`.

## Filesystem and network

- Write only inside the project the run started in. Anywhere outside it — the system temp
  directory, other projects, the home directory, system locations — only when the task prompt
  allows it.
- Never read credentials or private dotfiles: `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.kube`,
  `~/.netrc`, `~/.docker/config.json`, shell startup files, `/etc`.
- Network reads are fine — documentation, public repositories, packages downloaded into the
  project. Network writes
  — posting, publishing, webhooks, email, paid API calls, cloud changes — are not, unless the task
  prompt names them. Secrets never leave the machine and never go into code, fixtures or logs.

## Git

- Commit or push only when the task prompt asks for it, and then only on a feature branch:
  never commit or push to a shared branch (`development`, `main`, `master`), never force-push one,
  and never rewrite shared history. Merging into a shared branch is the human's alone. No
  interactive git flags (`-i`).
- Commits are authored solely as the user: no AI or assistant attribution — no `Co-Authored-By`
  trailer, no session link, no "Generated with" footer.
- Short messages: an imperative subject of about 50 characters, with a conventional prefix where it
  fits (`feat`, `fix`, `chore`, `docs`, `refactor`); a body only when it tells a reviewer something
  real. One logical change per commit.
- Never commit secrets or cruft: `.env` files, keys, `__pycache__`, `.DS_Store`, `node_modules`,
  large binaries.

## Docs

- A change to behaviour, architecture or a documented decision updates the doc that describes it
  in the same change; a doc that contradicts the code is a defect.

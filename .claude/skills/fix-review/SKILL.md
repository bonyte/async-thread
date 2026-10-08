---
name: fix-review
description: Test-first fix loop for the REVIEW[HIGH|MED|LOW] comments in this repo. It picks one review item (the next unblocked REVIEW[HIGH] by default, or the one named in the arguments), writes a test that demonstrates the bug, commits that test as a strict xfail, and stops for review; with "continue" it implements the fix, removes the xfail and the REVIEW comment, runs the full check and commits the fix. Use this whenever the user wants to work on, fix, or tackle a REVIEW item, a review finding, "the next HIGH", a specific issue named in a REVIEW comment (collision, idempotency, unread counter, auth, lost update, timestamps, ...), or says "/fix-review continue" or "ok, write the fix" after a failing test was committed.
arguments: [target]
---

# fix-review

Work through the `REVIEW[...]` comments left by the architecture review, **one item per cycle**, test first:

1. **Phase 1, prove the bug:** write a test that fails because of the bug, commit it as a strict xfail, and **stop** so the user can review the test.
2. **Phase 2, fix it** (when the user says continue): implement the fix, flip the test to passing, run the full check, and commit.

The pause matters: reviewing the test before the fix is how the user confirms they understand the bug. Keeping the test and the fix as two separate commits also leaves a history that shows the bug existed and that the fix addressed it.

Current state, loaded when the skill starts:
- Branch: !`git branch --show-current`
- Uncommitted changes: !`git status --short`
- Last 3 commits: !`git log --oneline -3`
- Open HIGH items: !`git grep -n "REVIEW\[HIGH\]" -- app tests`

## Working rules

- **Interpreter.** The shell may not have the venv activated, so call it explicitly: `.venv/Scripts/python.exe` on Windows, `.venv/bin/python` elsewhere. The examples below write `PY` for it.
- **Branch.** Work on `rework` or a feature branch, never `main`.
- **Start from clean and green.** If there are uncommitted changes, ask the user what to do with them rather than sweeping them into your commits. If `PY scripts/check.py --fast` is red before you start, stop and report it. Otherwise you can't tell your failures from existing ones.
- **Never push.** Pushing happens through the user's checkpoint flow.
- **One item per cycle.** Related REVIEW comments that share a root cause (for example the three auth comments in `app/routes.py`) count as one item if a single fix resolves them. Say which comments you're grouping.

## Phase 1: prove the bug

Run this when invoked without `continue`.

### 1. Choose the item
- If the arguments name an item (a keyword like "collision" or "idempotency", or a `file:line`), use it.
- Otherwise pick the next **unblocked** `REVIEW[HIGH]` item. Read `references/review-items.md`, which maps every HIGH item to what it depends on and the recommended order.
- If the requested item is blocked (auth needs participant columns, for example), say what blocks it and offer the blocking item instead. Don't half-implement the dependency inside another item's cycle.

### 2. Understand the bug concretely
Read the REVIEW comment and the code around it. Write the bug down as a concrete scenario, with inputs, the expected result and the actual result. For example: "`participant_hash('a|b','c') == participant_hash('a','b|c')`, so two different pairs share one thread." If you can't state it that concretely, you don't understand it well enough to test it yet.

### 3. Write the test
- **Put it where it belongs:** `tests/test_threads.py` for thread creation and hashing, `tests/test_messages.py` for messages and unread counts, or a new file such as `tests/test_concurrency.py` when no existing file fits.
- **Assert the correct behaviour.** The test should pass once the bug is fixed, which means it fails now.
- **Drive it through the endpoint** (the `client` fixture) whenever the bug is visible over HTTP. Several existing tests only exercise ORM queries copied into the test, and the review flagged that as a weakness.
- **Mark it as a strict xfail:**
  ```python
  @pytest.mark.xfail(strict=True, reason="REVIEW[HIGH] <file>:<line>: <one-line bug summary>")
  ```
  Why: the project rule is never to commit while the check is red, but the failing test should still be committed on its own. A strict xfail keeps the suite green while the bug exists. Once the fix makes the test pass, `strict=True` turns that unexpected pass into a failure, so the fix can't land without removing the marker.
- **Some items can't be shown by a normal failing test on today's setup.** Examples: concurrency on SQLite, which serializes writes; `create_all` vs migrations; tests that are themselves the problem. For these, `references/review-items.md` gives the equivalent proof. Use it, and say plainly in your report what kind of proof it is. Never write a test that passes trivially just to have one.

### 4. Confirm it fails for the right reason
Remove the xfail marker temporarily, or run with `--runxfail`:
```bash
PY -m pytest tests/<file>.py::<test_name> -q --runxfail
```
It must fail with an **assertion that shows the bug**, not with an ImportError, a fixture error or a typo. Then run `PY scripts/check.py --fast` with the marker in place. It must be green; the new test shows as `x`.

### 5. Commit the test only
```bash
git add tests/<file>.py
git commit -m "test: add failing test for <bug in plain words>" -m "Demonstrates REVIEW[HIGH] at <file>:<line>. Marked strict xfail until the fix lands."
```

### 6. Stop and report
Use this structure, then end your turn:

```
## REVIEW item: <short name>  (<file>:<line>)
**Bug:** <the concrete scenario from step 2>
**Test:** <test path::name>. It asserts <what>; it currently fails with: <key line of the assertion error>
**Commit:** <hash> test: ...
**Planned fix:** <2–5 bullets: files to change, approach, schema/migration impact, tests or smoke checks that will change on purpose>
**Next:** review the test, then say "/fix-review continue" (or tell me what to change).
```

## Phase 2: fix it

Run this when invoked with `continue`, or when the user approves the planned fix.

1. **Find the pending item.** Look for the most recent `test: add failing test ...` commit and its `xfail(strict=True, reason="REVIEW[...")` marker. If there's none, say so and offer to start Phase 1.
2. **Implement the smallest fix** that makes the test pass and matches the REVIEW comment's recommendation, unless the user asked for something else.
   - Schema changes go through an Alembic migration once `alembic/` exists. If it doesn't exist yet and the fix needs a schema change, stop and say that Alembic is the blocking item.
   - Keep unrelated cleanups out of this commit.
3. **Remove the xfail marker and delete the REVIEW comment(s)** this fix resolves. Leave the other REVIEW comments alone, even nearby ones.
4. **Update behaviour that changes on purpose, in the same commit:** other tests that relied on the old (buggy) behaviour, `scripts/smoke.py` when the API changes, and the README's "Known limitations" when an item there is resolved.
5. **Verify:**
   ```bash
   PY -m pytest tests/<file>.py::<test_name> -q   # the target test now passes
   PY scripts/check.py                            # full gate: tests + live server on Docker Postgres/Redis + smoke test
   ```
   If the full check can't run because Docker is down, say so and run `--fast`. Don't report the full check as passing when it didn't run.
6. **Commit only the files this fix touched,** by explicit path. The repo holds untracked local files (benchmark scripts, outputs), so `git add -A` would sweep them in. Check `git status --short` first.
   ```bash
   git add app/<changed files> tests/<file>.py <any other files you changed on purpose>
   git commit -m "fix: <what changed, in plain words>" -m "Resolves REVIEW[HIGH] at <file>:<line>; <test path::name> now passes."
   ```
7. **Report:** the commit hash, the files changed, which checks ran and their result, any behaviour that changed on purpose, and the next unblocked HIGH item from `references/review-items.md` to suggest. Don't push.

---
name: delivering-milestone-prs
description: Use when starting, continuing, or finishing a GitHub milestone in the flask-postgresql-audit repository — including pulling up milestone issues, implementing and reviewing a batch PR, moving to the next batch after a PR merges, cutting a PyPI release, or closing out a milestone.
---

# Delivering Milestone PRs

## Overview

Deliver a `higamigu/flask-postgresql-audit` GitHub milestone as reviewed batches of PRs on a release branch, then merge to `main` and publish to PyPI only after explicit user approval. Choose implementation details in-thread. Ask the user only for: milestone reviewer selection, decisions with genuine product trade-offs, how to handle existing contributor PRs, and final approval to merge/release to `main`.

**REQUIRED SUB-SKILLS:** `test-driven-development` and `verification-before-completion`.

## Non-negotiables

- **Release base branch:** Create `release/vX.Y.Z` from clean, updated `main`. All batch PRs target `release/vX.Y.Z`; only the final release PR targets `main`. *(Target `main` directly only if the user explicitly asks; in direct-to-`main` mode, do not self-merge PRs unless explicitly authorized.)*
- **Milestone scope = semver promise:** Patch milestones (`X.Y.Z`, `Z > 0`) ship bug fixes only: no Alembic migration, no new or changed public API. Editing `templates/*.sql` or any table, column or constraint definition (including `extensions/document_staging/model.py`) counts as a migration, because alembic_utils and autogenerate make every user generate ops for it. A change that only affects configurations that could not map or run before the fix is not a migration: nobody has that schema deployed. When the fix you would choose needs one, first look for a fix that doesn't. Use it if one exists and file the cleaner version as an `enhancement` on the next minor milestone. If none exists, ask the user whether to move the issue to the next minor milestone.
- **Expand/contract for schema changes:** A release's migration must keep working with the previous release's code, so users can deploy and migrate in either order. Stop using a database object in one minor release and drop it in the next. CI runs `scripts/check_release_compat.py`, which writes with the latest PyPI release and the current checkout before and after the migration, and with that release after a downgrade. If a change cannot follow this, ask the user first. If they accept it, mark it `**BREAKING CHANGE**` in `CHANGES.md` with the required deploy order, and list it in `KNOWN_INCOMPATIBLE` in that script.
- **Batching & commits:** Group 2–6 related issues of one milestone touching overlapping surfaces into one PR. The surfaces are `core.py` attribution, `alembic/` + SQL templates, `extensions/document_staging`, `extensions/alembic_utils`, and CI/docs. Use a single-issue PR only for a standalone, large change. Never mix milestones. Use conventional commits in the repo's style: `fix:`, `feat:`, `docs:`, `ci:`, `test:`, `chore:`, with scope optional; `bump:` is reserved for the release commit. Break them down logically: one commit per issue (or per phase for a large issue), plus separate commit(s) for review fixes.
- **Changelog:** Every batch PR adds one user-facing bullet per issue under `## Unreleased` in `CHANGES.md`, using the file's `-   ` bullet style. If the heading is absent, add it directly below the intro paragraph, above the latest version section. Breaking changes start with `**BREAKING CHANGE**:`. The release workflow refuses to publish without a matching version section.
- **Dependencies:** If a batch changes `pyproject.toml` dependencies, regenerate the pinned file CI installs: `uv export --format requirements-txt --no-hashes > requirements.test`.
- **PR titles & issue linking:**
  - Use concise, changelog-friendly conventional PR titles (`fix(core): ...`, `feat(alembic): ...`); the final PR is `release: vX.Y.Z`.
  - Open every PR with T3 `pull_request_create` (never `gh pr create`). It has no milestone field, so follow with `gh pr edit <n> -R higamigu/flask-postgresql-audit --milestone X.Y.Z`.
  - Call `link_issue` for every issue taken on or filed, and put one `Closes #N` line per issue in PR bodies. Don't combine them as `Closes #1, #2`, because GitHub only links the first.
  - GitHub does not auto-close issues merged into a non-default branch, so the final release PR to `main` must list `Closes #N` for every milestone issue it delivers.
- **Dynamic reviewer selection (T3 `orchestrator_capabilities`):** At milestone kickoff, call `orchestrator_capabilities` once and filter to enabled providers (`canRunChildTask: true`).
  - Propose **3 distinct candidate reviewer models**, each with provider, model ID and effort/reasoning option. When 3+ enabled models exist, avoid offering the same model at different effort levels.
  - Mark **1 as recommended** based on the milestone type, and add an explicit **manual pick** option: any other available provider/model/option, or user-driven review without a delegate.
  - Wait for the user's pick before starting reviews. If a requested provider or model is unavailable in `orchestrator_capabilities`, report it and stop; never silently substitute another model.
  - **Patch (`vX.Y.Z`, `Z > 0` — bug fixes, docs, CI):** Recommend a fast, high-signal model at `medium`–`high` effort, alongside a cross-provider reviewer and a maximum-depth option.
  - **Minor (`vX.Y.0` — migrations, new behaviour, setup/autogenerate changes):** Recommend a strong reasoning model at `high` effort (preferring a different provider/family than `inheritedModel`), alongside a fast/balanced option and a maximum-depth option.
  - **Major (`vX.0.0` — breaking schema or API changes):** Recommend the highest-capability model at `high`/`xhigh` effort, alongside an independent cross-provider high-effort model and a balanced option.
- **Review loop & follow-up issues:**
  - Every PR review and re-check is a **new** `delegate_task` with `role: "review"` and `isolation: "worktree"` on the user-selected reviewer target. Never reuse or poll an old delegate.
  - Any commit pushed after an `APPROVE`, including CI-only fixes, needs a new re-check before merging.
  - Fix all `Blocking` findings and feasible `Non-blocking` findings on the same PR, push, and launch a new re-check until `APPROVE`.
  - If an `Out-of-scope` item is needed to deliver an issue in this batch (e.g. the test model a fix depends on), treat it as `Blocking`.
  - For each remaining `Out-of-scope` gap:
    1. Verify the claim against the code.
    2. Read the titles of the open issues in the current and next milestones, and run a broad keyword search (`gh issue list -R higamigu/flask-postgresql-audit --state open --search "<one or two keywords>"`). If an issue already covers the gap, comment there instead of filing a new one.
    3. Otherwise file it with `create_issue` and a label (`bug`, `enhancement`, `documentation`).
    4. Set the milestone with `gh issue edit`: the current milestone only if it's release-blocking, else the next fitting one.
    5. Call `link_issue`.

    Never silently drop a gap.
- **Contributor PRs:** If an open contributor PR already addresses a milestone issue (even if it targets `main` or another branch), always ask the user how to handle it before closing it, superseding it, integrating its changes manually, retargeting its base, or merging it into a batch branch. Never decide unilaterally. Present concrete options (for example: retarget the contributor PR to the batch branch and merge it there, fold the work into the batch PR and close the old PR, or leave it out) and wait for the user's decision.
- **Merge method & CI gates:**
  - Merge via `pull_request_merge` with `method: "rebase"` and `expectedHeadSha`. `main` requires linear history, so never squash or create merge commits.
  - **Never pass `auto: true`.** Auto-merge is disabled for this repository, and the ruleset requires no status checks, so nothing would gate it if auto-merge were ever enabled. You are the gate: merge manually, and never merge on failing or pending checks.
  - Every check run on the exact head SHA must be green. That's `Lint` and every `Test` matrix job, and each runs twice: once for `push` and once for `pull_request`.
  - Don't hardcode the job count; read it from `pull_request_read`.
  - CI runs only the default schema, so the local gate output in the PR body is the only evidence for the `audit` schema.
- **Final merge approval & handback:** Merging `release/vX.Y.Z` to `main` and tagging the release require explicit user approval after the release PR is green. Call `unwatch_pull_request` on any watched PR before handing back to the user.
- **Release & cleanup:** Never bump versions on the release branch. Bump, tag and push only from clean, synced `main` (step 7). Pushing the tag publishes to PyPI. That can't be undone, and a version number can never be reused on PyPI.

## Workflow

1. **Kick off milestone & pick reviewer.**
   - Check local state: `git status` must be clean (otherwise ask the user what to do with the changes), then `git switch main && git pull --ff-only && git fetch --prune`.
   - Inspect open issues, labels, and dependencies in the target milestone: `gh issue list -R higamigu/flask-postgresql-audit --milestone X.Y.Z --state open`. Read each issue body.
   - Inspect open PRs for existing contributor work touching milestone issues: `gh pr list -R higamigu/flask-postgresql-audit --state open`. Include how to handle each contributor PR in the kickoff question.
   - Classify the milestone type (patch, minor, or major).
   - Call `orchestrator_capabilities` once. Select 3 concrete candidate reviewer targets from enabled providers (`canRunChildTask: true`) and mark 1 as `(Recommended)` with a 1-line rationale tied to the milestone type.
   - Ask the user in **one** message:
     - which reviewer to use (explicitly allowing a manual pick);
     - every product trade-off already visible in the issue bodies, such as dropping a supported version, or an issue that suggests an API change in a patch milestone;
     - how to handle each open contributor PR touching milestone issues (retarget/merge into the batch branch, fold in and close, or leave out);
     - the proposed ordered batches.

     Start the CI/coverage batch first when it adds coverage that later batches rely on.
   - After the user answers: `git switch -c release/vX.Y.Z && git push -u origin release/vX.Y.Z`.
2. **Implement each batch test-first.**
   - Branch off updated `release/vX.Y.Z`. Use `gh issue develop <issue> --base release/vX.Y.Z` when tracking a single primary issue in GitHub's sidebar.
   - If an open contributor PR addresses a batch issue, apply the handling the user chose (for example, retarget its base to the batch branch and merge it there, or fold its changes into the batch PR and close it).
   - Call `link_issue` for each issue in the batch.
   - Follow `test-driven-development`: each issue gets a test that fails on the current code before the fix, and you watch it fail. See **Testing traps** below.
   - Split commits logically and run the local gates before every push:
     ```bash
     uv sync
     uv run pre-commit run --all-files          # ruff check, ruff format, ty
     docker run -d --rm --name pga-gate -e POSTGRES_PASSWORD=postgres \
       -e POSTGRES_DB=postgresql_audit_test -p 55432:5432 docker.io/library/postgres:18
     for schema in "" audit; do for drv in psycopg psycopg2; do
       POSTGRES_PORT=55432 POSTGRES_DB=postgresql_audit_test \
       SCHEMA_NAME=$schema POSTGRES_DRIVER=$drv uv run pytest tests -q
     done; done
     docker stop pga-gate
     ```
     - Always run all four combinations: default and `audit` schema, with psycopg 3 and with psycopg2. CI covers only the default schema.
     - Use the fully qualified image name: Podman refuses short names when it can't prompt.
     - `scripts/run_tox_matrix.py` runs the full tox matrix, but it needs every Python version from 3.11 to 3.15 installed, and pre-pulled `postgres:*` images on Podman. Leave the full matrix to CI otherwise.
   - When a batch touches `models.py`, `base.py`, `types.py`, `alembic/`, `templates/*.sql`, or `extensions/document_staging/model.py`, also run the same loop against the minimum supported PostgreSQL (`docker.io/library/postgres:14`).
3. **Open & watch the batch PR.**
   - Open the PR via `pull_request_create` with:
     - base `release/vX.Y.Z` and a concise conventional title;
     - labels (`bug` / `enhancement` / `documentation`);
     - a body with the change summary, the local gate output (all four combinations), and `Closes #N`.

     Then set the milestone with `gh pr edit`.
   - Call `watch_pull_request` on the PR (never poll with `sleep` or `gh pr checks --watch`).
4. **Run the review loop.**
   - Launch a new `delegate_task` (`role: "review"`, `isolation: "worktree"`) on the user-selected reviewer target containing:
     - **Context:** PR URL, `<head> -> <base>`, exact head SHA, linked issue numbers/URLs, and batch scope.
     - **Constraint:** Read-only review: do not edit files, commit, push, or merge.
     - **Review focus for this repo:**
       - activities must never lose `transaction_id` or the actor;
       - behaviour in both the default and a custom audit schema, with psycopg 3 and psycopg2;
       - upgrade path from the previous release: the generated migration applies and downgrades cleanly;
       - patch milestones add no migration or API change (see **Milestone scope**);
       - a `CHANGES.md` entry is present.
     - **Required output format:**
       1. `Verdict:` `APPROVE` or `REQUEST_CHANGES`
       2. `Blocking:` `[file:line]` + impact + concrete fix (or `None`)
       3. `Non-blocking:` feasible improvements for this PR (or `None`)
       4. `Out-of-scope:` follow-up issue title, rationale, suggested labels and future milestone (or `None`)
   - Fix all `Blocking` and feasible `Non-blocking` items in commits on the same PR; handle `Out-of-scope` items as in **Review loop & follow-up issues**.
   - Push fixes and launch a **new** `delegate_task` re-check until `APPROVE`.
5. **Merge batch & re-check milestone.**
   - Once review is `APPROVE` (on the current head) and every check run on the exact head SHA is green, rebase-merge via `pull_request_merge` (`method: "rebase"`, `expectedHeadSha`).
   - Sync local `release/vX.Y.Z` and delete the merged batch branch locally and remotely. Use `git branch -D`, because rebase-merge rewrites SHAs, and `git push origin --delete <branch>`.
   - **Re-check what is left before the next batch.** Issues merged into the release branch stay open, so compare the milestone's open issues with the `Closes #N` lines of the PRs into the release branch: `gh pr list -R higamigu/flask-postgresql-audit --base release/vX.Y.Z --state all --limit 100 --json number,state,body`. Issues closed by merged PRs are done; those in open PRs are in flight. Fold any review-filed or newly added milestone issues into the remaining batches.
6. **Prepare the final release PR.**
   - After every milestone issue is merged to `release/vX.Y.Z`, sync it and open `release/vX.Y.Z -> main` via `pull_request_create`. Title it `release: vX.Y.Z`; the body has milestone highlights, the `## Unreleased` changelog section, and `Closes #N` for every delivered milestone issue.
   - The release PR contains only reviewed commits, so it needs no new review. If any commit on it was not reviewed, review it first with step 4.
   - Call `link_issue` for any unlinked milestone issues.
   - Watch via `watch_pull_request` until every check run on the head SHA is green.
   - Call `unwatch_pull_request`, present the green PR and closing issue list, and ask the user for explicit approval to merge to `main` and publish `vX.Y.Z` to PyPI.
7. **Merge to `main` & cut the release.**
   - Only after explicit user approval: rebase-merge the release PR (`pull_request_merge` `method: "rebase"`, `expectedHeadSha`), then `git switch main && git pull --ff-only` and confirm `git status` is clean.
   - Bump on `main`. The release workflow fails unless the tag, `__version__`, and a `## X.Y.Z (date)` heading all agree:
     ```bash
     test "$(grep -c '^## Unreleased$' CHANGES.md)" = 1   # sed silently does nothing otherwise
     sed -i 's/^__version__ = ".*"$/__version__ = "X.Y.Z"/' flask_postgresql_audit/__init__.py
     sed -i "s/^## Unreleased$/## X.Y.Z ($(date -u +%F))/" CHANGES.md
     git diff                                              # exactly those two lines changed
     git commit -m "bump: release vX.Y.Z" -- flask_postgresql_audit/__init__.py CHANGES.md
     git push origin main
     ```
   - Wait until `Lint` and `Test` on the bump commit are green (`gh run list -R higamigu/flask-postgresql-audit --commit "$(git rev-parse HEAD)"`), then tag:
     ```bash
     git tag -a vX.Y.Z -m vX.Y.Z
     git push origin vX.Y.Z
     ```
   - Find the run with `gh run list -R higamigu/flask-postgresql-audit --workflow release.yml -L 1`. Follow it with `gh run watch <run-id> --exit-status` as a background command until it completes. The `Release` workflow runs: verify version → lint + tests → build → PyPI → GitHub release.
   - **If the run fails,** read the failed job's log first (`gh run view <run-id> --log-failed`).
   - **Failure before `Publish to PyPI` succeeds:** nothing is published.
     1. Delete the tag: `git push origin :refs/tags/vX.Y.Z && git tag -d vX.Y.Z`.
     2. Fix the problem on `main`. Version or changelog corrections may be pushed directly to `main`, like the bump commit. Code changes go through a reviewed PR.
     3. Wait for `Lint` and `Test` on the new `main` head, then re-tag it and push.
   - **Failure after `Publish to PyPI` succeeded:** the version is now permanent. Never delete or move the tag.
     - If the failure was transient, re-run it: `gh run rerun <run-id> --failed`.
     - If it would fail again, finish the GitHub release by hand from the run's `python-dist` artifact: `gh run download <run-id> -n python-dist -D dist`, `sha256sum` into `SHA256SUMS.txt`, then `gh release create vX.Y.Z --verify-tag --notes-file <notes>` or `gh release upload vX.Y.Z` (if the release already exists).
     - Tell the user what failed and what you did.
   - Verify the published artifacts:
     - `gh release view vX.Y.Z -R higamigu/flask-postgresql-audit` lists the wheel, the sdist and `SHA256SUMS.txt`;
     - `https://pypi.org/pypi/flask-postgresql-audit/X.Y.Z/json` lists the wheel and sdist.
8. **Clean up & close milestone.**
   - Confirm all milestone issues are closed (`gh issue list -R higamigu/flask-postgresql-audit --milestone X.Y.Z --state open` is empty), then close the milestone:
     ```bash
     gh api repos/higamigu/flask-postgresql-audit/milestones --jq '.[] | "\(.number) \(.title)"'
     gh api -X PATCH repos/higamigu/flask-postgresql-audit/milestones/<number> -f state=closed
     ```
   - Delete merged local and remote branches: batch branches and `release/vX.Y.Z`, using `git branch -D` and `git push origin --delete`. Remote branches are not auto-deleted on merge. Then `git fetch --prune`. Keep `main` and any unrelated unmerged branches, and sync `main`.
   - Report completion only after the milestone is closed and the PyPI and GitHub release artifacts are verified.

## Testing traps

- **The default test session hides attribution bugs.**
  - The autouse fixture runs every test inside one outer database transaction. The first flush inserts the `pga_transaction` row, and every later write finds it.
  - So a test for "activity lost its actor / `transaction_id` is NULL" must write through its own `Session(db.engine)`, `commit()` in a separate database transaction, then assert on `pga_activity.transaction_id`.
  - Rows committed this way are not rolled back by the fixture, so use unique values and delete them at the end of the test.
  - Objects created through fixtures (e.g. `article`) are not visible to that separate connection.
- **Migration changes need the upgrade path, not just a fresh install.** `tests/test_alembic_xid8.py::TestXID8LegacyMigrationGeneration` shows the pattern: put the database into the previous release's layout, autogenerate, upgrade, downgrade, upgrade.
- **No test model lives in a schema other than `public` or the audit schema.**
  - Add one when the fix depends on it.
  - `clear_migrations` in `tests/utils.py` only drops the `public` and `audit` schemas, so drop any extra schema yourself.

## Quick Reference

| Gate / step | Exact requirement |
|---|---|
| Base branch | `release/vX.Y.Z` from clean `main` (unless user asks for direct-to-`main`) |
| Patch milestone scope | Bug fixes only: no migration (incl. `templates/*.sql` and table definitions), no new/changed public API. Look for a fix that doesn't need one, else ask |
| Reviewer selection | Call `orchestrator_capabilities` → offer 3 models (1 recommended for milestone type) + manual pick, together with known product questions and the batch plan |
| Local lint | `uv run pre-commit run --all-files` |
| Local tests | PostgreSQL 18 container × {default, `audit`} schema × {psycopg, psycopg2}; add PostgreSQL 14 when touching models, types, `alembic/` or SQL templates |
| Schema changes | Must work with the previous release's code in either deploy order: `POSTGRES_PORT=... uv run python scripts/check_release_compat.py` |
| Changelog | One `-   ` bullet per issue under `## Unreleased` in every batch PR |
| Reviews | New `delegate_task` (`role: "review"`, `isolation: "worktree"`) per review and re-check; re-check after any post-approval push |
| Required CI | Every check run on the exact head SHA green. Ruleset enforces nothing; never `auto: true` |
| Milestone on PRs/issues | `gh pr edit` / `gh issue edit --milestone` (T3 tools have no milestone field) |
| Remaining work | Milestone open issues minus the `Closes #N` lines of PRs into `release/vX.Y.Z` (issues stay open until the release PR) |
| Contributor PRs | Always ask the user how to handle open contributor PRs touching milestone issues before closing, superseding, retargeting, or merging them into a batch branch |
| Release | After approval: merge, bump `__version__` + `CHANGES.md` on `main`, wait for CI, push annotated tag `vX.Y.Z` |
| Release assets | PyPI wheel + sdist; GitHub release with wheel, sdist, `SHA256SUMS.txt` |

## Common Mistakes / Red Flags

| Thought / shortcut | Correct behavior |
|---|---|
| "Hardcode one reviewer model or pick silently" | Call `orchestrator_capabilities`, propose 3 milestone-tailored models (1 recommended) + manual pick, and wait for user choice |
| "Requested model isn't in capabilities; I'll pick a close one" | Report unavailability to the user and wait — never substitute models unasked |
| "One PR per issue for 8 issues" | Batch 2–6 related issues; break down with logical conventional commits |
| "Contributor PR fixes a milestone issue; I'll close it or retarget it myself" | Always ask the user how to handle every open contributor PR before closing, superseding, retargeting, or merging it into a batch branch |
| "Batch 1 merged, the open issue list is my to-do list" | Issues stay open until the release PR; subtract PRs merged into `release/vX.Y.Z`, and fold in newly added issues |
| "Squash-merge is fine" | Rebase-and-merge only (`method: "rebase"`) |
| "I'll set `auto: true` so it merges when CI passes" | No checks are required, so it merges now. Wait for green and merge manually |
| "CI is still running, but the ruleset would block a bad merge" | The ruleset enforces no checks. Wait for every check run on the exact head SHA |
| "Reviewer approved; I only pushed a CI fix after" | Any post-approval push needs a new re-check |
| "The test passes, so the attribution fix works" | Check the test commits in its own `Session(db.engine)`; inside the shared fixture transaction it passes on the buggy code too |
| "CI is green, so the `audit` schema is fine" | CI runs only the default schema; run all four local combinations before every push |
| "The cleanest patch fix changes a SQL template" | That is a migration. Find a fix without one, or ask about moving the issue |
| "I'll add the changelog entries in the release PR" | Each batch PR adds its own `## Unreleased` bullets |
| "Reviewer's out-of-scope note, file it as-is" | Verify it and check for an existing issue first; comment there if it's a duplicate |
| "Release PR is green, I'll merge to `main` and tag now" | Call `unwatch_pull_request` and wait for explicit user approval first |
| "Put the version bump commit on `release/vX.Y.Z`" | Merge to `main` first, then bump and tag on clean `main` |
| "Release run failed; delete the tag and retry" | Only if it failed before `Publish to PyPI`. After that, re-run the job or finish the GitHub release by hand; never move the tag or reuse a version |
| "Tag pushed, PyPI step passed — done" | Wait for the whole `Release` run, verify PyPI and GitHub release assets, then close the milestone |

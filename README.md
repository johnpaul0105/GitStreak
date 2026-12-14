# GitStreak: intelligent GitHub auto-push automation

Every day at **11:30 PM Philippine time (Asia/Manila)**, GitStreak checks
whether you pushed to GitHub that day. If you did, it does nothing. If it can
show that you did not, it pushes one small, clearly labelled maintenance
commit to this repository. It runs on GitHub Actions, so your computer can
stay off.

GitStreak is built to **fail safe**. If it cannot reliably tell whether you
pushed, it does not commit, and it tells you why.

| Situation | Result |
| --- | --- |
| You pushed today | `SKIPPED - Personal push detected` |
| No push, and every repository the token can see was verified | `SUCCESS - Automated maintenance commit pushed` (verified on the remote) |
| No push found, but coverage is incomplete | `INCONCLUSIVE - No automatic push performed` (the run is marked failed so you get an e-mail) |
| GitHub API down, token invalid, network error | `FAILED - Activity could not be verified. No automatic push performed.` |
| Already done today | `SKIPPED - Daily automation already completed.` |
| Manual run with *dry run* ticked | Shows the decision and changes nothing |
| Scheduled run delayed past midnight | `SKIPPED`: GitStreak never backdates |

---

## 1. Architecture

```
GitHub Actions (cron 30 15 * * *  = 23:30 Asia/Manila)
        |
        v
src/main.py ── decision engine ──────────────────────────────────────────┐
   1. time_utils.resolve_target_day  -> which day? late run after midnight? │
   2. commit_manager.sync            -> fetch, fast-forward, clean tree     │
   3. commit_manager.automation_exists -> already done today? (idempotent)  │
   4. activity_checker.check         -> personal push today?                │
        ├─ Events API      GET /users/{u}/events        (proves pushes)    │
        └─ Repository scan GET /user/repos?sort=pushed                       │
                           GET /repos/{o}/{r}/activity  (proves absence)    │
   5. commit_manager.create_commit -> push -> verify (git ls-remote)        │
   6. step summary + run-log artifact <─────────────────────────────────────┘
```

| Module | Responsibility |
| --- | --- |
| `src/main.py` | CLI, decision engine, outcomes and exit codes, step summary and run log |
| `src/activity_checker.py` | Combines both activity sources and decides `push_detected` / `no_push_verified` / `no_push_best_effort` / `inconclusive` / `failed` |
| `src/github_service.py` | Standard-library REST client: retries with exponential backoff, rate limits, pagination, typed errors |
| `src/commit_manager.py` | Git sync, idempotency check, exclusive-create record file, commit, push without force, verification, rollback |
| `src/time_utils.py` | UTC to Asia/Manila conversion, day windows, late-run and midnight handling |
| `src/config.py` | Strict validation of `config.json` and environment variables |
| `src/logger.py` | Logging that scrubs tokens from every line |

**Changes from the suggested structure, and why**

* `src/time_utils.py` was added. Timezone and midnight logic is the easiest
  part to get wrong, so it is isolated where it can be tested.
* The tests were split further: `test_github_service.py`, `test_main.py` and
  `test_config.py` sit next to the three requested files.
* `requirements-dev.txt` holds pytest, so the daily workflow installs only
  `tzdata`.
* `.github/workflows/tests.yml` runs the tests on every push and PR, with
  read-only permissions.
* `logs/daily/` holds the committed daily records. `logs/runs/` holds the
  per-run logs, which are gitignored and uploaded as workflow artifacts.
* `docs/RELIABILITY.md` documents the monitoring limits in detail.

Only one runtime dependency exists (`tzdata`, which provides timezone data on
Windows). There are no servers, databases or paid services.

## 2. Security model

* **Two credentials, separated by purpose.**
  * `GITSTREAK_READ_TOKEN` is a fine-grained personal access token with
    **read-only** permissions. It is used only to read your activity and is
    never written to Git config.
  * Pushing uses the workflow's built-in `GITHUB_TOKEN`, limited to
    `contents: write` on **this repository only**.
* No token is ever stored in the code. Every log line passes through a
  redaction filter, and GitHub also masks secrets in Actions logs.
* The API client refuses to send the token to any host other than
  `api.github.com`, even if a pagination link points elsewhere.
* GitStreak never force-pushes and never overwrites a file (the record is
  created in exclusive mode). It commits only its own record file. It
  refuses to run when the branch has local unpushed commits or tracked
  changes.
* Private repository names are never written to commits, run logs or
  summaries. They appear as `<private repository>`.

## 3. Deploy to GitHub (step by step)

> Nothing in this project has been pushed anywhere yet. The steps below are
> for you to run.

### 3.1 Create the repository

1. On GitHub, click **New repository**, name it `GitStreak`, and choose
   **Private** (recommended). Do **not** add a README, .gitignore or license.
   * Private keeps your activity summaries out of public Actions logs.
   * In public repositories, GitHub disables scheduled workflows after 60
     days without repository activity.
2. From this folder, in PowerShell:

```powershell
git init -b main
git add .
git commit -m "feat: GitStreak phase 1"
git remote add origin https://github.com/<your-username>/GitStreak.git
git push -u origin main
```

### 3.2 Create the read token

GitHub → **Settings** → **Developer settings** → **Personal access tokens** →
**Fine-grained tokens** → **Generate new token**:

| Field | Value |
| --- | --- |
| Token name | `GitStreak read-only` |
| Expiration | Up to 1 year. Set a calendar reminder: an expired token makes runs `FAILED` |
| Resource owner | Your personal account |
| Repository access | **All repositories** |
| Repository permissions | **Contents: Read-only** (needed for the push log at `/repos/{owner}/{repo}/activity`). **Metadata: Read-only** is added automatically (needed for `/user/repos`) |
| Account permissions | **Events: Read-only** (needed for private events) |

Grant **no write permissions**. Copy the token.

To cover private repositories of an organization, choose that organization
as the resource owner of a token (the organization may need to approve it).
Otherwise those repositories are covered only by the Events API. See
`docs/RELIABILITY.md`.

### 3.3 Add the secret

In the GitStreak repository: **Settings** → **Secrets and variables** →
**Actions** → **New repository secret**
* Name: `GITSTREAK_READ_TOKEN`
* Value: the token

### 3.4 Check repository settings

* **Settings → Actions → General**: Actions must be allowed. The workflow
  asks for `contents: write` itself. If pushes fail with 403, set **Workflow
  permissions** to "Read and write permissions".
* **Branch protection**: if `main` requires pull requests or signed commits,
  the bot cannot push and runs will be `FAILED` (by design, GitStreak never
  bypasses protection). Either leave `main` unprotected in this dedicated
  repository, or allow `github-actions[bot]` to bypass.

### 3.5 Test with a dry run

**Actions** tab → **GitStreak Daily Auto-Push** → **Run workflow** → leave
**dry_run** ticked → **Run workflow**. Open the run and read the **summary**:
it shows the decision, the sources consulted and any coverage notes. The run
log JSON is attached as an artifact.

When that looks right, you can run it once with dry_run unticked, or wait
for 23:30. Scheduled runs are never dry runs.

## 4. Configuration (`config.json`)

| Key | Default | Meaning |
| --- | --- | --- |
| `timezone` | `Asia/Manila` | IANA timezone that defines "today" |
| `schedule.hour` / `minute` | `23` / `30` | Expected run time; **must match the cron** in the workflow |
| `schedule.early_tolerance_minutes` | `120` | A scheduled run this early still counts as today's run |
| `monitoring.policy` | `conservative` | `conservative` commits only after a verified negative; `best_effort` also trusts an empty Events API (see RELIABILITY.md) |
| `monitoring.repository_scan` | `true` | Enables the push-log scan that makes verified negatives possible |
| `monitoring.qualifying_activity_types` | push, force_push, branch_creation, pr_merge | What counts as "you pushed" in the push log |
| `monitoring.excluded_repositories` | `[]` | `owner/name` entries to ignore |
| `monitoring.bot_login_suffixes` | `["[bot]"]` | Actors treated as bots and ignored |
| `monitoring.max_*_pages` | 3 / 10 / 3 | Pagination limits (100 items per page) |
| `commit.branch` | `""` | Target branch; empty means the checked-out branch |
| `commit.record_directory` | `logs/daily` | Where daily record files go |
| `commit.message_template` | `chore: automated daily maintenance [{date}]` | Must contain `{date}` |
| `commit.author_*` / `committer_*` | `github-actions[bot]` | Commit identity (see "Contributions" below) |
| `retry.*` | 4 attempts, 2 s base, 60 s max | Backoff for network, 5xx and rate limits |
| `fail_on_inconclusive` | `true` | Exit code 2 on INCONCLUSIVE so GitHub e-mails you |

Unknown keys and invalid values are rejected before anything runs.

**If you change the time**, change both `schedule` in `config.json` and the
cron in `.github/workflows/daily-auto-push.yml`. The cron is in UTC:
Manila time minus 8 hours.

## 5. Contributions vs. pushes (important)

GitStreak detects **pushes**. Your profile's **contribution graph** has
different rules: commits must be on the default branch, the author e-mail must
be yours, and GitHub buckets contributions by **UTC** day, not Manila day. So:

* With the default bot author, the maintenance commit **does not** count as
  your contribution.
* To make it count, set `commit.author_email` to your GitHub noreply address
  (`ID+username@users.noreply.github.com`, found under Settings → Emails). The
  commit still says plainly that it is automated, and the committer stays the
  bot.
* A push between 00:00 and 07:59 Manila time counts toward the previous UTC
  day on the graph.

Details and options are in [docs/RELIABILITY.md](docs/RELIABILITY.md#6-git-push-activity-vs-profile-contributions).

## 6. Run locally

Python 3.10+ and Git are required.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

Copy `.env.example` to `.env` and put your read token in it (`.env` is
gitignored and only read for local runs). Then do a dry run against your
checkout:

```powershell
.\.venv\Scripts\python.exe -m src.main --repo . --dry-run
```

Leave out `--dry-run` only if you really want a local run to commit and push
with your own Git credentials.

## 7. Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Tests use a fake GitHub client and temporary local Git repositories, so they
never contact GitHub or push anywhere. They cover: a push today, no push,
inconclusive coverage, a push the previous day, multiple and duplicate pushes,
private repositories, bot activity, UTC to Manila conversion, the midnight
boundary, late scheduled runs, duplicate execution, API failure, rate limits,
an invalid token, dry runs, failed, rejected and concurrent pushes, push
verification, config validation and token redaction.

## 8. Troubleshooting

| Message | Fix |
| --- | --- |
| `GITSTREAK_READ_TOKEN is not set` | Add the repository secret (3.3) |
| `GitHub rejected the read token (401)` | The token expired or was revoked. Create a new one and update the secret |
| `Push log of <repo> not readable (token needs Contents: read-only)` | Add Contents: Read-only to the token, or exclude that repository |
| `Push failed (authentication)` | Workflow permissions (3.4) |
| `Push failed (protected_branch)` | Branch protection (3.4) |
| `Local branch ... has commits that are not on origin` | Only happens in local runs: push or reset your local commits first |
| `started N minutes late, after local midnight` | GitHub delayed the scheduled run. See RELIABILITY.md §4 for an optional backup cron |

## 9. Roadmap

Phase 1 (this) is core automation. Next phases: 2 webhooks and better
detection, 3 a web dashboard, 4 analytics, 5 notifications, 6 multi-account
support. The activity sources sit behind a small client interface, and the
outcome and report objects are plain JSON, so later phases can add sources,
notifiers or a dashboard without changing the decision engine.

## License

MIT, see [LICENSE](LICENSE).

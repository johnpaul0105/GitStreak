# GitStreak: intelligent GitHub auto-push automation

Every day at **11:30 PM Philippine time (Asia/Manila)**, GitStreak checks
whether you pushed to GitHub that day. If you did, it does nothing. If it can
show that you did not, it pushes one small, clearly labelled maintenance
commit to this repository. It runs on GitHub Actions, so your computer can
stay off.

GitStreak is built to **fail safe**. If it cannot reliably tell whether you
pushed, it does not commit, and it tells you why.

**v2 adds optional multi-repository mode** ([section 6](#6-multi-repository-mode-v2-optional)):
instead of committing to this repository, GitStreak makes one clearly
bot-authored maintenance update per day in one repository from an explicit
allowlist. It is off by default; without it, GitStreak behaves exactly like
Phase 1.

| Situation | Result |
| --- | --- |
| You pushed today | `SKIPPED - Personal push detected` |
| No push, and every repository the token can see was verified | `SUCCESS - Automated maintenance commit pushed` (verified on the remote) |
| No push found, but coverage is incomplete | `INCONCLUSIVE - No automatic push performed` (the run is marked failed so you get an e-mail) |
| GitHub API down, token invalid, network error | `FAILED - Activity could not be verified. No automatic push performed.` |
| Already done today | `SKIPPED - Daily automation already completed.` |
| Manual run with *dry run* ticked | Shows the decision and changes nothing |
| Scheduled run delayed past midnight | `SKIPPED`: GitStreak never backdates |
| Multi-repo write sent but its outcome is unknown | `UNCERTAIN` (exit code 3): the next run reconciles the same target |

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
| `src/multi_repo.py` | v2: target eligibility, selection, controller-state reservation, recovery |
| `src/email_notifier.py` | v2.1: optional e-mail notifications (smtplib over TLS), run as a separate workflow step |
| `src/target_writer.py` | v2: Contents API writes (no clone), maintenance file and README block builders |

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
  * In multi-repository mode only, `GITSTREAK_WRITE_TOKEN` gives write access
    to the allowlisted targets. It goes only to target API calls and never
    into Git config, URLs, files or logs.
* Only the "Run GitStreak" step receives secrets. The daily workflow has no
  `pull_request` trigger, and the test workflow receives no secrets.
* No token is ever stored in the code. Every log line passes through a
  redaction filter, and GitHub also masks secrets in Actions logs.
* The API client refuses to send a token to any host other than
  `api.github.com`, or over plain HTTP. Redirects and pagination links are
  checked before they are followed. Python's built-in redirect handling,
  which would forward the token, is switched off.
* GitStreak never force-pushes and never overwrites a file (the record is
  created in exclusive mode). It commits only its own record file. It
  refuses to run when the branch has local unpushed commits or tracked
  changes.
* Private repository names are never written to commits, run logs or
  summaries. They appear as `<private repository>`.

## 3. Deploy to GitHub (step by step)

> These are the steps for a first deployment. If your GitStreak repository
> already exists, skip 3.1 and push the update instead.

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
| `monitoring.qualifying_activity_types` | push, force_push | What counts as "you pushed" in the push log. `branch_creation` (pushing a brand-new branch) and `pr_merge` (merging in the web UI) are opt-in; see RELIABILITY.md §2 |
| `monitoring.excluded_repositories` | `[]` | `owner/name` entries to ignore |
| `monitoring.bot_login_suffixes` | `["[bot]"]` | Actors treated as bots and ignored |
| `monitoring.max_*_pages` | 3 / 10 / 3 | Pagination limits (100 items per page) |
| `commit.branch` | `""` | Target branch; empty means the checked-out branch |
| `commit.record_directory` | `logs/daily` | Where daily record files go |
| `commit.message_template` | `chore: automated daily maintenance [{date}]` | Must contain `{date}` |
| `commit.author_*` / `committer_*` | `github-actions[bot]` | Commit identity (see "Contributions" below) |
| `retry.*` | 4 attempts, 2 s base, 60 s max | Backoff for network, 5xx and rate limits |
| `fail_on_inconclusive` | `true` | Exit code 2 on INCONCLUSIVE so GitHub e-mails you |
| `multi_repository.*` | disabled | v2 multi-repository mode, see section 6 |
| `email_notifications.*` | disabled | v2.1 e-mail notifications, see section 7 |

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

## 6. Multi-repository mode (v2, optional)

### What it does

At 23:30 Manila time, if no personal push is found **and** every repository
the read token can see was verified, GitStreak picks **one** repository from
your allowlist and makes **one** small update there:

* `maintenance_file` (default): writes `.gitstreak/maintenance.json` with the
  date, the activity-check status, the checks actually performed, the bot
  identity and the day's operation ID.
* `readme`: replaces only the text between `<!-- GITSTREAK:START -->` and
  `<!-- GITSTREAK:END -->` in an existing `README.md`. Everything else,
  including line endings, stays byte-identical. Missing, duplicated or
  reversed markers make the run fail without writing.

The commit message is `chore: automated repository maintenance [YYYY-MM-DD]`,
and the author and committer are `github-actions[bot]`. GitStreak never
touches source code, never creates empty commits, never backdates, never
force-pushes and never bypasses branch protection. Targets are changed
through the GitHub API, so no target code, hooks or submodules run on the
runner.

**Safety rules**
* Only repositories you list are ever written. Forks, archived repositories,
  protected branches and repositories owned by someone else (unless the owner
  is in `allowed_owners`) are skipped.
* At most one target per Manila calendar day. Before writing, GitStreak
  records a reservation in this repository (`.gitstreak/controller-state.json`).
  Reruns finish that reservation and never pick a second target.
* Activity and the local date are checked again right before the write.
* A best-effort or inconclusive check never leads to a cross-repository write.

### Sample configuration

```json
"multi_repository": {
  "enabled": true,
  "selection": "round_robin",
  "update_method": "maintenance_file",
  "write_token_type": "fine_grained_pat",
  "allowed_owners": [],
  "targets": [
    "your-username/notes",
    { "repository": "your-username/website", "branch": "maintenance", "alias": "site" },
    { "repository": "your-username/docs", "update_method": "readme" }
  ]
}
```

* `selection`: `round_robin` (default, in list order), `random` (fixed for a
  given day) or `least_recently_maintained`.
* `branch`: leave it out to use the repository's default branch.
* `alias`: the name used in state, logs and summaries. The default is a
  hash-based `t-xxxxxxxxxx`. Private repository names never appear there.
* Listing a repository here is how it opts in. Nothing is added automatically.
  The monitoring scope (everything the read token sees) is separate from this
  write allowlist.

### Setup

1. **Create the write token.** GitHub → Settings → Developer settings →
   Fine-grained tokens → Generate new token:
   * Repository access: **Only select repositories**. Pick exactly your
     targets.
   * Repository permissions: **Contents: Read and write**. Metadata: Read is
     added automatically. Grant nothing else.
2. **Add it as the secret** `GITSTREAK_WRITE_TOKEN` (Settings → Secrets and
   variables → Actions → New repository secret). Never reuse the read token.
3. **For README mode**, add these two lines to each target README yourself,
   on their own lines:
   ```
   <!-- GITSTREAK:START -->
   <!-- GITSTREAK:END -->
   ```
4. **Edit `config.json`**: set `"enabled": true`, list your targets, then
   commit and push.
5. **Dry run**: Actions → GitStreak Daily Auto-Push → Run workflow, with
   **dry_run** ticked. The run summary shows every target with its eligible
   or not and why, the proposed target, the only file that would change, and
   the operation ID. Nothing is written anywhere.
6. **Opt in to real writes**: Settings → Secrets and variables → Actions →
   **Variables** tab → New repository variable
   `GITSTREAK_ENABLE_CROSS_REPO_WRITES` = `true`. Until this variable is
   `true`, multi-repository runs, including scheduled ones, stay dry runs.

**Optional: GitHub App instead of a PAT.** With a personal token, GitHub
shows *your account* as the pusher in the target's activity log. The commit
author is still the bot, so it gives you no contribution credit. A GitHub App
token makes the push fully bot-attributed. Install an App that has Contents:
Read and write on the targets, set `"write_token_type":
"github_app_installation"`, and add this before the "Run GitStreak" step:

```yaml
      - name: Mint target token
        id: app
        uses: actions/create-github-app-token@v3
        with:
          client-id: ${{ vars.GITSTREAK_APP_CLIENT_ID }}
          private-key: ${{ secrets.GITSTREAK_APP_PRIVATE_KEY }}
          owner: your-username
          repositories: notes,website,docs
```

Then change that step's `GITSTREAK_WRITE_TOKEN` line to
`${{ steps.app.outputs.token }}`.

### Disable or roll back

* **Stop cross-repository writes immediately**: set the variable
  `GITSTREAK_ENABLE_CROSS_REPO_WRITES` to `false`, or delete it. No code
  change is needed.
* **Return to Phase 1 behaviour**: set `"enabled": false`.
* **Stop everything**: Actions → GitStreak Daily Auto-Push → `...` → Disable
  workflow. Revoke the tokens if you no longer need them.
* **Undo a maintenance update** in a target: revert that commit on GitHub or
  locally (`git revert <sha>`), or delete `.gitstreak/maintenance.json`. The
  controller state can stay as it is.

### Working locally on bot-updated repositories

The bot adds commits to this repository (state) and to the targets. Before
working in a clone, update it without creating merge commits:

```powershell
git pull --ff-only
```

If Git refuses, you have local commits. Run `git log --oneline origin/main..`
to see them, then rebase (`git pull --rebase`) or push them first.

### Limitations

* Monitoring is scoped to what the read token can see. GitStreak never claims
  account-wide certainty (see RELIABILITY.md).
* A small race remains. You might push in the seconds between the final
  recheck and the write, and the Events API can be hours late.
* Writes to a target and to this repository are not atomic. If the outcome
  of a target write cannot be established, the run ends `UNCERTAIN`, and the
  next run reconciles the **same** target.
* If this repository is public, `config.json` shows your target names. Keep
  the controller private if any target is private.
* `[skip ci]` is added to the commit body (set `skip_ci` to `false` to
  remove it) so the update doesn't trigger the target's workflows.

## 7. E-mail notifications (v2.1, optional)

GitStreak can e-mail you when a maintenance update is **verified on the
target branch**. Optionally it can also e-mail you when a run fails. It uses
Python's standard library (`smtplib` over TLS on port 465) and Gmail. Nothing
else is installed.

| Situation | E-mail |
| --- | --- |
| Update pushed and verified (single-repo or multi-repo) | Success (if `notify_on_success`, default on) |
| An earlier run's update recovered and recorded | Success, marked *recovered*, with no commit SHA (none is invented) |
| Target verified, but recording it in this repo failed | Warning, clearly **not** a full success (if `notify_on_failure`) |
| FAILED / INCONCLUSIVE / UNCERTAIN | Failure notice (if `notify_on_failure`, default off) |
| Dry run, personal push, already done today | Never |

A success e-mail contains:
* the date and time in Asia/Manila
* the repository, branch and updated file
* the number of personal pushes detected
* the selection strategy (multi-repo mode)
* the verified commit SHA and a link to it
* the operation ID
* a link to the workflow run
* a note that the commit is bot-authored

Private target names, branches and commit links are replaced with the alias
unless you set `include_private_details` to `true`. That setting affects only
the e-mail; run logs and artifacts never contain them.

### 1. Create a Gmail app password

Use a **dedicated sender account**, for example a new Gmail address used only
for notifications. GitStreak refuses anything that is not a 16-letter app
password, so a normal Gmail password won't work.

1. Sign in to the sender account and open **Google Account → Security**.
2. Turn on **2-Step Verification**. App passwords require it.
3. Open **App passwords** (search for it at the top of the Google Account
   page). Create one named `GitStreak` and copy the 16 letters. Spaces don't
   matter.

### 2. Add three GitHub secrets

In this repository: Settings → Secrets and variables → Actions → New
repository secret.

| Secret | Value |
| --- | --- |
| `GITSTREAK_EMAIL_FROM` | the sender Gmail address |
| `GITSTREAK_EMAIL_TO` | where to send; up to 10 addresses separated by commas |
| `GITSTREAK_EMAIL_APP_PASSWORD` | the 16-letter app password |

The secrets go only to the two notification steps in the workflow. The
GitStreak step, which holds the GitHub tokens, never sees them, and target
repositories never see them.

### 3. Turn it on in `config.json`

```json
"email_notifications": {
  "enabled": true,
  "notify_on_success": true,
  "notify_on_failure": false,
  "smtp_host": "smtp.gmail.com",
  "smtp_port": 465,
  "timeout_seconds": 20,
  "include_private_details": false
}
```

Commit and push the change.

### 4. Send a test e-mail

Actions → GitStreak Daily Auto-Push → Run workflow → tick
**send_test_email** → Run workflow. That run sends one message labelled
`[GitStreak TEST]` and does nothing else: no activity check, no commits, no
pushes. Test mode works even before `enabled` is `true`. Ordinary dry runs
never send e-mail.

To send a test e-mail locally (PowerShell, from the repository folder, with
the three values in `.env`):

```powershell
.\.venv\Scripts\python.exe -m src.email_notifier --test
```

### How duplicates are avoided

* A success e-mail is sent only by the run that recorded the verified update:
  * Single-repo mode: the run that pushed and verified the daily record.
  * Multi-repo mode: the run whose `completed` controller commit landed.
* Reruns find the day already completed and send nothing. No extra commits
  are made to track e-mails, and the state files are unchanged.
* Each message is submitted at most once. If the connection drops while the
  message is being handed over, the status is `uncertain` and the message is
  **not** resent.
* SMTP cannot guarantee exactly-once delivery. "Accepted by the server" does
  not prove that the message reached an inbox.
* If `notify_on_failure` is on, a bookkeeping warning may be followed by a
  *recovered* e-mail the next day. These are two different messages about the
  same operation.

Mail problems never undo commits or change GitStreak's result. The
notification step always exits successfully and writes its own status
(`sent`, `skipped`, `not_configured`, `failed` or `uncertain`) to the run
summary, without addresses or passwords.

## 8. Run locally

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

## 9. Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Tests use a fake GitHub client and temporary local Git repositories, so they
never contact GitHub or push anywhere. They cover: a push today, no push,
inconclusive coverage, a push the previous day, multiple and duplicate pushes,
private repositories, bot activity, UTC to Manila conversion, the midnight
boundary, late scheduled runs, duplicate execution, API failure, rate limits,
an invalid token, dry runs, failed, rejected and concurrent pushes, push
verification, config validation and token redaction. v2 adds: rotation,
allowlist and eligibility, default and protected branches, missing write
token, opt-in, global duplicate prevention, a crash between the target write
and the controller update, competing runs, midnight, README marker safety,
privacy, ambiguous writes, malformed API data, redirect safety and push
de-duplication.

## 10. Troubleshooting

| Message | Fix |
| --- | --- |
| `GITSTREAK_READ_TOKEN is not set` | Add the repository secret (3.3) |
| `GitHub rejected the read token (401)` | The token expired or was revoked. Create a new one and update the secret |
| `Push log of <repo> not readable (token needs Contents: read-only)` | Add Contents: Read-only to the token, or exclude that repository |
| `Push failed (authentication)` | Workflow permissions (3.4) |
| `Push failed (protected_branch)` | Branch protection (3.4) |
| `Local branch ... has commits that are not on origin` | Only happens in local runs: push or reset your local commits first |
| `started N minutes late, after local midnight` | GitHub delayed the scheduled run. See RELIABILITY.md §4 for an optional backup cron |
| `Cross-repository writes are not opted in` | Set the `GITSTREAK_ENABLE_CROSS_REPO_WRITES` variable to `true` (6, step 6) |
| `GITSTREAK_WRITE_TOKEN is not set` / `does not look like a ...` | Add the write secret, or fix `write_token_type` |
| `No eligible target repository` | Read the targets table in the run summary: fork, archived, protected, not accessible or third-party |
| `UNCERTAIN - Write outcome unknown` | Just rerun later. It reconciles the same target and never writes twice |
| `Today's reserved target is no longer in the allowlist` | Put it back, or wait until tomorrow |
| `E-mail notification: not_configured - missing secret(s)` | Add the three `GITSTREAK_EMAIL_*` secrets (section 7) |
| `... must be a 16-letter Google app password` | Create an app password; normal Gmail passwords are refused |
| `E-mail notification: failed - SMTP login rejected` | Wrong or revoked app password, or 2-Step Verification was turned off |
| `E-mail notification: uncertain` | The connection dropped mid-send. Check your inbox; GitStreak never resends |
| `E-mail notification: skipped - e-mail notifications are disabled` | Set `email_notifications.enabled` to `true` |
| No e-mail but status `sent` | Check spam and filters; the server accepted the message |

## 11. Roadmap

Phase 1 is core automation. v2 adds multi-repository mode and
reliability fixes; v2.1 (this) adds optional e-mail notifications. Next phases: 2 webhooks and better
detection, 3 a web dashboard, 4 analytics, 5 notifications, 6 multi-account
support. The activity sources sit behind a small client interface, and the
outcome and report objects are plain JSON, so later phases can add sources,
notifiers or a dashboard without changing the decision engine.

## License

MIT, see [LICENSE](LICENSE).

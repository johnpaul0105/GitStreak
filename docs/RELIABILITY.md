# Reliability, monitoring limits and design notes

This page explains what GitStreak can and cannot know about your pushes, and
why it behaves conservatively. Facts about GitHub were checked against the
official documentation in December 2026; links are at the end.

## 1. Why the Events API alone is not enough

GitStreak's first source is `GET /users/{username}/events`. GitHub documents
three limits that matter here:

| Limit | Effect on GitStreak |
| --- | --- |
| "This API is not built to serve real-time use cases"; event latency is **30 seconds to 6 hours** depending on the time of day | A push made at 6 PM may not be visible at 11:30 PM. An empty result does **not** prove you did not push. |
| At most **300 events**, only from the **last 30 days** | Very busy accounts can push today's push events out of the window. |
| Private events appear only when the token belongs to you and has the **Events: read** account permission | Without it, private pushes are invisible. |

Since October 2025 the `PushEvent` payload only carries `repository_id`,
`push_id`, `ref`, `head` and `before`. There is no commit list, and GitStreak
does not need one: it uses the event's `created_at`, which is the time of the
push. It never uses commit author or committer dates, which can be days older
than the push (rebases, cherry-picks, `git commit --date`).

**Conclusion:** the Events API can prove that a push happened. It cannot prove
that no push happened. An implementation that uses only the Events API cannot
guarantee account-wide detection. This applies most to recent pushes and to
repositories the token cannot see.

## 2. The repository scan (what makes a "verified" negative possible)

The second source covers every repository the read token can see:

1. `GET /user/repos?sort=pushed&direction=desc` lists your repositories, most
   recently pushed first. GitStreak stops at the first repository whose
   `pushed_at` is before the start of today (local time). Those repositories
   cannot contain a push from today.
2. For each repository pushed today, `GET /repos/{owner}/{repo}/activity`
   (the repository's push log) is filtered to **your login** and to today's
   window. Pushes by bots and other people are ignored.

If both steps complete without errors and find nothing, then no push by you
reached any repository the token can see today. That is the
`no_push_verified` status, and the only negative that the default
**conservative** policy acts on.

### What counts as a push (qualifying activity)

By default only `push` and `force_push` entries in a repository's push log
count. Two other types are opt-in through
`monitoring.qualifying_activity_types`:

* `branch_creation`: pushing a brand-new branch is logged as a branch
  creation rather than a push. With the default setting, a day on which you
  only created new branches counts as "no push" in the push log. The Events
  API may still report it as a PushEvent, and PushEvents are always counted.
* `pr_merge`: merging a pull request in the web UI is not a git push by you,
  so it is not counted by default.

GitStreak fails closed on data it cannot read. Malformed timestamps, events
without an actor or payload, repository entries without `pushed_at`, and a
repository listing that is not sorted by push time all give `FAILED`, never
"no push".

Pushes are de-duplicated by (repository, ref, head SHA) across the two
sources. The same SHA pushed to two branches counts as two pushes, and
distinct pushes seen by one source are never merged.

### Coverage gaps that remain (always reported in the run summary)

* Repositories the token cannot read. These include other owners' private
  repositories, organizations that have not approved your fine-grained token,
  and repositories created after the token, if you picked "Only select
  repositories". These are covered only by the Events API, with its delay.
* A repository pushed today whose push log returns 403/404. That repository's
  result is unknown, so the run is `INCONCLUSIVE`.
* Pushes made with *your* credentials by scripts or CI look exactly like
  manual pushes. GitStreak counts them as personal pushes, which errs on the
  side of not committing.
* Pushes to forks and to repositories you are not affiliated with appear only
  in the Events API.

## 3. Monitoring policies

| Policy | Negative decision allowed when | Risk |
| --- | --- | --- |
| `conservative` (default) | The repository scan completed with no gaps **and** the Events API showed no push | A coverage gap makes the run `INCONCLUSIVE`, so no maintenance commit that day. You get a failed-run e-mail (exit code 2) so you can push by hand. |
| `best_effort` | The Events API answered with no push, even if the repository scan is disabled or has gaps | A push made in the last ~6 hours, or to an unscanned repository, can be missed. GitStreak then adds a maintenance commit on a day you did push. That is harmless but redundant. |

An inconclusive result is never silently treated as "zero pushes".
API errors (network, 5xx after retries, rate limit, invalid token) always give
`FAILED` unless the other source already proved a push.

## 4. Scheduling, delays and midnight

* The cron `30 15 * * *` is 23:30 in Asia/Manila. Manila is UTC+8 all year,
  with no daylight saving time.
* GitHub warns that scheduled runs can be **delayed** during high load and
  that some queued jobs **may be dropped**. GitStreak handles both:
  * A run that starts late but before local midnight works normally.
  * A run that starts after local midnight belongs to the previous day,
    whose window has closed. It stops with `SKIPPED` and never creates a
    backdated or wrong-day commit.
  * Just before committing, GitStreak checks the local date again. If midnight
    passed during the run, it stops without committing.
* Optional hardening, not enabled by default: add a second cron line such as
  `45 15 * * *` (23:45). The runs are idempotent, so the second run does
  nothing when the first one already acted. It only matters when the first
  run was dropped.
* GitHub's docs now also describe an optional IANA `timezone` for schedules.
  GitStreak keeps the plain UTC cron because it works everywhere, and Manila
  has no DST.

## 5. Idempotency and concurrency

* The workflow `concurrency` group lets only one GitStreak job run at a time.
* Before doing anything, the run fetches the remote branch. It skips if today's
  record file (`logs/daily/YYYY/YYYY-MM-DD.json`) or a commit with today's
  message is already there. The check uses the remote branch, so it works
  from a fresh checkout.
* If someone pushes to the branch during the run, the push is rejected as
  non-fast-forward. GitStreak then undoes its local commit, re-syncs,
  re-checks idempotency and tries once more. It never force-pushes.

## 6. Git push activity vs. profile contributions

These are different things:

| | Git push (what GitStreak detects) | Contribution on your profile graph |
| --- | --- | --- |
| What counts | Any push you make to any branch of any repository | Commits on the **default branch** (or `gh-pages`) of a non-fork repository, plus issues, PRs, reviews, etc. |
| Whose | Your login is the pusher (actor) | The commit **author e-mail** must be linked to your account (or be your GitHub noreply address) |
| Which day | GitStreak uses the calendar day in `timezone` (Asia/Manila) | GitHub timestamps contributions in **UTC**, not your local time |
| Private repos | Detected if the token can read them | Shown only as anonymous counts, and only if "Private contributions" is enabled on your profile |
| Delay | Push log: near real time. Events API: 30s to 6h | Up to 24 hours to appear |

What follows from this:

* GitStreak's default commit author is `github-actions[bot]`, so the
  maintenance commit **does not** add a contribution to your profile. It is
  honest bot activity. If you want it to count, set `commit.author_email` to
  your own GitHub noreply address (Settings → Emails). The commit message,
  body and record still say plainly that it is automated, and the committer
  stays `github-actions[bot]`.
* Manila is UTC+8, so a push between 00:00 and 07:59 Manila time lands on the
  previous UTC day of the graph. If your goal is the graph rather than your
  local day, set `"timezone": "UTC"`, change the schedule to 23:30 UTC
  (`"hour": 23, "minute": 30`) and change the cron to `30 23 * * *`, which is
  07:30 Manila time.

## 7. Recommended future architecture (Phase 2): webhooks

Polling cannot beat the Events API delay for repositories outside the token's
reach. For near-complete, real-time coverage of authorized repositories:

1. Create a **GitHub App** with read-only Metadata permission, subscribed to
   the `push` event, and install it on the accounts and organizations you
   push to. Organizations approve the App once, which fixes the
   fine-grained-token organization gap.
2. Receive webhooks in a small serverless function (for example Cloudflare
   Workers or AWS Lambda). Verify the `X-Hub-Signature-256` HMAC and record
   `{date, repo_id, pusher, timestamp}` whenever `pusher.name` is you.
3. Have the 23:30 job read that store first. A webhook record proves a push
   instantly. The current repository scan stays as a fallback for repositories
   where the App is not installed.

This needs a server or serverless endpoint, so it is out of scope for Phase 1.

## 8. Multi-repository mode: guarantees and limits

* **Scope, not certainty.** A cross-repository write needs a *verified*
  negative: the complete push-log scan of every repository the read token
  sees, plus an empty Events API. `best_effort` and inconclusive results
  never write. That is still not account-wide certainty (see §2).
* **Unavoidable race.** Activity and the local date are rechecked right
  before the write, but you could push in the seconds in between, and the
  Events API can lag by hours. The worst case is one redundant bot commit on
  a day you did push.
* **Reservation before write.** The controller repository records
  `{date, target alias, operation ID, status}` first, with a fast-forward-only
  push that acts as compare-and-swap. A competing run that loses the race
  adopts the winner's reservation. Manual dry runs never write state.
* **Compare-and-swap on the target.** The Contents API `PUT` carries the blob
  SHA read just before. GitHub documents 409 (conflict) and 422 (validation)
  failures. GitStreak re-reads once on 409/422 and otherwise fails without a
  fallback target.
* **Ambiguous outcomes.** Writes are never retried automatically. On a
  timeout, network error or 5xx, GitStreak reads the target file back. If the
  day's operation ID is there, the write landed. If not, the run is
  `UNCERTAIN`, the reservation is kept, and the next run reconciles the
  **same** target.
* **Verification.** Success needs the compare API to show the commit on the
  branch (`ahead` or `identical`, with `behind_by` 0) and the commit to touch
  exactly the one allowed file. Only then are completion and rotation
  recorded.
* **Not atomic.** The target write and the controller update are separate
  operations. A crash between them leaves `reserved`, and the next run finds
  the operation ID on the target and records completion without writing
  again.
* **Privacy.** State, summaries and run logs use aliases for private
  targets. `config.json` itself lists target names, so keep the controller
  repository private if any target is private. Public repositories expose
  Actions logs and artifacts to anyone who can read the repository.
* **Attribution.** Commits are authored and committed as
  `github-actions[bot]` and give no personal contribution credit. With a
  personal access token, GitHub still records your account as the pusher in
  the target's push log. A GitHub App installation token avoids that.

## 9. E-mail notifications

* Mail is driven by the structured result, never by exit codes or log text.
  A success e-mail needs both outcome `SUCCESS` and verified-update facts
  from the run that recorded the update.
* Duplicate suppression reuses the existing idempotency, without new state or
  commits. Only one run can create a day's single-repo record or land a
  multi-repo `completed` commit, so only that run sends the success e-mail.
* Delivery is at most once per run. A failure during submission is
  `uncertain` and not retried. SMTP cannot guarantee exactly-once delivery,
  and acceptance by the server does not prove inbox delivery.
* The e-mail secrets go only to the notifier steps. The hand-off file lives in
  `$RUNNER_TEMP` and is never uploaded, and it already applies the privacy
  redaction.

## Sources

* REST API, activity events: https://docs.github.com/en/rest/activity/events
* Event types and the PushEvent payload: https://docs.github.com/en/rest/using-the-rest-api/github-event-types
* Repository activities and user repositories: https://docs.github.com/en/rest/repos/repos
* Fine-grained token permissions: https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens
* Contributions on your profile (UTC): https://docs.github.com/en/account-and-profile/concepts/contributions-on-your-profile
* Why contributions don't show up: https://docs.github.com/en/account-and-profile/setting-up-and-managing-your-github-profile/managing-contribution-settings-on-your-profile/why-are-my-contributions-not-showing-up-on-my-profile
* Create or update file contents: https://docs.github.com/en/rest/repos/contents#create-or-update-file-contents
* Compare two commits: https://docs.github.com/en/rest/commits/commits#compare-two-commits
* Get a branch (`protected`): https://docs.github.com/en/rest/branches/branches#get-a-branch
* Redirects: https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api
* Schedule trigger: https://docs.github.com/en/actions/writing-workflows/choosing-when-your-workflow-runs/events-that-trigger-workflows#schedule

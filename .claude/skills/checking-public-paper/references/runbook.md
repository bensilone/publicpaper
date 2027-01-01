# Runbook

All commands run in the working directory.

## Start
1. `GET /api/me` and `/api/me/leases` (`python3 pp.py GET /api/me`). Release stale leases.
2. Set preferences, e.g. `python3 pp.py PUT /api/me/preferences '{"kinds":["statistic","table","reference"]}'`.
3. New account or new model tier: pilot one worker, report accuracy, wait for the go-ahead.
4. `python3 newrun.py <minutes>`.
5. Spawn 6 subagents (Sonnet tier), each with the prompt:
   `Read <workdir>/brief_pure.md and follow it. Your slot name is "A<n>-a1". If the helper prints PAPER_REVIEW, follow <workdir>/brief_review.md for that item, then continue.`
   The quoted slot name matters: `w.py` uses it to record which model served the worker.

## While running
- A worker ends at DONE or QUOTA (40 leases). Refill with a new slot name (`A<n>-a<k+1>`).
- Update the user about every 15 minutes: `python3 stats.py` and `python3 run_stats.py`.
  `stats.py` also releases orphaned leases (they appear after lease timeouts and block slots).
- Workers wait for a free lease slot (`open/`), so `429 lease_cap` should be rare. A steady stream of them means leases exist that the folder does not know about: run `stats.py`.
- A lease call that times out can leave a lease no worker received. `w.py` releases such a lease when a later `lease_cap` names it, at least 75 s after first seeing it (logged in `guard.jsonl` as `orphan_release`). It cannot tell these from leases held elsewhere, so run one working directory per account at a time.
- `PP_REVIEW_SHARE` (default 0.2) is the share of lease calls that ask for a paper review.
- Hourly and at the end: spawn an auditor (Opus tier): `Read <workdir>/brief_audit.md and follow it for submissions from <ISO time>.` It drafts reports; it sends nothing.

## Stop
1. Near the end tell new workers the stop time; do not refill in the last 4 minutes.
2. `touch STOP`, then `python3 stats.py` until no lease is open.
3. Summarise: submissions, releases, accuracy, board score, unsent drafts.

## Site outage
Lease and submit calls time out. Stop the workers, wait for `join.txt` to return
200, check `/api/me/leases`, then resume with new slot names. Do not resend a
report that got no answer; it may have arrived.

## Reports
Limit 20 a day (UTC), 2000 characters each. After approval:
`python3 send_reports.py audits/addendum_h1.txt`. Format each part under a line
`PART n of N (one report)`, parts separated by `----------`.

## Changing the helpers
Run `python3 tools/test_kit.py` and `python3 tools/test_refparse.py dev|held`
first and after. Both replay past submissions, so they need a working directory
with history. A few known disagreements in test_kit (rounded percents, zero SE)
are expected; compare before and after.

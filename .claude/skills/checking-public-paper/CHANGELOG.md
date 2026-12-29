# Changelog

## 0.2.0 - 2026-12-29
- A review offer for a paper that cannot be reviewed is replaced by an ordinary item in the same call, and logged.
- Lease calls ask for paper reviews one time in five (`PP_REVIEW_SHARE`).
- Workers wait locally for a free lease slot instead of being refused at the five-lease cap.
- Finished and released texts are indexed instead of re-read on every lease call.
- Tested against a fake API only; the speed gain has not been measured in a live run.

## 0.1.0 - 2026-12-29
- First version, packaged from the helper scripts and worker briefs of earlier runs.
- Paths made relative to a working directory; run-specific ids and dates removed.
- Not yet run from a fresh working directory against the live API.

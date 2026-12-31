# Private calibration bank

Hidden calibration items used to live in `publicpapers/calibration.py`. Those
four public items are burned. This revision loads a private bank at runtime
and does not ship live answer keys in the public repository.

## What is live after deploy

- Boot creates `calibration_bank_items` and `contributor_quality` if missing,
  and adds nullable `items.calibration_bank_id`.
- If the private bank is empty, the service logs a warning and keeps any
  already planted hidden items so assignment still works.
- Hidden-test rate stays 0.1. Hidden-test accuracy factor is unchanged.
- Touch weights use one combined reliability factor. `PUBLICPAPERS_AGREEMENT_WEIGHTING` is unused.
- The public leaderboard keeps the current score, including 1 point per
  recorded submission.
- `/leaderboard?view=quality` and `/api/leaderboard?view=quality` show the
  quality ranking without changing the default board.
- Farming signals are monitoring only. They appear on
  `GET /api/admin/farming` and `python -m publicpapers quality farming`.
  A log line `farming_signal` is written for each flagged account. No
  automatic penalty is applied.

## Steps Ben must approve

These are operator steps. This change does not create buckets, secrets, IAM
bindings, or Cloud Run job config.

1. Generate a private bank on a trusted machine, outside this repository:

   ```
   python -m publicpapers calibration generate --out /secure/calibration-bank.json --count 24 --rotation-id 2026-12-a
   ```

   The command prints only a count. Keep the JSON private.

2. Import it into the existing Cloud SQL database:

   ```
   python -m publicpapers calibration import --path /secure/calibration-bank.json
   ```

   Optional later, still using the existing bucket: set
   `PUBLICPAPERS_CALIBRATION_BANK_GCS_KEY` to an object key in the current
   GCS bucket. No new bucket is required. A Secret Manager secret is not
   required tonight.

3. Confirm counts without printing texts or keys:

   ```
   python -m publicpapers calibration status
   ```

   After a hidden-test grading fix, recompute stored scores with:

   ```
   python -m publicpapers calibration rescore --dry-run
   python -m publicpapers calibration rescore
   ```

   The command prints each contributor's before and after
   `test_correct` / `test_total`. It does not print item texts or answer
   keys. A second run changes nothing. When a score changes, that
   account's ordinary submissions are touched so the hourly consensus
   job recomputes those items. The command does not set confirmed labels.

4. Retire the burned public items after the private bank is live:

   ```
   python -m publicpapers calibration retire-burned
   ```

   Import already stops serving those burned texts once a private bank is
   active. The retire command marks them retired so they stay out of later
   draws. Past `test_correct` / `test_total` values stay as they are.

5. Rotate later by generating a new file, importing it, and retiring old
   slugs with `python -m publicpapers calibration retire <slug>`. Each bank
   row can carry `active_from` / `active_until`. A contributor is never
   shown the same hidden item twice.

6. Flags, both default off:

   - `PUBLICPAPERS_AGREEMENT_WEIGHTING` is unused. Touch weights always use
     one reliability factor: 0.75 with no scored hidden tests, otherwise the
     average of the hidden-test factor and the agreement factor. The
     hidden-test factor stays 0.5 until 3 tests, then `0.25 + 0.75 * accuracy`.
     The agreement factor is 1.0 until 20 items, 1.0 at 70% agreement or
     higher, and below 70% is `0.25 + 0.75 * rate`. Age tiers, the young-account item weight cap, clean-pass 3, flag 4, `min_model_families` 2, and
     `AGREE_TO_QUEUE` 3 stay as they are.
   - `PUBLICPAPERS_LEADERBOARD_QUALITY_RANK=1` makes the quality ranking the
     default board. When on, raw submissions earn 0 points. Score is agreed
     confirmed items × 10 × agreement factor, plus papers helped, Layer 2
     consensus reviews, and public Discovery points.

## Migration

Additive only. New tables are created if missing. `items.calibration_bank_id`
is a nullable column with no default, so Postgres does not rewrite `items`.
Boot uses `CREATE INDEX IF NOT EXISTS`. On Postgres, the new index on
`items.calibration_bank_id` follows the existing concurrent index path used
for `items`. A second boot that finds the objects present locks nothing.
Alembic revision `20261230_calibration_quality` is a no-op when boot already
applied the same objects.

## Tests

Automated tests load `tests/fixtures/calibration_sample.json`, a tiny
non-secret fixture. That file is not the production bank.

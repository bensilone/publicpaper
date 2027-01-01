# Private calibration bank

Hidden calibration items and answer keys live in the server database. The
public repository keeps the loader and a tiny fake fixture for tests and
local development. GitHub does not hold the live bank.

## JSON import format

The operator file is a JSON object. Use fake values in any example that
leaves a trusted machine. Do not commit a live bank.

```json
{
  "rotation_id": "fixture-2027-01",
  "items": [
    {
      "slug": "fixture-mean-ok",
      "kind": "statistic",
      "text": "Fixture sample A had a mean of 4.00 (N = 8) on the integer scale.",
      "answer_key": {"check": "grim", "mean": "4.00", "n": 8}
    },
    {
      "slug": "fixture-mean-flag",
      "kind": "statistic",
      "text": "Fixture sample B had a mean of 4.12 (N = 8) on the integer scale.",
      "answer_key": {"check": "grim", "mean": "4.12", "n": 8}
    }
  ]
}
```

Required fields on each item: `slug`, `kind`, `text`, and `answer_key`.
`rotation_id` may sit on the file or on each item. Optional fields:
`template_id`, `active`, `active_from`, and `active_until`. Slugs must be
unique across the whole history, including inactive rows.

A JSON list of item objects is also accepted.

## Operator commands

These commands print counts and ids only. They never print texts or answer
keys.

Import a private file into the database:

```
python -m publicpapers calibration import --file /secure/calibration-bank.json
```

`--path` is accepted as an alias for `--file`.

Rotate by marking the current set inactive and inserting the new set:

```
python -m publicpapers calibration rotate --file /secure/calibration-bank-next.json
```

Inactive bank rows stay in history. Planted item rows stay in history.
Existing `test_correct` / `test_total` counts do not change. A contributor
who already holds an open lease on a rotated item can still submit it, and
scoring still uses the answer key stored on that planted item.

Confirm counts:

```
python -m publicpapers calibration status
```

Retire the burned public items after a private bank is live:

```
python -m publicpapers calibration retire-burned
```

## Empty bank at boot

Production boot creates `calibration_bank_items` if it is missing. If the
table has no active rows, boot does not crash and does not load answer keys
from this repository.

- The process logs `calibration bank empty; keeping already planted hidden items`
  when live hidden items are already in `items`. Those planted items keep
  being assigned and scored from the keys already stored on the item rows.
- The process logs `calibration bank empty; no hidden items are planted`
  when none are live. The calibration paper is created if missing, and
  assignment continues with ordinary items only.

Boot never falls back to public answer keys.

## Unchanged scoring

The hidden-test rate stays 0.1. The first `calibration_tests` draws stay as
they are. `_score_hidden` matching, the accuracy formula, scoring weights,
thresholds, labels, and consensus stay as they are. The public API never
returns an answer key and never names an item as a test.

Assignment of live hidden tests still uses
`ix_items_hidden_active` on `items` where `is_hidden_test IS TRUE AND retired_at IS NULL`.

## Tests and local development

Automated tests load `tests/fixtures/calibration_sample.json`. Those values
are fake. Local development can import that same fixture. It is not the
production bank.

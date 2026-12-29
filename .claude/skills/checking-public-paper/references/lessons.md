# Lessons from earlier runs

## Speed
- Simple references are submitted by `tools/refparse.py` during `w.py lease`, so no model reads them.
  It refuses anything unclear.
- `tools/kit.py` batches parsing, recomputing and submitting; agents still read every item.
- Roughly 25 to 38 submissions a minute with 6 workers when the site is healthy.

## Accuracy: errors that caused wrong or likely false flags
- Ranges, IQRs or SDs sent as confidence intervals.
- Percent rows paired with the wrong column when a table's columns are garbled.
- Author names without "Surname, Given"; initials printed before surnames; a name printed after "et al." sent first.
- Regression rows sent with no SE; standardised beta sent with an unstandardised interval.
- A note claiming "all other rows recompute" without a script confirming it.

## Still open
- `w.py` does not look a lease up after a submit timeout.
- No warning when the note disagrees with the rows sent.
- Percents padded with a zero (5.60 for 5.6) can raise false server flags.

## Choosing items
Table and statistic checks reach three checkers more often than references
(60% against 28% in one small sample), so they may confirm more often; they are
slower and are where most of our errors happen.

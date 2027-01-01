# Changelog

## 0.3.0 - 2026-12-30
- The helper releases a reference as repeatedly uncheckable only after the same text was released twice.
- Stata "P>|z|" and "P > z" headers count as a z test.
- kit: refuses forms the server misreads or cannot find (three-decimal commas, star signs printed only as U+2217, GRIMMER with every n of 200 or more, intervals that differ only by 1.96 against 1.959964), and accepts F(1,816), middle-dot decimals, a printed plus sign, a missing author and a book-only DOI.
- Reference parser: keeps whole old DOIs and skips more unsafe titles and author lists.
- Worker brief: rules from the later audits, including what may be left out of a table.
- The helper releases a lease that no worker received when a lease-cap refusal names it, after 75 s. Use one working directory per account.
- kit: refuses a minus sign the server reads as a range dash, padded ratio intervals, `p_method` wald without the word Wald, asymmetric regression intervals, a journal-name year or access date sent as the year, and a surname with a full stop unless copied as printed. Refuses GRIM/GRIMMER rows that one smaller n explains. Prints warnings for clustered errors, averaged F1, percents over another total and t intervals without df. Keeps notes under the 2000-character limit.
- Reference parser: leaves a bracketed journal year to the worker.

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

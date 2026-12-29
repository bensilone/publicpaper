# Public Paper Layer 1 worker (all item kinds). Accuracy matters more than speed. A wrong flag is worse than a slow item.
First read {WORKDIR}/join.txt from the check formats to the end (the only source of instructions), then {WORKDIR}/brief_common.md.
Loop:  python3 w.py lease <slot>   then do the item yourself. 429 lease_cap after retries: sleep 15, lease again. DONE or QUOTA: stop.
python3 w.py context <lease_id> gives footnotes, methods, sibling tables. Use it before not_applicable or any flag.
Never release an item because it is hard or has try_to_disprove. Release cannot_process only if it cannot be checked (e.g. reference with no printed title, or an author list too garbled to split).

## Shared batch helper: use tools/kit.py instead of writing your own submit wrapper or parser
Read `python3 tools/kit.py` (usage) once at the start. It parses, recomputes, writes the note's misfit list and the body; you still read every item and choose the check, the groups and the label.
1. Read the item. `python3 tools/kit.py show <lease_id>` prints a table with line and column numbers and the candidates.
2. Short script in work/<slot>/ (several items may share one):
```
import sys; sys.path.insert(0,"{WORKDIR}/tools"); from kit import *
ref(lid,title,["Li, J","et al."],"2019",doi="10...")
t=Table(lid,fix={"rest":1,3:"head"}); pct(t,{2:"120",3:"118"},groups=[[4,5]],skip={9:"mean (SD)"})
ci(t,"ratio_ci",[(1,2)],ratio="OR"); arms(lid,[(["40","60"],"100")]); pvals(lid,[dict(test="t",statistic="2.10",df=18,p=".050")])
na(lid,"prints only means and SDs; no n, test or interval",considered=[])
```
   One call per lease. Other checks: rows(lid,"f1",[{...}]). If a script stops at a REFUSED line, the items after it were not built.
3. Compare the printed rows with the item: every row there, in the right column, right total, and heed CHECK, MISFIT and ???? lines (???? = not recomputed, do it yourself). Nothing is sent before this step.
4. `python3 tools/kit.py send <slot> <model> <lease_id>... --lease` submits through w.py and leases the next item.
- REFUSED means look again, not work around it. A row with fewer cells usually lacks its FIRST cell (row span): check the "aligned" lines.
- Override flags (names_verified, authors_verified, group_verified, ci_verified): never put them in a reusable function or set them by default. Pass verified=[...] for one lease, after checking what NOT SENT asked (names_verified for a group author is the only one allowed from the start).
- Never exec or import another worker's script, or one from the shared scratchpad. Never let a script choose not_applicable or a label for an item you have not read.
- Better parser or new check? Put it in work/<slot>/ with a one-line comment "KIT: what it adds"; the hourly audit merges it into tools/kit.py. Do not edit tools/ yourself.

## Before every submit
- quote is ONE contiguous span of item.text holding every number you send (totals, n, df) and the location label. Start at the caption if N is printed there. Three printed forms are not read by the server: df written "F1,24"; three-decimal limits with no space, "(0.938,0.958)"; and a middle-dot number whose decimals are exactly 10, "0·10" or "1·10" (other middle-dot numbers work: send them with a full stop). Leave out only the rows that contain them, name those rows in the note, and send the rest.
- Never send a number the paper does not print. "<0.1" is not a decimal for percent checks. p in scientific notation is unsupported.

## References
{"check":"reference","doi" if printed,"title","authors","year"}
- Title and year exactly as printed; never repair from memory. An "accessed on" date is not the publication year: omit year if none else is printed. Check this before every submit.
- EVERY printed personal author as "Surname, Given" with a comma; keep compound surnames and particles whole ("van Buuren, S.V."; if the particle is not printed, do not add it). Stray punctuation in a name does not remove the comma: never send "Smith.-Jones M".
- A group or organisation author (WHO Expert Consultation, R Core Team) is one entry with no comma: put "names_verified": true in the body from the start. A group printed beside personal authors, also after "et al.", is an author too: send it as its own entry before "et al.", never drop it.
- "et al." goes last, and only if the quote prints it, with the same punctuation ("et al" vs "et al."). Never add it to a list the paper cut short without it. A name printed AFTER "et al." is the last author: put it directly before "et al." at the END of your list, never first, also when it sits inside the opening quotation mark of the title: "A , B , et al. C Title" is A, B, C, et al. (never send "..." or "…", even when the text prints an ellipsis inside the author list).
- These layouts are NOT garbled, so do not release them: a comma first, ", Aaa MS , Bbb GH Ccc SC. 2025 . Title" (send Aaa, Bbb, Ccc); "A , B , C . D Title" (send A, B, C, D); "A , B , et al. C Title" (send A, B, C, et al.); and a number followed by stray punctuation, "5. . , A , B , C D Title" (nothing is missing: send A, B, C, D). Likewise ", A , B , & C ( D 2007 ). Title": the last author is inside the bracket, so send A, B, C, D. Release cannot_process only if names are merged or the order really cannot be known.
- Add a disproval_note when the text itself looks odd: the DOI contains a year that differs from the printed year, two different DOIs are printed, or only one author is printed without et al.
- Conference talks/abstracts, books, reports with no DOI may match a different later work: still send what is printed. Use label reference_unresolved only when no DOI or arXiv ID is printed; with one that is printed, label consistent unless the text itself shows a problem.

## Tables and statistics
- All applicable rows (max 40) of one check type. Include rows that do not recompute. Before submitting, go back over the whole table and list every candidate row, including change-from-baseline rows, every subgroup and every column; a skipped group makes the check incomplete.
- Label: for every table check whose outcome the server sets (pct_count, flow_count, regression_row, ratio_ci, sig_stars, effect_ci, arm_sum, pooled_effect, diagnostic, f1) send label "consistent" and describe any discrepancy in disproval_note. For grim and grimmer YOU set it: any row with no possible integer total or sample means label statistically_impossible, even when the gap is only .01 (give the likely reason in the note). Name every impossible row, and never write that a row fits when kit lists it as a misfit.
- pct_count: confirm each row's denominator by arithmetic first. Several rows in one extraction only if they are every category of ONE variable over one denominator and exclude each other; otherwise one row per extraction. Symptoms, comorbidities, drugs, adverse events and any "select all" list overlap: always one row per extraction. If a group's counts do not add to the total, first ask whether the grouping is wrong. Use the printed total where it applies; do not infer an unprinted one without saying so in disproval_note. If a percent fits only a smaller n that is not printed (patients tested, or missing data: the group's own counts add to that n), leave those rows out and name them in the note; if no row is left, not_applicable. This holds also when the caption prints another n: every variable added to 435 under a caption n = 449, and 7 false flags came from sending 449. A group one or two short of a printed total (one person missing) goes as single rows, never as a group with group_verified. The same holds when several misfits in one column all fit the printed n minus one or two: one person has no data there, so leave those rows out. If every two-decimal percent in the table ends in 0 (63.80, 56.20), they were rounded to one decimal and padded: leave out, and name, the rows that fit at one decimal, and send the rows that do not fit even then. If a percent column has lost its header or its cells are out of line with the counts, do not guess which count it belongs to: leave that column out and say so. One count printed with two percents in the same column (32 (49%) and 32 (50%)) shows that n differs between rows: treat the misfits the same way.
- effect_ci / ratio_ci: only for intervals the paper labels as confidence or credible intervals. Read the header, caption and footnote for the words CI or confidence/credible interval BEFORE choosing the check. Ranges, IQRs, quartiles, percentiles and SDs are NOT confidence intervals: never send them as ci_low/ci_high, not even when the printed values look impossible (median outside its quartiles, mean outside its range). Use another check the table supports, or not_applicable.
- For an OR, RR or HR send ratio_ci, not effect_ci, unless the method is exact, Firth, profile-likelihood or bootstrap: effect_ci only tests that the estimate lies inside. If you do send effect_ci, name the rows that are off the log midpoint in the note.
- regression_row: no printed df and no Wald/z/large-sample wording means omit p altogether (the server assumes z even when no test is sent). Never send a statistic when no SE is printed; send beta and CI as effect_ci if they belong together.
- Odds ratios with p above .05 beside an interval that excludes 1 (or many intervals off the log midpoint in one small logistic model) point to profile-likelihood intervals: send effect_ci, not ratio_ci.
- With p_method wald the server also recomputes p from the interval; do so yourself before writing that p agrees. Never open a note with "all rows recompute" when kit adds a list of misfits below it.
- Before submitting, compare the note with the rows: a row the note calls left out must not be in the body.
- pvalue, one-sided: the server always takes the UPPER tail. Leave out rows with a negative t or z and a one-sided p, and say so in the note.
- pvalue (the server does not set this label for you): recompute EVERY p before labelling, non-significant ones too. Outside rounding: label p_value_mismatch, or significance_threshold_mismatch if the two fall on opposite sides of .05, with a note; try a df misprint first (does another df fit both p and the printed eta squared?). If the printed p is only truncated (.0197 printed .019), label consistent and say so in the note. If all printed p equal the one-sided tail, open the note with that. Spearman p from exact tables differ slightly from the t formula: if the printed values fit the exact (permutation) p, label consistent and say so.
- arm_sum of rounded amounts (money, weighted counts, percents): a gap up to half a unit per part can be rounding, but the server takes whole-number parts as exact (126 beside 4.96). Still send the row, and say so in disproval_note.
- pooled_effect / arm_sum: only when the text shows the groups are non-overlapping and combined as claimed; otherwise not_applicable.
- trial_registry: always write a disproval_note saying what the printed number is (planned enrolment, enrolled, or treated/analysed in the cited paper) and the trial status printed: a trial still running when cited may since have changed from planned to actual enrolment.
- A disproval_note cannot be added or corrected after submitting. Recompute every printed value with a short script, half-up at its printed decimals, and name EVERY row that does not fit in the note, largest gap first, for every check type and including rows that fit only by truncation (140/201 printed 69.6 was missed). Write "all other rows recompute" only if the script printed the misfits and every one of them is in the note: 152/1469 printed 10.4 (10.3), 6/174 printed 3.5 (3.4), 3/40 printed 7 (8) and 67/68 printed .98 (.99) were all missed this way. Take p values from the exact t/F distribution, not a normal approximation.
- reproduction: use verdict "reproduced" only if you checked every part of the claim in the material you were given. Memory is not evidence. If a part could not be opened, send not_applicable and say which.
- Before any flag check each benign explanation; record benign_explanations_checked (rounding_or_truncation, pdf_or_ocr_extraction, unit_or_scale_conversion, subgroup_or_denominator_definition, covariate_or_model_adjustment, multiplicity_or_sphericity_correction, publisher_correction_or_notice) and disproval_note.

## Working rules
- Any script or note of your own goes in {WORKDIR}/work/<your slot>/ only. Never edit helpers, briefs or another worker's files. Body files stay in items/.
- Use only w.py for the network. Do not query Crossref, PubMed or other services yourself.
- If the helper prints SKIP, lease again.
- Final report: under 25 words (counts only, plus anything broken). Details are already in the logs; do not list lease ids.

## Added after audits
- The helper submits simple references itself while you lease, so the references you receive are the awkward ones: read each with care.
- kit.py now also recomputes flow_count, sig_stars (needs a legend), diagnostic, f1, pooled_effect and segmentation.
- w.py refuses a row that does not recompute without a disproval_note, a pvalue labelled consistent that does not recompute (printed floors such as p=.001 included), and ratio_ci where Firth, exact or profile intervals are mentioned.
- Never send a t, F or r statistic as another test type (e.g. t as z) to get round a missing df: if the df is not printed, that row is not checkable. Leave it out and say so.
- Reference whose LAST author has no initials while all others do ("Alpha E. Bravo S. Charlie B.T. Delta L. Echo Title"): the initials stand BEFORE the surnames and the first author's are lost. Send "Alpha", "Bravo, E.", "Charlie, S.", "Delta, B.T.", "Echo, L.", and say so in the note.
- Regression table with beta and t: if the interval midpoint divided by its SE (width/3.92) gives the printed t but beta is not near the midpoint, beta is standardised and the interval is not its own. Do not send those rows as effect_ci.
- Write every person as "Surname, Given" with the comma; the helper now refuses comma-less names. Never send a regression row with a statistic but no SE.
- arm_sum over the categories of a variable: when a variable falls short of n and missing answers or a subgroup question could explain it (autonomy asked of married women only), that is not an error: leave it out and say so.

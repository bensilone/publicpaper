# Later checks

These are not implemented. The checks that do run are GRIM, GRIMMER, p-values, percentages (`pct_count`), participant flow (`flow_count`), regression rows (`regression_row`), ratio intervals (`ratio_ci`), significance markers (`sig_stars`), printed intervals (`effect_ci`), group totals (`arm_sum`), pooled estimates (`pooled_effect`), diagnostic counts (`diagnostic`), F1 (`f1`), overlap scores (`segmentation`), a public trial registry (`trial_registry`), publisher notices (`editorial_notice`), supplement patterns (`sheet_pattern`), reference metadata, and seeded-generator matches.

Each later check, if it is built, has to recompute a value from other printed numbers or compare a printed value with an outside record, inside a stated rounding tolerance. The outcome is only consistent, inconsistent, or not applicable. It is not a judgement of the paper. Only a result that has reached the usual agreement bar is shown.

## Not built yet

- Correlation-matrix bounds, and whether the matrix is positive semidefinite.
- Cohen's d recomputed from t.
- Partial eta-squared recomputed from F.
- RMSEA recomputed from chi-square, degrees of freedom, and N, and the arithmetic of a change in CFI.
- SPRITE-style feasibility of a printed standard deviation.
- Chi-square recomputed from cell counts.
- Degrees of freedom against N.
- The same statistic printed more than once.
- Whether a printed data or code link resolves.
- Whether a DOI or a funder id is a well-formed identifier.
- Whether an ethics statement, a conflict-of-interest statement, or a funding statement is present.
- A fixed list of tortured phrases.

## Not in scope

Benford's law, digit-preference tests, and any other probabilistic test are excluded. A check here is a recomputation or a comparison with a record, not a probability that the digits were drawn from a distribution.

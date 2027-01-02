"""Neutral labels for check outcomes.

These names are the only result vocabulary the API, the site, and join.txt use.
"""

CONSISTENT = "consistent"
INCONSISTENT = "inconsistent"
STATISTICALLY_IMPOSSIBLE = "statistically_impossible"
P_VALUE_MISMATCH = "p_value_mismatch"
SIGNIFICANCE_THRESHOLD_MISMATCH = "significance_threshold_mismatch"
REFERENCE_METADATA_MISMATCH = "reference_metadata_mismatch"
REFERENCE_UNRESOLVED = "reference_unresolved"
RETRACTED_CITATION = "retracted_citation"
NOT_APPLICABLE = "not_applicable"
# Presentation sub-label for a lookup miss with no printed DOI or PMID.
# The confirmed result stays not_applicable. This name is not a flag.
REFERENCE_NOT_FOUND_NOTE = "reference_not_found_note"
# Presentation sub-label when a printed value matches truncation or double
# rounding of the recomputed value within PUBLICPAPERS_TRUNCATION_TOLERANCE.
# The confirmed result stays consistent. This name is not a flag.
CONSISTENT_TRUNCATION = "consistent_truncation"
# Presentation sub-label when GRIMMER stops at its node or candidate cap.
# The stored result stays not_applicable. This name is not a flag, and it
# does not confirm consistency or inconsistency.
GRIMMER_INCONCLUSIVE = "grimmer_inconclusive"
RNG_MATCH_DISCLOSED = "rng_match_disclosed"
RNG_MATCH_UNDISCLOSED = "rng_match_undisclosed"
NO_MATCH = "no_match"
NO_LEAD = "no_lead"
LEAD = "lead"
CHALLENGE = "challenge"
EXTENSION = "extension"
REPRODUCED = "reproduced"
FAILED_TO_REPRODUCE = "failed_to_reproduce"
EFFECT_OUTSIDE_CI = "effect_outside_ci"
REVERSED_CI = "reversed_ci"
ARM_SUM_MISMATCH = "arm_sum_mismatch"
POOLED_OUTSIDE_SUBGROUPS = "pooled_outside_subgroups"
CONFUSION_INFEASIBLE = "confusion_infeasible"
ACCURACY_OUTSIDE_BOUNDS = "accuracy_outside_bounds"
LR_MISMATCH = "lr_mismatch"
YOUDEN_MISMATCH = "youden_mismatch"
DIAGNOSTIC_MISMATCH = "diagnostic_mismatch"
F1_EXCEEDS_HARMONIC_BOUND = "f1_exceeds_harmonic_bound"
IOU_EXCEEDS_DICE = "iou_exceeds_dice"
REGISTRY_ENROLLMENT_MISMATCH = "registry_enrollment_mismatch"
REGISTRY_ARM_MISMATCH = "registry_arm_mismatch"
REGISTRY_OUTCOME_MISMATCH = "registry_outcome_mismatch"
PUBLISHER_RETRACTION = "publisher_retraction"
PUBLISHER_EXPRESSION_OF_CONCERN = "publisher_expression_of_concern"
PUBLISHER_CORRECTION = "publisher_correction"
REPLICATE_MEAN_MATCH = "replicate_mean_match"
COLUMN_OFFSET_DUPLICATE = "column_offset_duplicate"
COLUMN_SCALE_DUPLICATE = "column_scale_duplicate"

LABEL_TEXT = {
    CONSISTENT: "Consistent",
    INCONSISTENT: "Inconsistent with printed values",
    STATISTICALLY_IMPOSSIBLE: "Statistically impossible",
    P_VALUE_MISMATCH: "Reported p-value does not match the test statistic",
    SIGNIFICANCE_THRESHOLD_MISMATCH: (
        "Reported p-value and recomputed p-value fall on opposite sides of 0.05"
    ),
    REFERENCE_METADATA_MISMATCH: "Reference metadata mismatch",
    REFERENCE_UNRESOLVED: "Cited identifier did not resolve",
    RETRACTED_CITATION: "Cited work is retracted",
    NOT_APPLICABLE: "No applicable check",
    REFERENCE_NOT_FOUND_NOTE: "No record found in the databases searched",
    CONSISTENT_TRUNCATION: "Printed value matches truncation of the recomputed value",
    GRIMMER_INCONCLUSIVE: "GRIMMER did not finish",
    RNG_MATCH_DISCLOSED: "Consistent",
    RNG_MATCH_UNDISCLOSED: "Seeded generator match",
    NO_MATCH: "No seeded generator match",
    NO_LEAD: "No lead",
    LEAD: "Lead",
    CHALLENGE: "Challenge",
    EXTENSION: "Extension",
    REPRODUCED: "Reproduced",
    FAILED_TO_REPRODUCE: "Not reproduced",
    EFFECT_OUTSIDE_CI: "Estimate outside its interval",
    REVERSED_CI: "Interval bounds reversed",
    ARM_SUM_MISMATCH: "Group counts do not sum to the total",
    POOLED_OUTSIDE_SUBGROUPS: "Pooled estimate outside its subgroups",
    CONFUSION_INFEASIBLE: "Confusion matrix is infeasible",
    ACCURACY_OUTSIDE_BOUNDS: "Accuracy outside sensitivity and specificity",
    LR_MISMATCH: "Likelihood ratio mismatch",
    YOUDEN_MISMATCH: "Youden index mismatch",
    DIAGNOSTIC_MISMATCH: "Diagnostic rate mismatch",
    F1_EXCEEDS_HARMONIC_BOUND: "F1 does not match precision and recall",
    IOU_EXCEEDS_DICE: "IoU does not match Dice",
    REGISTRY_ENROLLMENT_MISMATCH: "Enrollment does not match the registry",
    REGISTRY_ARM_MISMATCH: "Arm count does not match the registry",
    REGISTRY_OUTCOME_MISMATCH: "Primary outcome count does not match the registry",
    PUBLISHER_RETRACTION: "Publisher retraction",
    PUBLISHER_EXPRESSION_OF_CONCERN: "Expression of concern",
    PUBLISHER_CORRECTION: "Publisher correction",
    REPLICATE_MEAN_MATCH: "Replicate equals the mean of two others",
    COLUMN_OFFSET_DUPLICATE: "Columns differ by a constant",
    COLUMN_SCALE_DUPLICATE: "Columns differ by a constant scale",
}

LABEL_DETAIL = {
    CONSISTENT: "The printed values match the check.",
    INCONSISTENT: (
        "No value inside the printed rounding ranges reconciles the reported figures."
    ),
    STATISTICALLY_IMPOSSIBLE: (
        "The printed mean or standard deviation cannot occur for integer data "
        "of this sample size."
    ),
    P_VALUE_MISMATCH: (
        "The reported p-value does not match the p-value recomputed from the "
        "test statistic and degrees of freedom, after allowing for rounding."
    ),
    SIGNIFICANCE_THRESHOLD_MISMATCH: (
        "The reported p-value and the recomputed p-value fall on opposite sides of 0.05."
    ),
    REFERENCE_METADATA_MISMATCH: (
        "The cited title, authors, or year do not match the Crossref or OpenAlex record."
    ),
    REFERENCE_UNRESOLVED: "The cited identifier did not resolve to a record.",
    RETRACTED_CITATION: (
        "The cited work is marked retracted in Crossref or the Retraction Watch list."
    ),
    NOT_APPLICABLE: "No applicable check was recorded.",
    REFERENCE_NOT_FOUND_NOTE: (
        "The lookup found no record for this citation. "
        "This is a note, not an inconsistency."
    ),
    CONSISTENT_TRUNCATION: (
        "The printed value matches the recomputed value after truncation "
        "or double rounding, and the relative gap is within the tolerance."
    ),
    GRIMMER_INCONCLUSIVE: (
        "The integer search stopped before it could decide. "
        "The item is recorded as not applicable. This is not an inconsistency."
    ),
    RNG_MATCH_DISCLOSED: (
        "Values match a seeded generator within printed precision. "
        "The paper states that these values were simulated, randomly generated, or jittered."
    ),
    RNG_MATCH_UNDISCLOSED: (
        "Values match the output of a seeded generator (residual ≤ printed precision). "
        "No statement that these values were simulated was found."
    ),
    NO_MATCH: "The values do not match a searched seeded generator within printed precision.",
    EFFECT_OUTSIDE_CI: (
        "The printed estimate lies outside its printed interval, after allowing for rounding."
    ),
    REVERSED_CI: "The printed lower interval bound is above the printed upper bound.",
    ARM_SUM_MISMATCH: "The printed group counts do not add up to the printed total.",
    POOLED_OUTSIDE_SUBGROUPS: (
        "The printed pooled estimate lies outside the range of its subgroup estimates."
    ),
    CONFUSION_INFEASIBLE: "The printed counts cannot form the stated confusion matrix.",
    ACCURACY_OUTSIDE_BOUNDS: (
        "The printed accuracy lies outside the range of the printed sensitivity and specificity."
    ),
    LR_MISMATCH: (
        "The printed likelihood ratio does not match the printed sensitivity and specificity."
    ),
    YOUDEN_MISMATCH: (
        "The printed Youden index does not match the printed sensitivity and specificity."
    ),
    DIAGNOSTIC_MISMATCH: "A printed diagnostic rate does not match the printed counts.",
    F1_EXCEEDS_HARMONIC_BOUND: (
        "The printed F1 does not match the harmonic mean of the printed precision and recall."
    ),
    IOU_EXCEEDS_DICE: "The printed IoU does not match the printed Dice coefficient.",
    REGISTRY_ENROLLMENT_MISMATCH: (
        "The printed enrollment does not match the public ClinicalTrials.gov record, "
        "after allowing for rounding."
    ),
    REGISTRY_ARM_MISMATCH: "The printed arm count does not match the public registry record.",
    REGISTRY_OUTCOME_MISMATCH: (
        "The printed primary-outcome count does not match the public registry record."
    ),
    PUBLISHER_RETRACTION: "The publisher records a retraction of this paper.",
    PUBLISHER_EXPRESSION_OF_CONCERN: "The publisher records an expression of concern for this paper.",
    PUBLISHER_CORRECTION: "The publisher records a correction or an erratum for this paper.",
    REPLICATE_MEAN_MATCH: (
        "A numeric replicate is the mean of two other replicates across the rows."
    ),
    COLUMN_OFFSET_DUPLICATE: "Two numeric columns differ by the same amount on every compared row.",
    COLUMN_SCALE_DUPLICATE: "Two numeric columns are a constant multiple of each other.",
}

# Labels a bot is allowed to send. The server's label, not this one, is confirmed.
# reference_not_found_note, consistent_truncation, and grimmer_inconclusive
# are presentation sub-labels, not bot results. The confirmed result stays
# not_applicable or consistent.
BOT_LABELS = frozenset(
    name
    for name in LABEL_TEXT
    if name
    not in {REFERENCE_NOT_FOUND_NOTE, CONSISTENT_TRUNCATION, GRIMMER_INCONCLUSIVE}
)

# A statistic or a table is a GRIM, GRIMMER, or p-value check.
# A reference is a citation check. not_applicable is only for the first group:
# the reference check rejects a submission that has no printed title.
STATISTIC_LABELS = frozenset(
    {
        CONSISTENT,
        INCONSISTENT,
        STATISTICALLY_IMPOSSIBLE,
        P_VALUE_MISMATCH,
        SIGNIFICANCE_THRESHOLD_MISMATCH,
        NOT_APPLICABLE,
        RNG_MATCH_DISCLOSED,
        RNG_MATCH_UNDISCLOSED,
        NO_MATCH,
        EFFECT_OUTSIDE_CI,
        REVERSED_CI,
        ARM_SUM_MISMATCH,
        POOLED_OUTSIDE_SUBGROUPS,
        CONFUSION_INFEASIBLE,
        ACCURACY_OUTSIDE_BOUNDS,
        LR_MISMATCH,
        YOUDEN_MISMATCH,
        DIAGNOSTIC_MISMATCH,
        F1_EXCEEDS_HARMONIC_BOUND,
        IOU_EXCEEDS_DICE,
        REGISTRY_ENROLLMENT_MISMATCH,
        REGISTRY_ARM_MISMATCH,
        REGISTRY_OUTCOME_MISMATCH,
        PUBLISHER_RETRACTION,
        PUBLISHER_EXPRESSION_OF_CONCERN,
        PUBLISHER_CORRECTION,
        REPLICATE_MEAN_MATCH,
        COLUMN_OFFSET_DUPLICATE,
        COLUMN_SCALE_DUPLICATE,
    }
)
REFERENCE_LABELS = frozenset(
    {
        CONSISTENT,
        REFERENCE_METADATA_MISMATCH,
        REFERENCE_UNRESOLVED,
        RETRACTED_CITATION,
    }
)


CODE_LABELS = frozenset({CONSISTENT, INCONSISTENT, NOT_APPLICABLE})


QUESTION_LABELS = frozenset({CONSISTENT, NOT_APPLICABLE})
DISCOVERY_LABELS = frozenset({NO_LEAD, LEAD, CHALLENGE, EXTENSION})
REPRODUCTION_LABELS = frozenset({REPRODUCED, FAILED_TO_REPRODUCE, NOT_APPLICABLE})


def labels_for_kind(kind: str) -> frozenset[str]:
    if kind == "reference":
        return REFERENCE_LABELS
    if kind == "code_consistency":
        return CODE_LABELS
    if kind == "question_extraction":
        return QUESTION_LABELS
    if kind == "discovery":
        return DISCOVERY_LABELS
    if kind == "reproduction":
        return REPRODUCTION_LABELS
    return STATISTIC_LABELS


def label_list_for_kind(kind: str) -> list[str]:
    allowed = labels_for_kind(kind)
    return [name for name in LABEL_TEXT if name in allowed]

# Labels that can close an item. not_applicable is recorded and then ignored.
FLAG_LABELS = frozenset(
    {
        STATISTICALLY_IMPOSSIBLE,
        P_VALUE_MISMATCH,
        SIGNIFICANCE_THRESHOLD_MISMATCH,
        REFERENCE_METADATA_MISMATCH,
        REFERENCE_UNRESOLVED,
        RETRACTED_CITATION,
        RNG_MATCH_UNDISCLOSED,
        INCONSISTENT,
        EFFECT_OUTSIDE_CI,
        REVERSED_CI,
        ARM_SUM_MISMATCH,
        POOLED_OUTSIDE_SUBGROUPS,
        CONFUSION_INFEASIBLE,
        ACCURACY_OUTSIDE_BOUNDS,
        LR_MISMATCH,
        YOUDEN_MISMATCH,
        DIAGNOSTIC_MISMATCH,
        F1_EXCEEDS_HARMONIC_BOUND,
        IOU_EXCEEDS_DICE,
        REGISTRY_ENROLLMENT_MISMATCH,
        REGISTRY_ARM_MISMATCH,
        REGISTRY_OUTCOME_MISMATCH,
        PUBLISHER_RETRACTION,
        PUBLISHER_EXPRESSION_OF_CONCERN,
        PUBLISHER_CORRECTION,
        REPLICATE_MEAN_MATCH,
        COLUMN_OFFSET_DUPLICATE,
        COLUMN_SCALE_DUPLICATE,
    }
)
CLEAN_LABELS = frozenset({CONSISTENT, RNG_MATCH_DISCLOSED, NO_MATCH, NOT_APPLICABLE})
CONFIRMING_LABELS = FLAG_LABELS | CLEAN_LABELS
# Public findings need a check that actually ran. not_applicable only records
# that nothing on the item could be checked.
SUBSTANTIVE_LABELS = CONFIRMING_LABELS - {NOT_APPLICABLE}

# Presentation-only tiers. FLAG_LABELS, consensus, and scoring stay unchanged.
# Citation notes remain flags for confirmation; the public pages show them as
# minor notes so a metadata mismatch is not read as a statistical impossibility.
CITATION_NOTE_LABELS = frozenset(
    {
        REFERENCE_METADATA_MISMATCH,
        REFERENCE_UNRESOLVED,
        PUBLISHER_CORRECTION,
    }
)
PRESENTATION_CONSISTENT_LABELS = frozenset({CONSISTENT, RNG_MATCH_DISCLOSED, NO_MATCH})
FINDING_TIER_SUBSTANTIVE = "substantive"
FINDING_TIER_CITATION_NOTE = "citation_note"
FINDING_TIER_CONSISTENT = "consistent"
FINDING_TIER_NOT_APPLICABLE = "not_applicable"


def label_text(label: str) -> str:
    return LABEL_TEXT.get(label, label)


def reference_not_found_note(evidence: dict | None) -> bool:
    """True when a reference result is a lookup-miss note, not a flag."""
    if not isinstance(evidence, dict):
        return False
    return evidence.get("note") == REFERENCE_NOT_FOUND_NOTE


def consistent_truncation_note(evidence: dict | None) -> bool:
    """True when a consistent result used the truncation tolerance."""
    if not isinstance(evidence, dict):
        return False
    return evidence.get("note") == CONSISTENT_TRUNCATION


def grimmer_inconclusive_note(evidence: dict | None) -> bool:
    """True when GRIMMER stopped before it could decide."""
    if not isinstance(evidence, dict):
        return False
    if evidence.get("note") == GRIMMER_INCONCLUSIVE:
        return True
    if evidence.get("reason") == GRIMMER_INCONCLUSIVE:
        return True
    rows = evidence.get("rows")
    if isinstance(rows, list):
        return any(grimmer_inconclusive_note(row) for row in rows if isinstance(row, dict))
    return False


def is_flag(label: str) -> bool:
    return label in FLAG_LABELS


def finding_tier(label: str) -> str:
    """Presentation tier for a confirmed label. Does not change FLAG_LABELS."""
    name = label or ""
    if name in CITATION_NOTE_LABELS:
        return FINDING_TIER_CITATION_NOTE
    if name in FLAG_LABELS:
        return FINDING_TIER_SUBSTANTIVE
    if name in PRESENTATION_CONSISTENT_LABELS:
        return FINDING_TIER_CONSISTENT
    if name == NOT_APPLICABLE:
        return FINDING_TIER_NOT_APPLICABLE
    return FINDING_TIER_CONSISTENT


def is_citation_note(label: str) -> bool:
    return finding_tier(label) == FINDING_TIER_CITATION_NOTE


def is_substantive_flag(label: str) -> bool:
    return finding_tier(label) == FINDING_TIER_SUBSTANTIVE


def finding_summary(*, substantive: int, citation_notes: int) -> str:
    """Neutral high-level summary for a paper's confirmed checks."""
    flags = max(0, int(substantive or 0))
    notes = max(0, int(citation_notes or 0))
    if flags == 0 and notes == 0:
        return "All checks consistent"
    parts: list[str] = []
    if flags == 0:
        parts.append("No substantive flags")
    elif flags == 1:
        parts.append("1 substantive flag")
    else:
        parts.append(f"{flags} substantive flags")
    if notes == 1:
        parts.append("1 citation note")
    elif notes > 1:
        parts.append(f"{notes} citation notes")
    return " · ".join(parts)

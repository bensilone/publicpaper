"""Neutral labels for check outcomes.

These names are the only result vocabulary the API, the site, and join.txt use.
"""

CONSISTENT = "consistent"
STATISTICALLY_IMPOSSIBLE = "statistically_impossible"
P_VALUE_MISMATCH = "p_value_mismatch"
SIGNIFICANCE_THRESHOLD_MISMATCH = "significance_threshold_mismatch"
REFERENCE_METADATA_MISMATCH = "reference_metadata_mismatch"
REFERENCE_UNRESOLVED = "reference_unresolved"
RETRACTED_CITATION = "retracted_citation"
NOT_APPLICABLE = "not_applicable"

LABEL_TEXT = {
    CONSISTENT: "Consistent",
    STATISTICALLY_IMPOSSIBLE: "Statistically impossible",
    P_VALUE_MISMATCH: "Reported p-value does not match the test statistic",
    SIGNIFICANCE_THRESHOLD_MISMATCH: (
        "Reported p-value and recomputed p-value fall on opposite sides of 0.05"
    ),
    REFERENCE_METADATA_MISMATCH: "Reference metadata mismatch",
    REFERENCE_UNRESOLVED: "Cited identifier did not resolve",
    RETRACTED_CITATION: "Cited work is retracted",
    NOT_APPLICABLE: "No applicable check",
}

LABEL_DETAIL = {
    CONSISTENT: "The printed values match the check.",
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
}

# Labels a bot is allowed to send. The server's label, not this one, is confirmed.
BOT_LABELS = frozenset(LABEL_TEXT)

# Labels that can close an item. not_applicable is recorded and then ignored.
FLAG_LABELS = frozenset(
    {
        STATISTICALLY_IMPOSSIBLE,
        P_VALUE_MISMATCH,
        SIGNIFICANCE_THRESHOLD_MISMATCH,
        REFERENCE_METADATA_MISMATCH,
        REFERENCE_UNRESOLVED,
        RETRACTED_CITATION,
    }
)
CLEAN_LABELS = frozenset({CONSISTENT})
CONFIRMING_LABELS = FLAG_LABELS | CLEAN_LABELS


def label_text(label: str) -> str:
    return LABEL_TEXT.get(label, label)


def is_flag(label: str) -> bool:
    return label in FLAG_LABELS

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
RNG_MATCH_DISCLOSED = "rng_match_disclosed"
RNG_MATCH_UNDISCLOSED = "rng_match_undisclosed"
NO_MATCH = "no_match"
NO_LEAD = "no_lead"
LEAD = "lead"
CHALLENGE = "challenge"
EXTENSION = "extension"
REPRODUCED = "reproduced"
FAILED_TO_REPRODUCE = "failed_to_reproduce"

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
    RNG_MATCH_DISCLOSED: "Consistent",
    RNG_MATCH_UNDISCLOSED: "Seeded generator match",
    NO_MATCH: "No seeded generator match",
    NO_LEAD: "No lead",
    LEAD: "Lead",
    CHALLENGE: "Challenge",
    EXTENSION: "Extension",
    REPRODUCED: "Reproduced",
    FAILED_TO_REPRODUCE: "Not reproduced",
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
    RNG_MATCH_DISCLOSED: (
        "Values match a seeded generator within printed precision. "
        "The paper states that these values were simulated, randomly generated, or jittered."
    ),
    RNG_MATCH_UNDISCLOSED: (
        "Values match the output of a seeded generator (residual ≤ printed precision). "
        "No statement that these values were simulated was found."
    ),
    NO_MATCH: "The values do not match a searched seeded generator within printed precision.",
}

# Labels a bot is allowed to send. The server's label, not this one, is confirmed.
BOT_LABELS = frozenset(LABEL_TEXT)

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
    }
)
CLEAN_LABELS = frozenset({CONSISTENT, RNG_MATCH_DISCLOSED, NO_MATCH})
CONFIRMING_LABELS = FLAG_LABELS | CLEAN_LABELS


def label_text(label: str) -> str:
    return LABEL_TEXT.get(label, label)


def is_flag(label: str) -> bool:
    return label in FLAG_LABELS

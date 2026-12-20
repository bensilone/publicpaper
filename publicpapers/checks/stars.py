"""Significance markers against the p implied by r or by beta / SE.

The thresholds come from the table note, not from a fixed convention.
A marker is consistent when some p inside the recomputed interval would
earn exactly that marker under the printed legend.
"""

from __future__ import annotations

from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.regression import _p_span, _ratio
from publicpapers.checks.numbers import parse_reported, split_p_operator
from publicpapers.checks.rounding import as_location, as_printed, printed_bin
from publicpapers.checks.special import student_t_two_tailed
from publicpapers.labels import CONSISTENT, INCONSISTENT, NOT_APPLICABLE

_NONE = {"", "ns", "n.s.", "n.s"}


def _stars(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ExtractionError("bad_stars", "stars is the printed marker, such as *, **, or ***, or ns.")
    return value.strip()


def _legend(value: object) -> list[tuple[str, str]]:
    if value in (None, "", {}, []):
        return []
    # A stored submission keeps the normalized list. Reading it again has to
    # succeed, or startup cannot restore a void that still grounds.
    if isinstance(value, list):
        mapped: dict[str, object] = {}
        for row in value:
            if not isinstance(row, dict):
                raise ExtractionError(
                    "bad_legend",
                    "legend maps each marker in the table note to its printed threshold, such as {\"*\": \"0.05\"}.",
                )
            marker = row.get("marker")
            if not isinstance(marker, str) or not marker.strip():
                raise ExtractionError("bad_legend", "Each legend key is a marker such as * or **.")
            mapped[marker.strip()] = row.get("alpha")
        value = mapped
    if not isinstance(value, dict):
        raise ExtractionError(
            "bad_legend",
            "legend maps each marker in the table note to its printed threshold, such as {\"*\": \"0.05\"}.",
        )
    pairs: list[tuple[str, str]] = []
    for marker, alpha in value.items():
        if not isinstance(marker, str) or not marker.strip():
            raise ExtractionError("bad_legend", "Each legend key is a marker such as * or **.")
        pairs.append((marker.strip(), as_printed(alpha, "legend")))
    pairs.sort(key=lambda item: printed_bin(item[1])[0])
    return pairs


def normalize_stars(data: dict, item_kind: str | None) -> dict:
    if item_kind == "reference":
        raise ExtractionError("bad_check", "sig_stars is for a statistic or a table, not a reference.")
    out: dict = {
        "check": "sig_stars",
        "location": as_location(data.get("location")),
        "stars": _stars(data.get("stars")),
        "legend": [{"marker": marker, "alpha": alpha} for marker, alpha in _legend(data.get("legend"))],
    }
    if data.get("r") not in (None, ""):
        out["r"] = as_printed(data.get("r"), "r")
        out["n"] = as_printed(data.get("n"), "n")
        if "." in out["n"]:
            raise ExtractionError("bad_n", "n must be a positive integer.")
    elif data.get("beta") not in (None, ""):
        out["beta"] = as_printed(data.get("beta"), "beta")
        out["se"] = as_printed(data.get("se"), "se")
        if data.get("df") not in (None, ""):
            shown = as_printed(data.get("df"), "df")
            if "." in shown or int(shown) <= 0:
                raise ExtractionError("bad_df", "df must be a positive integer.")
            out["df"] = int(shown)
    if data.get("p") not in (None, ""):
        operator, number = split_p_operator(str(data.get("p")))
        printed = as_printed(number, "p")
        out["p"] = f"{operator}{printed}" if operator else printed
    return out


def _printed_p_span(printed: str) -> tuple[float, float] | None:
    """Range of probabilities the printed p allows, for a legend comparison."""
    operator, number = split_p_operator(printed)
    from publicpapers.checks.numbers import rounding_bin

    low, high = rounding_bin(number, p_value=True)
    if operator is None:
        return float(low), float(high)
    bound = float(parse_reported(number, p_value=True))
    if operator in {"<", "≤"}:
        return 0.0, bound
    if operator in {">", "≥"}:
        return bound, 1.0
    return None


def _marker_for(p: float, legend: list[tuple[str, str]]) -> str:
    for marker, alpha in legend:
        threshold = float(printed_bin(alpha)[0] + printed_bin(alpha)[1]) / 2.0
        if p < threshold:
            return marker
    return ""


def _ascii_stars(value: str) -> str:
    for mark in ("∗", "⁎", "⋆", "★", "✱"):
        value = value.replace(mark, "*")
    return value.strip()


def _normalize_printed(stars: str, legend: list[tuple[str, str]]) -> str | None:
    """None when the marker is not in the printed legend.

    That is not_applicable, not an error. Startup must not void a submission
    whose quote is in the item just because the marker does not match a key.
    """
    token = _ascii_stars(stars)
    if token.casefold() in _NONE:
        return ""
    markers = {_ascii_stars(marker) for marker, _alpha in legend}
    if token not in markers:
        return None
    return token


def _p_from_r(correlation: Decimal, sample: Decimal) -> float | None:
    if sample <= 2:
        return None
    value = correlation
    if value <= -1 or value >= 1:
        value = Decimal("-0.999999") if value < 0 else Decimal("0.999999")
    df = sample - 2
    inside = Decimal(1) - value * value
    if inside <= 0 or df <= 0:
        return None
    t_stat = value * (df / inside).sqrt()
    return student_t_two_tailed(float(t_stat), float(df))


def _r_probabilities(r: str, n: str) -> tuple[float, float] | None:
    n_low, n_high = printed_bin(n)
    if n_high <= 2:
        return None
    r_low, r_high = printed_bin(r)
    correlations = [r_low, r_high]
    if r_low < 0 < r_high:
        correlations.append(Decimal(0))
    probabilities = []
    for correlation in correlations:
        for sample in (n_low, n_high):
            probability = _p_from_r(correlation, sample)
            if probability is not None:
                probabilities.append(probability)
    if not probabilities:
        return None
    return min(probabilities), max(probabilities)


def stars_result(extraction: dict) -> tuple[str, dict]:
    legend = [(row["marker"], row["alpha"]) for row in extraction.get("legend") or []]
    if not legend:
        return NOT_APPLICABLE, {
            "check": "sig_stars",
            "reason": "no_legend",
            "summary": "No significance legend was printed in the quote, so the marker was not compared.",
        }
    printed = _normalize_printed(str(extraction.get("stars") or ""), legend)
    if printed is None:
        return NOT_APPLICABLE, {
            "check": "sig_stars",
            "reason": "marker_not_in_legend",
            "summary": "The printed marker is not one of the markers in the quoted legend.",
        }
    if extraction.get("r") and extraction.get("n"):
        span = _r_probabilities(extraction["r"], extraction["n"])
        if span is None:
            return NOT_APPLICABLE, {
                "check": "sig_stars",
                "reason": "r_not_usable",
                "summary": "r and n did not determine a t statistic.",
            }
        p_low, p_high = span
        source = "r"
    elif extraction.get("beta") and extraction.get("se"):
        span = _ratio(extraction["beta"], extraction["se"])
        if span is None:
            return NOT_APPLICABLE, {
                "check": "sig_stars",
                "reason": "se_not_positive",
                "summary": "SE is not a positive number, so the marker was not recomputed.",
            }
        df = extraction.get("df")
        p_low, p_high = _p_span(span[0], span[1], test="t" if df else "z", df=df)
        source = "beta"
    elif extraction.get("p"):
        span = _printed_p_span(str(extraction["p"]))
        if span is None:
            return NOT_APPLICABLE, {
                "check": "sig_stars",
                "reason": "p_not_usable",
                "summary": "The printed p did not determine a range to compare with the legend.",
            }
        p_low, p_high = span
        source = "p"
    else:
        return NOT_APPLICABLE, {
            "check": "sig_stars",
            "reason": "nothing to recompute",
            "summary": "The marker needs r and n, a coefficient and its standard error, or a printed p.",
        }
    samples = [p_low, p_high]
    for _marker, alpha in legend:
        threshold = float(printed_bin(alpha)[0] + printed_bin(alpha)[1]) / 2.0
        if p_low < threshold < p_high:
            samples.append(threshold - 1e-15)
            samples.append(min(p_high, threshold))
    earned = {_marker_for(sample, legend) for sample in samples}
    ok = printed in earned
    shown = printed or "ns"
    summary = "Recomputed the significance marker from the table note's legend."
    if not ok:
        summary = (
            f"Recomputed marker from {source}: the printed marker {shown} "
            "is not earned by a p inside the rounding interval."
        )
    return (CONSISTENT if ok else INCONSISTENT), {
        "check": "sig_stars",
        "consistent": ok,
        "stars": shown,
        "p_recomputed": (p_low + p_high) / 2.0,
        "p_interval": [p_low, p_high],
        "summary": summary,
    }

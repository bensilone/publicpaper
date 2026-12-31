"""Significance markers against the p implied by r or by beta / SE.

The thresholds come from the table note, not from a fixed convention.
A marker is consistent when some p inside the recomputed interval would
earn exactly that marker under the printed legend.
"""

from __future__ import annotations

import re
from decimal import Decimal

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.regression import _p_span, _ratio
from publicpapers.checks.numbers import parse_reported, split_p_operator
from publicpapers.checks.rounding import as_location, as_printed, printed_bin
from publicpapers.checks.special import student_t_two_tailed
from publicpapers.labels import CONSISTENT, INCONSISTENT, NOT_APPLICABLE

_NONE = {"", "ns", "n.s.", "n.s"}

# Printed significance stars are often not ASCII U+002A. Map the lookalikes
# that papers and PDF extractors actually emit, including the small asterisk
# that stands in for a superscript marker.
_ASTERISK_LOOKALIKES = str.maketrans(
    {
        "\u2217": "*",  # ∗ ASTERISK OPERATOR
        "\u204e": "*",  # ⁎ LOW ASTERISK
        "\uff0a": "*",  # ＊ FULLWIDTH ASTERISK
        "\u2731": "*",  # ✱ HEAVY ASTERISK
        "\u066d": "*",  # ٭ ARABIC FIVE POINTED STAR
        "\u22c6": "*",  # ⋆ STAR OPERATOR
        "\u2605": "*",  # ★ BLACK STAR
        "\u2606": "*",  # ☆ WHITE STAR
        "\u2722": "*",  # ✢
        "\u2732": "*",  # ✲
        "\u2733": "*",  # ✳
        "\u273b": "*",  # ✻
        "\u273c": "*",  # ✼
        "\u273d": "*",  # ✽
        "\u274b": "*",  # ❋
        "\u2055": "*",  # ⁕
        "\ufe61": "*",  # ﹡ SMALL ASTERISK
    }
)
_DAGGER_LOOKALIKES = str.maketrans(
    {
        "\u2020": "†",
        "\u2021": "‡",
        "\u2e38": "†",  # ⸸ TURNED DAGGER
        "\u2e4b": "‡",  # ⹋ TRIPLE DAGGER, kept distinct from a single dagger
    }
)
_STAR_RUN = re.compile(r"\*{1,4}|†{1,3}|‡")
_ALPHA = re.compile(r"(?<![\d.])(?:0?\.\d+|\d+\.\d+)(?!\d)")
_LEGEND_SPLIT = re.compile(r"[;,\n]+")


def replace_asterisk_lookalikes(value: str) -> str:
    """Turn asterisk and dagger lookalikes into the canonical printed marks."""
    return value.translate(_ASTERISK_LOOKALIKES).translate(_DAGGER_LOOKALIKES)


def collapse_star_spaces(value: str) -> str:
    """`* *` and `∗ ∗` are the same marker as `**`."""
    return re.sub(r"(?<=[\*†‡])\s+(?=[\*†‡])", "", value)


def normalize_marker(value: str) -> str:
    """Canonical marker text used for legend keys, scoring, and quote matching."""
    text = collapse_star_spaces(replace_asterisk_lookalikes(value)).strip()
    return text


def has_non_ascii_asterisk(value: str) -> bool:
    """True when the text still carries a non-ASCII asterisk lookalike."""
    return any(ord(char) > 127 and replace_asterisk_lookalikes(char) == "*" for char in value)


def stars_in_quote(stars: str, quote: str) -> bool:
    """ASCII or Unicode markers match the quote after the same folding."""
    from publicpapers.grounding import appears

    token = normalize_marker(stars)
    if not token or token.casefold() in _NONE:
        return True
    haystack = collapse_star_spaces(replace_asterisk_lookalikes(quote))
    needle = collapse_star_spaces(replace_asterisk_lookalikes(token))
    if needle and needle in haystack:
        return True
    return appears(stars, quote)


def parse_legend_text(value: str) -> dict[str, str]:
    """Read a printed table note, including a reordered PDF extraction.

    Standard notes look like ``* p < 0.1; ** p < 0.05``. Extractors also emit
    ``p ∗ 0.1; < p ∗ ∗ 0.05; < p ∗ ∗ ∗ 0.01``. Both map the same markers.
    """
    folded = collapse_star_spaces(replace_asterisk_lookalikes(value))
    mapped: dict[str, str] = {}
    chunks = [chunk.strip() for chunk in _LEGEND_SPLIT.split(folded) if chunk.strip()]
    if not chunks:
        chunks = [folded]
    for chunk in chunks:
        markers = _STAR_RUN.findall(chunk)
        alphas = _ALPHA.findall(chunk)
        if len(markers) == 1 and len(alphas) == 1:
            mapped[markers[0]] = alphas[0]
            continue
        if markers and alphas and len(markers) == len(alphas):
            for marker, alpha in zip(markers, alphas, strict=True):
                mapped[marker] = alpha
    if mapped:
        return mapped
    # One undivided note: pair each marker with the next threshold.
    markers = list(_STAR_RUN.finditer(folded))
    alphas = list(_ALPHA.finditer(folded))
    if markers and len(markers) == len(alphas):
        for marker, alpha in zip(markers, alphas, strict=True):
            mapped[marker.group(0)] = alpha.group(0)
    return mapped


def _stars(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ExtractionError("bad_stars", "stars is the printed marker, such as *, **, or ***, or ns.")
    token = normalize_marker(value)
    if token.casefold() in _NONE:
        return token
    return token


def _legend_pairs_from_mapping(value: dict) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    seen: dict[str, str] = {}
    for marker, alpha in value.items():
        if not isinstance(marker, str) or not marker.strip():
            raise ExtractionError("bad_legend", "Each legend key is a marker such as * or **.")
        key = normalize_marker(marker)
        if not key:
            raise ExtractionError("bad_legend", "Each legend key is a marker such as * or **.")
        printed = as_printed(alpha, "legend")
        previous = seen.get(key)
        if previous is not None and previous != printed:
            raise ExtractionError(
                "bad_legend",
                "legend maps each marker in the table note to its printed threshold, such as {\"*\": \"0.05\"}.",
            )
        if previous is None:
            seen[key] = printed
            pairs.append((key, printed))
    pairs.sort(key=lambda item: printed_bin(item[1])[0])
    return pairs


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
    if isinstance(value, str):
        parsed = parse_legend_text(value)
        if not parsed:
            raise ExtractionError(
                "bad_legend",
                "legend maps each marker in the table note to its printed threshold, such as {\"*\": \"0.05\"}.",
            )
        value = parsed
    if not isinstance(value, dict):
        raise ExtractionError(
            "bad_legend",
            "legend maps each marker in the table note to its printed threshold, such as {\"*\": \"0.05\"}.",
        )
    return _legend_pairs_from_mapping(value)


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
    return normalize_marker(value)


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


def _normalized_legend(extraction: dict) -> list[tuple[str, str]]:
    rows = extraction.get("legend") or []
    if isinstance(rows, (dict, str)):
        return _legend(rows)
    legend = [(normalize_marker(str(row["marker"])), str(row["alpha"])) for row in rows]
    legend.sort(key=lambda item: printed_bin(item[1])[0])
    return legend


def stars_result(extraction: dict) -> tuple[str, dict]:
    legend = _normalized_legend(extraction)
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

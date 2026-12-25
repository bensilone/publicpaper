"""Seeded-generator matches: the published examples and the negative cases."""

from __future__ import annotations

import random
from datetime import datetime, timezone

import numpy as np
import pytest

from publicpapers.checks.numbers import canon_decimal
from publicpapers.checks.rng.catalog import (
    build_blocks,
    reset_catalog,
    trial_count,
    use_seeds,
)
from publicpapers.checks.rng.generators import (
    MATLAB_DEFAULT_SEED,
    matlab_normal,
    matlab_uniform,
    r_normal,
    stream,
)
from publicpapers.checks.rng.match import search_streams
from publicpapers.checks.rng.result import rng_result
from publicpapers.checks.rng.sources import fetch_public_url, values_in_payload
from publicpapers.checks.rng.vendor.ndtri import ndtri
from publicpapers.checks.rng.vendor.seeds import default_seeds
from publicpapers.fingerprint import fingerprint
from publicpapers.labels import CLEAN_LABELS, FLAG_LABELS
from publicpapers.scoring import Touch, decide
from tests.test_api import add_paper, lease_and_submit, make_user

SEEDS = [0, 1, 7, 42, 123, 456, 5489]
LENGTH = 80
_BANNED = ("fraud", "fabricat", "fake")


def _trials(blocks, n: int) -> int:
    return sum(block.data.shape[0] * max(block.data.shape[1] - n + 1, 0) for block in blocks)


def _printed(values: np.ndarray, places: int) -> list[str]:
    return [f"{float(value):.{places}f}" for value in values]


@pytest.fixture()
def blocks():
    built = build_blocks(SEEDS, LENGTH)
    yield built
    reset_catalog()


def test_seed_list_is_the_vendored_1105():
    seeds = default_seeds()
    assert len(seeds) == 1105
    assert seeds[0] == 0
    for seed in (1, 42, 123, 456, 1234, 5489):
        assert seed in seeds


def test_acklam_quantile_matches_the_normal_97_5():
    assert ndtri(0.975) == pytest.approx(1.95996398454, abs=1e-8)


def test_matlab_uniform_default_seed_is_numpy_5489():
    expected = np.random.RandomState(MATLAB_DEFAULT_SEED).random_sample(8)
    assert np.allclose(matlab_uniform(0, 8), expected)


def test_plos_numpy_seed_42_affine(blocks):
    draws = np.random.RandomState(42).standard_normal(15)
    raws = _printed(3.58 + 0.25 * draws, 6)
    found = search_streams(raws, blocks, n_trials=_trials(blocks, len(raws)))
    assert found is not None
    assert found.generator == "NumPy legacy np.random.randn"
    assert found.seed == 42
    assert found.distribution == "normal"
    assert found.offset == 0
    assert found.a == pytest.approx(3.58, abs=1e-3)
    assert found.b == pytest.approx(0.25, abs=1e-3)
    assert found.max_residual <= 1e-6
    assert found.chance <= 1e-3


def test_match_can_start_after_the_first_draw(blocks):
    draws = stream("numpy_legacy:normal:even", 42, 20)
    raws = _printed(1.5 + 0.2 * draws[5:17], 5)
    found = search_streams(raws, blocks, n_trials=_trials(blocks, len(raws)))
    assert found is not None
    assert found.seed == 42
    assert found.offset == 5


def test_matlab_randn_default_seed(blocks):
    draws = matlab_normal(0, 12)
    raws = _printed(-2.0 + 0.5 * draws, 5)
    found = search_streams(raws, blocks, n_trials=_trials(blocks, len(raws)))
    assert found is not None
    assert found.generator == "MATLAB randn"
    assert found.seed == MATLAB_DEFAULT_SEED
    assert found.distribution == "normal"
    assert found.offset == 0
    assert found.a == pytest.approx(-2.0, abs=1e-3)
    assert found.b == pytest.approx(0.5, abs=1e-3)


def test_r_set_seed_123_rnorm(blocks):
    draws = r_normal(123, 12)
    raws = _printed(1.0 + 2.0 * draws, 5)
    found = search_streams(raws, blocks, n_trials=_trials(blocks, len(raws)))
    assert found is not None
    assert found.generator == "R rnorm"
    assert found.seed == 123
    assert found.distribution == "normal"
    assert found.offset == 0


def test_python_random_seed_0(blocks):
    generator = random.Random(0)
    draws = np.array([generator.gauss(0.0, 1.0) for _ in range(12)])
    raws = _printed(4.0 + 0.3 * draws, 5)
    found = search_streams(raws, blocks, n_trials=_trials(blocks, len(raws)))
    assert found is not None
    assert found.generator == "Python random.gauss"
    assert found.seed == 0
    assert found.distribution == "normal"


def test_uniform_range_and_integer_rounding(blocks):
    uniforms = np.random.RandomState(123).random_sample(12)
    uniform_raws = _printed(2.0 + 5.0 * uniforms, 4)
    uniform = search_streams(uniform_raws, blocks, n_trials=_trials(blocks, 12))
    assert uniform is not None
    assert uniform.distribution == "uniform"
    assert uniform.seed == 123
    assert uniform.a == pytest.approx(2.0, abs=1e-3)
    assert uniform.b == pytest.approx(5.0, abs=1e-3)

    draws = np.random.RandomState(42).standard_normal(12)
    integers = np.rint(100 + 15 * draws).astype(int)
    integer_raws = [str(int(value)) for value in integers]
    integer = search_streams(integer_raws, blocks, n_trials=_trials(blocks, 12))
    assert integer is not None
    assert integer.integer is True
    assert integer.seed == 42
    assert integer.distribution == "normal"
    assert integer.max_residual <= 0.5


def test_printed_precision_rejects_a_two_ulp_edit(blocks):
    draws = np.random.RandomState(42).standard_normal(12)
    raws = _printed(3.58 + 0.25 * draws, 2)
    found = search_streams(raws, blocks, n_trials=_trials(blocks, len(raws)))
    assert found is not None
    assert found.max_residual <= 0.01
    broken = list(raws)
    broken[3] = f"{float(broken[3]) + 0.02:.2f}"
    assert search_streams(broken, blocks, n_trials=_trials(blocks, len(broken))) is None


def test_negative_control_is_no_match(blocks):
    # Square roots of 2..13, printed to 3 decimals. Not a seeded stream.
    raws = _printed(np.sqrt(np.arange(2, 14)), 3)
    assert search_streams(raws, blocks, n_trials=_trials(blocks, len(raws))) is None
    label, evidence = _result(raws, disclosed=False)
    assert label == "no_match"
    assert "summary" in evidence
    for word in _BANNED:
        assert word not in evidence["summary"].casefold()


def test_full_seed_list_finds_numpy_seed_42():
    draws = np.random.RandomState(42).standard_normal(10)
    raws = _printed(draws, 5)
    blocks = build_blocks(default_seeds(), 32, names=["numpy_legacy:normal:even"])
    found = search_streams(raws, blocks, n_trials=_trials(blocks, len(raws)))
    assert found is not None
    assert found.seed == 42
    assert found.offset == 0
    reset_catalog()


def test_outcomes_and_the_public_sentence():
    draws = np.random.RandomState(42).standard_normal(12)
    raws = _printed(3.58 + 0.25 * draws, 5)
    try:
        use_seeds(SEEDS, LENGTH)
        undisclosed, evidence = rng_result(
            {
                "check": "rng_match",
                "source": "table",
                "location": "Table 1",
                "column": "VO2",
                "values": raws,
                "disclosed": False,
            }
        )
        disclosed, _ = rng_result(
            {
                "check": "rng_match",
                "source": "table",
                "location": "Table 1",
                "column": "VO2",
                "values": raws,
                "disclosed": True,
                "disclosure_quote": "points are jittered for display",
            }
        )
        short, short_evidence = rng_result(
            {"check": "rng_match", "values": raws[:7], "disclosed": False}
        )
    finally:
        reset_catalog()
    assert undisclosed == "rng_match_undisclosed"
    assert undisclosed in FLAG_LABELS
    assert evidence["summary"] == (
        "Values match the output of NumPy legacy np.random.randn with seed 42 "
        "(residual ≤ printed precision). "
        "No statement that these values were simulated was found."
    )
    for word in _BANNED:
        assert word not in evidence["summary"].casefold()
    assert disclosed == "rng_match_disclosed"
    assert disclosed in CLEAN_LABELS
    assert short == "not_applicable"
    assert short_evidence["reason"] == "fewer than 8 values"
    assert trial_count(12) >= 1


def test_fingerprint_agrees_on_the_same_values():
    left = {
        "check": "rng_match",
        "source": "table",
        "location": "Table 1",
        "column": "VO2",
        "values": ["3.50", "3.25"],
        "disclosed": False,
    }
    right = dict(left, location="table  1", column="vo2")
    assert fingerprint(left, "table") == fingerprint(right, "table")
    finer = dict(left, values=["3.50", "3.250"])
    assert fingerprint(left, "table") != fingerprint(finer, "table")
    other = dict(left, disclosed=True, disclosure_quote="simulated values")
    assert fingerprint(left, "table") != fingerprint(other, "table")
    assert canon_decimal("3.250") == "3.250"


def test_consensus_thresholds():
    now = datetime.now(timezone.utc)
    flag = [
        Touch("a", "fp", "rng_match_undisclosed", 4, "q", {}, now, "claude"),
        Touch("b", "fp", "rng_match_undisclosed", 4, "q", {}, now, "chatgpt"),
    ]
    assert decide(flag, clean_weight=5, flag_weight=8) is not None
    weak = [
        Touch("a", "fp", "rng_match_undisclosed", 2.5, "q", {}, now, "claude"),
        Touch("b", "fp", "rng_match_undisclosed", 2.5, "q", {}, now, "chatgpt"),
    ]
    assert decide(weak, clean_weight=5, flag_weight=8) is None
    clean = [
        Touch("b", "fp2", "rng_match_disclosed", 2.5, "q", {}, now, "claude"),
        Touch("c", "fp2", "rng_match_disclosed", 2.5, "q", {}, now, "chatgpt"),
    ]
    assert decide(clean, clean_weight=5, flag_weight=8) is not None
    none = [
        Touch("c", "fp3", "no_match", 2.5, "q", {}, now, "claude"),
        Touch("d", "fp3", "no_match", 2.5, "q", {}, now, "chatgpt"),
    ]
    assert decide(none, clean_weight=5, flag_weight=8).label == "no_match"


def test_csv_and_float_file_confirm_the_column():
    values = ["1.20", "1.50", "1.80", "2.10", "2.40", "2.70", "3.00", "3.30"]
    csv = "id,VO2\n" + "\n".join(f"{i},{value}" for i, value in enumerate(values, start=1))
    assert values_in_payload(csv.encode(), "VO2", values)
    assert not values_in_payload(csv.encode(), "VO2", values[:-1] + ["9.99"])
    raw = np.array([1.2, 1.5, 1.8, 2.1, 2.4, 2.7, 3.0, 3.3], dtype="<f8").tobytes()
    assert values_in_payload(b"\x00\x00" + raw, "VO2", values)


def test_no_match_counts_as_a_touch(client):
    from publicpapers.models import Submission
    from publicpapers.service import invalidate_public_stats, public_stats
    from sqlalchemy import select

    raws = _printed(np.sqrt(np.arange(2, 14)), 3)
    text = "Table 4. Length " + " ".join(raws)
    item_ids = add_paper(client, doi="10.9/rng-none", field="biology", texts=[("table", text)])
    make_user(client, "rng-none")
    invalidate_public_stats()
    session = client.app.state.Session()
    try:
        before = public_stats(session, cache_seconds=60)
    finally:
        session.close()
    use_seeds(SEEDS, LENGTH)
    try:
        submitted = lease_and_submit(
            client,
            "rng-none",
            item_ids[0],
            {
                "check": "rng_match",
                "source": "table",
                "location": "Table 4",
                "column": "Length",
                "values": raws,
                "disclosed": False,
            },
            text,
            label="no_match",
        )
        assert submitted.status_code == 200, submitted.text
    finally:
        reset_catalog()
    session = client.app.state.Session()
    try:
        stored = session.scalar(select(Submission).where(Submission.item_id == item_ids[0]))
        assert stored.server_label == "no_match"
        after = public_stats(session, cache_seconds=60)
    finally:
        session.close()
    assert after["items_checked"] == before["items_checked"] + 1
    assert after["touches"] == before["touches"] + 1
    assert after["touches_24h"] == before["touches_24h"] + 1


def test_column_missing_from_the_quote_has_its_own_code(client):
    raws = ["1.10", "1.20", "1.30", "1.40", "1.50", "1.60", "1.70", "1.80"]
    numbers = " ".join(raws)
    text = f"Table 2. {numbers} measured VO2"
    quote = f"Table 2. {numbers}"
    item_ids = add_paper(client, doi="10.9/rng-col", field="biology", texts=[("table", text)])
    make_user(client, "rng-col")
    submitted = lease_and_submit(
        client,
        "rng-col",
        item_ids[0],
        {
            "check": "rng_match",
            "source": "table",
            "location": "Table 2",
            "column": "VO2",
            "values": raws,
            "disclosed": False,
        },
        quote,
        label="no_match",
    )
    assert submitted.status_code == 422
    assert submitted.json()["error"] == "column_not_in_quote"


def test_file_url_must_be_public_https():
    with pytest.raises(Exception) as http_error:
        fetch_public_url("http://example.com/data.csv")
    assert http_error.value.code == "bad_file_url"
    with pytest.raises(Exception) as local_error:
        fetch_public_url("https://127.0.0.1/data.csv")
    assert local_error.value.code == "bad_file_url"


def test_submission_grounds_a_table_column(client):
    draws = np.random.RandomState(42).standard_normal(10)
    raws = _printed(3.58 + 0.25 * draws, 4)
    quoted = " ".join(raws)
    text = f"Table 1 VO2 measured in athletes {quoted}"
    item_ids = add_paper(client, doi="10.9/rng", field="biology", texts=[("table", text)])
    make_user(client, "rng-bot")
    use_seeds(SEEDS, LENGTH)
    try:
        submitted = lease_and_submit(
            client,
            "rng-bot",
            item_ids[0],
            {
                "check": "rng_match",
                "source": "table",
                "location": "Table 1",
                "column": "VO2",
                "values": raws,
                "disclosed": False,
            },
            text,
            label="rng_match_undisclosed",
        )
        assert submitted.status_code == 200, submitted.text
        from publicpapers.models import Submission
        from sqlalchemy import select

        session = client.app.state.Session()
        try:
            stored = session.scalar(select(Submission).where(Submission.item_id == item_ids[0]))
            assert stored.server_label == "rng_match_undisclosed"
            assert "NumPy legacy np.random.randn" in stored.server_evidence["summary"]
            assert "seed 42" in stored.server_evidence["summary"]
        finally:
            session.close()
    finally:
        reset_catalog()


def _result(raws: list[str], *, disclosed: bool) -> tuple[str, dict]:
    try:
        use_seeds(SEEDS, LENGTH)
        return rng_result(
            {
                "check": "rng_match",
                "source": "table",
                "location": "Table 1",
                "column": "VO2",
                "values": raws,
                "disclosed": disclosed,
            }
        )
    finally:
        reset_catalog()

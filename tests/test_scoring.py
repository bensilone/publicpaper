from datetime import datetime, timedelta, timezone

from publicpapers.labels import CONSISTENT, STATISTICALLY_IMPOSSIBLE
from publicpapers.scoring import (
    Decision,
    Person,
    Touch,
    decide,
    new_account_cluster_ids,
    same_day_groups,
    touch_weight,
)

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
OLD = datetime(2018, 1, 1, tzinfo=timezone.utc)
YOUNG = datetime(2026, 5, 28, tzinfo=timezone.utc)


_FAMILIES = ("claude", "chatgpt", "grok", "gemini", "deepseek")


def _touch(i, *, label=CONSISTENT, weight=1.0, fingerprint="a", quote="q", model_family=None):
    family = _FAMILIES[i % len(_FAMILIES)] if model_family is None else model_family
    return Touch(
        contributor_id=f"c{i}",
        fingerprint=fingerprint,
        label=label,
        weight=weight,
        quote=quote,
        evidence={"check": "grim"},
        created_at=NOW + timedelta(minutes=i),
        model_family=family,
    )


def test_launch_defaults_need_three_clean_touches_and_five_for_a_flag(monkeypatch):
    """Code defaults are the consensus bar. Env can override them. Discovery queue stays at 3."""
    from publicpapers.config import (
        CLEAN_PASS_WEIGHT,
        FLAG_WEIGHT,
        FLAG_WEIGHT_MAX,
        FLAG_WEIGHT_MIN,
        Settings,
    )
    from publicpapers.discovery import AGREE_TO_QUEUE

    assert AGREE_TO_QUEUE == 3
    monkeypatch.delenv("PUBLICPAPERS_CLEAN_PASS_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_FLAG_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_MIN_MODEL_FAMILIES", raising=False)
    settings = Settings()
    assert settings.clean_pass_weight == CLEAN_PASS_WEIGHT == 3
    assert settings.flag_weight == FLAG_WEIGHT == 5
    assert settings.min_model_families == 2
    assert FLAG_WEIGHT_MIN == 4
    assert FLAG_WEIGHT_MAX == 7
    assert FLAG_WEIGHT_MIN <= settings.flag_weight <= FLAG_WEIGHT_MAX
    assert decide([_touch(i) for i in range(2)], clean_weight=3, flag_weight=5) is None
    assert decide([_touch(i) for i in range(3)], clean_weight=3, flag_weight=5) is not None
    flags = [_touch(i, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag") for i in range(4)]
    assert decide(flags, clean_weight=3, flag_weight=5) is None
    flags.append(_touch(4, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag"))
    assert decide(flags, clean_weight=3, flag_weight=5).label == STATISTICALLY_IMPOSSIBLE
    assert decide(flags[:4], clean_weight=3, flag_weight=FLAG_WEIGHT_MIN) is not None
    assert decide(flags[:3], clean_weight=3, flag_weight=FLAG_WEIGHT_MIN) is None
    monkeypatch.setenv("PUBLICPAPERS_CLEAN_PASS_WEIGHT", "9")
    monkeypatch.setenv("PUBLICPAPERS_FLAG_WEIGHT", "14")
    monkeypatch.setenv("PUBLICPAPERS_MIN_MODEL_FAMILIES", "3")
    overridden = Settings()
    assert overridden.clean_pass_weight == 9
    assert overridden.flag_weight == 14
    assert overridden.min_model_families == 3


def test_three_full_weights_confirm_a_clean_pass_and_two_do_not():
    from publicpapers.labels import NOT_APPLICABLE

    assert decide([_touch(i) for i in range(3)], clean_weight=3, flag_weight=5) is not None
    assert decide([_touch(i) for i in range(2)], clean_weight=3, flag_weight=5) is None
    clean = [_touch(i, label=NOT_APPLICABLE, fingerprint="na") for i in range(3)]
    assert decide(clean, clean_weight=3, flag_weight=5).label == NOT_APPLICABLE
    assert decide(clean[:2], clean_weight=3, flag_weight=5) is None


def test_five_full_weights_confirm_a_flag_and_four_do_not():
    flags = [_touch(i, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag") for i in range(4)]
    assert decide(flags, clean_weight=3, flag_weight=5) is None
    flags.append(_touch(4, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag"))
    decision = decide(flags, clean_weight=3, flag_weight=5)
    assert isinstance(decision, Decision)
    assert decision.label == STATISTICALLY_IMPOSSIBLE
    assert decision.supporters == 5


def test_flag_uses_the_higher_threshold():
    flags = [
        _touch(i, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag") for i in range(7)
    ]
    assert decide(flags, clean_weight=5, flag_weight=8) is None
    flags.append(_touch(7, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag"))
    decision = decide(flags, clean_weight=5, flag_weight=8)
    assert isinstance(decision, Decision)
    assert decision.label == STATISTICALLY_IMPOSSIBLE
    assert decision.supporters == 8


def test_thresholds_are_configurable():
    touches = [_touch(i, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag") for i in range(7)]
    assert decide(touches, clean_weight=5, flag_weight=7) is not None


def test_a_tie_does_not_confirm():
    mixed = [_touch(i, fingerprint="a") for i in range(5)]
    mixed += [_touch(i + 10, fingerprint="b", quote="other") for i in range(5)]
    assert decide(mixed, clean_weight=5, flag_weight=8) is None


def test_weight_reaches_one_for_an_old_accurate_account_and_not_for_a_new_one():
    full = touch_weight(
        github_created_at=OLD,
        now=NOW,
        test_correct=3,
        test_total=3,
        clustered=False,
    )
    assert full == 1.0
    fresh = touch_weight(
        github_created_at=YOUNG,
        now=NOW,
        test_correct=3,
        test_total=3,
        clustered=False,
    )
    assert fresh < 0.3
    uncalibrated = touch_weight(
        github_created_at=OLD,
        now=NOW,
        test_correct=0,
        test_total=0,
        clustered=False,
    )
    assert uncalibrated == 0.5
    inaccurate = touch_weight(
        github_created_at=OLD,
        now=NOW,
        test_correct=0,
        test_total=4,
        clustered=False,
    )
    assert inaccurate == 0.25
    assert (
        touch_weight(
            github_created_at=OLD,
            now=NOW,
            test_correct=3,
            test_total=3,
            clustered=True,
        )
        == 0.0
    )


_AGE_BOUNDARIES = (
    (0.0, 0.2),
    (29.9, 0.2),
    (30.0, 0.4),
    (89.9, 0.4),
    (90.0, 0.6),
    (179.9, 0.6),
    (180.0, 0.8),
    (364.9, 0.8),
    (365.0, 1.0),
    (730.0, 1.0),
    (800.0, 1.0),
)


def _weight_at(age_days, *, test_correct, test_total, clustered=False):
    return touch_weight(
        github_created_at=NOW - timedelta(days=age_days),
        now=NOW,
        test_correct=test_correct,
        test_total=test_total,
        clustered=clustered,
    )


def test_touch_weight_age_tiers_at_boundaries_when_uncalibrated():
    for age_days, age_factor in _AGE_BOUNDARIES:
        weight = _weight_at(age_days, test_correct=0, test_total=0)
        assert weight == age_factor * 0.5
        weight = _weight_at(age_days, test_correct=1, test_total=2)
        assert weight == age_factor * 0.5


def test_touch_weight_age_tiers_at_boundaries_when_calibrated():
    for age_days, age_factor in _AGE_BOUNDARIES:
        perfect = _weight_at(age_days, test_correct=3, test_total=3)
        assert perfect == min(1.0, age_factor * 1.0)
        mixed = _weight_at(age_days, test_correct=2, test_total=4)
        accuracy = 0.25 + 0.75 * (2 / 4)
        assert mixed == min(1.0, age_factor * accuracy)
        none_correct = _weight_at(age_days, test_correct=0, test_total=4)
        assert none_correct == min(1.0, age_factor * 0.25)


def test_touch_weight_clustered_accounts_are_zero_at_every_age_tier():
    for age_days, _age_factor in _AGE_BOUNDARIES:
        assert _weight_at(age_days, test_correct=0, test_total=0, clustered=True) == 0.0
        assert _weight_at(age_days, test_correct=3, test_total=3, clustered=True) == 0.0
        assert _weight_at(age_days, test_correct=2, test_total=4, clustered=True) == 0.0


def test_five_new_accounts_do_not_clear_a_clean_pass():
    weight = touch_weight(
        github_created_at=YOUNG,
        now=NOW,
        test_correct=3,
        test_total=3,
        clustered=False,
    )
    touches = [_touch(i, weight=weight) for i in range(5)]
    assert decide(touches, clean_weight=5, flag_weight=8) is None


def test_new_account_cluster_is_zeroed_and_same_day_old_accounts_are_only_grouped():
    people = [
        Person(f"n{i}", YOUNG + timedelta(hours=i), NOW - timedelta(hours=2))
        for i in range(4)
    ]
    clustered = new_account_cluster_ids(
        people,
        now=NOW,
        min_accounts=4,
        new_account_age=timedelta(days=30),
    )
    assert clustered == {person.contributor_id for person in people}

    veterans = [
        Person(f"v{i}", datetime(2014, 3, 1, tzinfo=timezone.utc) + timedelta(hours=i), OLD)
        for i in range(4)
    ]
    assert (
        new_account_cluster_ids(
            veterans,
            now=NOW,
            min_accounts=4,
            new_account_age=timedelta(days=30),
        )
        == set()
    )
    groups = same_day_groups(veterans, window=timedelta(hours=24), min_accounts=4)
    assert groups == [{person.contributor_id for person in veterans}]


def test_zero_weight_cluster_cannot_confirm_even_at_a_low_threshold():
    touches = [_touch(i, weight=0.0) for i in range(10)]
    assert decide(touches, clean_weight=0.1, flag_weight=0.1) is None

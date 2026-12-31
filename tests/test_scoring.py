from datetime import datetime, timedelta, timezone

from publicpapers.labels import CONSISTENT, REFERENCE_UNRESOLVED, STATISTICALLY_IMPOSSIBLE
from publicpapers.scoring import (
    Decision,
    Person,
    Touch,
    cap_young_account_weights,
    agreement_factor,
    decide,
    hidden_test_factor,
    new_account_cluster_ids,
    reliability_factor,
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


def test_launch_defaults_need_three_clean_touches_and_four_for_a_flag(monkeypatch):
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
    monkeypatch.delenv("PUBLICPAPERS_YOUNG_ACCOUNT_ITEM_WEIGHT_CAP", raising=False)
    settings = Settings()
    assert settings.clean_pass_weight == CLEAN_PASS_WEIGHT == 3
    assert settings.flag_weight == FLAG_WEIGHT == 4
    assert settings.min_model_families == 2
    assert settings.test_item_rate == 0.1
    assert settings.agreement_weighting is False
    assert settings.leaderboard_quality_rank is False
    assert settings.young_account_item_weight_cap == 2.0
    assert settings.cluster_min_accounts == 4
    assert settings.cluster_window_hours == 24
    assert settings.new_account_days == 30
    assert FLAG_WEIGHT_MIN == 4
    assert FLAG_WEIGHT_MAX == 7
    assert FLAG_WEIGHT_MIN <= settings.flag_weight <= FLAG_WEIGHT_MAX
    assert decide([_touch(i) for i in range(2)], clean_weight=3, flag_weight=4) is None
    assert decide([_touch(i) for i in range(3)], clean_weight=3, flag_weight=4) is not None
    flags = [_touch(i, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag") for i in range(3)]
    assert decide(flags, clean_weight=3, flag_weight=4) is None
    flags.append(_touch(3, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag"))
    assert decide(flags, clean_weight=3, flag_weight=4).label == STATISTICALLY_IMPOSSIBLE
    assert decide(flags[:4], clean_weight=3, flag_weight=FLAG_WEIGHT_MIN) is not None
    assert decide(flags[:3], clean_weight=3, flag_weight=FLAG_WEIGHT_MIN) is None
    monkeypatch.setenv("PUBLICPAPERS_CLEAN_PASS_WEIGHT", "9")
    monkeypatch.setenv("PUBLICPAPERS_FLAG_WEIGHT", "14")
    monkeypatch.setenv("PUBLICPAPERS_MIN_MODEL_FAMILIES", "3")
    monkeypatch.setenv("PUBLICPAPERS_YOUNG_ACCOUNT_ITEM_WEIGHT_CAP", "1.5")
    overridden = Settings()
    assert overridden.clean_pass_weight == 9
    assert overridden.flag_weight == 14
    assert overridden.min_model_families == 3
    assert overridden.young_account_item_weight_cap == 1.5


def test_three_full_weights_confirm_a_clean_pass_and_two_do_not():
    from publicpapers.labels import NOT_APPLICABLE

    assert decide([_touch(i) for i in range(3)], clean_weight=3, flag_weight=4) is not None
    assert decide([_touch(i) for i in range(2)], clean_weight=3, flag_weight=4) is None
    clean = [_touch(i, label=NOT_APPLICABLE, fingerprint="na") for i in range(3)]
    assert decide(clean, clean_weight=3, flag_weight=4).label == NOT_APPLICABLE
    assert decide(clean[:2], clean_weight=3, flag_weight=4) is None


def test_four_full_weights_confirm_a_flag_and_three_do_not():
    flags = [_touch(i, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag") for i in range(3)]
    assert decide(flags, clean_weight=3, flag_weight=4) is None
    flags.append(_touch(3, label=STATISTICALLY_IMPOSSIBLE, fingerprint="flag"))
    decision = decide(flags, clean_weight=3, flag_weight=4)
    assert isinstance(decision, Decision)
    assert decision.label == STATISTICALLY_IMPOSSIBLE
    assert decision.supporters == 4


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
    assert fresh == 0.7
    uncalibrated = touch_weight(
        github_created_at=OLD,
        now=NOW,
        test_correct=0,
        test_total=0,
        clustered=False,
    )
    assert uncalibrated == 0.75
    inaccurate = touch_weight(
        github_created_at=OLD,
        now=NOW,
        test_correct=0,
        test_total=4,
        clustered=False,
    )
    assert inaccurate == 0.625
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
    (0.0, 0.5),
    (29.9, 0.5),
    (30.0, 0.8),
    (89.9, 0.8),
    (90.0, 1.0),
    (179.9, 1.0),
    (180.0, 1.0),
    (364.9, 1.0),
    (365.0, 1.0),
    (730.0, 1.0),
    (800.0, 1.0),
)


def _age_factor(age_days, test_correct, test_total):
    if age_days < 30:
        if test_total >= 3 and test_correct * 5 >= test_total * 4:
            return 0.7
        return 0.5
    if age_days < 90:
        return 0.8
    return 1.0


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
        assert weight == age_factor * 0.75
        weight = _weight_at(age_days, test_correct=1, test_total=2)
        assert weight == age_factor * 0.75


def test_touch_weight_age_tiers_at_boundaries_when_calibrated():
    for age_days, _base_age_factor in _AGE_BOUNDARIES:
        perfect = _weight_at(age_days, test_correct=3, test_total=3)
        assert perfect == min(1.0, _age_factor(age_days, 3, 3) * 1.0)
        mixed = _weight_at(age_days, test_correct=2, test_total=4)
        accuracy = 0.25 + 0.75 * (2 / 4)
        reliability = (accuracy + 1.0) / 2.0
        assert mixed == min(1.0, _age_factor(age_days, 2, 4) * reliability)
        none_correct = _weight_at(age_days, test_correct=0, test_total=4)
        assert none_correct == min(1.0, _age_factor(age_days, 0, 4) * 0.625)

def test_under_30_day_age_weight_rises_to_0_7_after_three_hidden_items_at_80_percent():
    from publicpapers.scoring import account_age_factor

    young = NOW - timedelta(days=10)
    # Exactly 3 items at 80% or better qualifies. 3/3 is 100%.
    assert account_age_factor(young, NOW, test_correct=3, test_total=3) == 0.7
    assert _weight_at(10, test_correct=3, test_total=3) == 0.7
    # Exactly 80% also qualifies.
    assert account_age_factor(young, NOW, test_correct=4, test_total=5) == 0.7
    # 2 items, even at 100%, stay at 0.5.
    assert account_age_factor(young, NOW, test_correct=2, test_total=2) == 0.5
    assert _weight_at(10, test_correct=2, test_total=2) == 0.5 * 0.75
    # 79% does not qualify, even with 3 or more items.
    assert account_age_factor(young, NOW, test_correct=79, test_total=100) == 0.5
    # 30 days and older ignore the hidden-item boost.
    month = NOW - timedelta(days=30)
    assert account_age_factor(month, NOW, test_correct=3, test_total=3) == 0.8
    ninety = NOW - timedelta(days=90)
    assert account_age_factor(ninety, NOW, test_correct=0, test_total=0) == 1.0


def test_touch_weight_reviewed_abuse_accounts_are_zero_at_every_age_tier():
    for age_days, _age_factor in _AGE_BOUNDARIES:
        assert _weight_at(age_days, test_correct=0, test_total=0, clustered=True) == 0.0
        assert _weight_at(age_days, test_correct=3, test_total=3, clustered=True) == 0.0
        assert _weight_at(age_days, test_correct=2, test_total=4, clustered=True) == 0.0


def test_no_hidden_tests_gives_reliability_0_75():
    assert reliability_factor(test_correct=0, test_total=0) == 0.75
    assert (
        touch_weight(
            github_created_at=OLD,
            now=NOW,
            test_correct=0,
            test_total=0,
            clustered=False,
        )
        == 0.75
    )


def test_under_20_items_gives_agreement_factor_of_1():
    assert agreement_factor(0.1, 19) == 1.0
    assert agreement_factor(None, 0) == 1.0
    assert agreement_factor(0.6, 5) == 1.0


def test_seventy_percent_agreement_gives_factor_of_1():
    assert agreement_factor(0.70, 20) == 1.0
    assert agreement_factor(0.85, 40) == 1.0
    assert agreement_factor(1.0, 20) == 1.0


def test_sixty_percent_agreement_follows_the_formula():
    assert agreement_factor(0.60, 20) == 0.25 + 0.75 * 0.60
    assert agreement_factor(0.60, 20) == 0.70


def test_reliability_is_the_average_of_hidden_test_and_agreement_factors():
    hidden = hidden_test_factor(3, 4)
    agreed = agreement_factor(0.60, 20)
    assert hidden == 0.25 + 0.75 * (3 / 4)
    assert agreed == 0.70
    assert reliability_factor(
        test_correct=3,
        test_total=4,
        agreement_rate=0.60,
        agreement_items=20,
    ) == (hidden + agreed) / 2.0
    assert reliability_factor(
        test_correct=2,
        test_total=2,
        agreement_rate=0.60,
        agreement_items=20,
    ) == (0.5 + 0.70) / 2.0
    # Hidden-test formula stays 0.5 until 3 scored tests.
    assert hidden_test_factor(1, 2) == 0.5
    assert hidden_test_factor(3, 3) == 1.0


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


def test_five_young_accounts_on_one_item_are_capped_at_2_combined():
    young_ids = {f"c{i}" for i in range(5)}
    touches = [_touch(i, weight=0.5) for i in range(5)]
    assert sum(touch.weight for touch in touches) == 2.5
    capped = cap_young_account_weights(touches, young_ids, 2.0)
    assert sum(touch.weight for touch in capped) == 2.0
    assert all(abs(touch.weight - 0.4) < 1e-12 for touch in capped)
    veterans = [_touch(i + 10, weight=1.0) for i in range(3)]
    mixed = cap_young_account_weights(touches + veterans, young_ids, 2.0)
    young_sum = sum(touch.weight for touch in mixed if touch.contributor_id in young_ids)
    veteran_sum = sum(touch.weight for touch in mixed if touch.contributor_id not in young_ids)
    assert young_sum == 2.0
    assert veteran_sum == 3.0


def test_new_account_cluster_is_detected_and_same_day_old_accounts_are_only_grouped():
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


def test_one_disagreeing_label_does_not_discard_the_same_extraction():
    touches = [_touch(i, fingerprint="ref") for i in range(6)]
    touches.append(_touch(6, label=REFERENCE_UNRESOLVED, fingerprint="ref"))
    decision = decide(touches, clean_weight=3, flag_weight=4)
    assert isinstance(decision, Decision)
    assert decision.label == CONSISTENT
    assert decision.fingerprint == "ref"
    assert decision.supporters == 6
    assert decision.weight == 6
    assert "c6" not in decision.contributor_ids


def test_mixed_label_tie_on_the_same_fingerprint_does_not_confirm():
    tied = [_touch(i, fingerprint="ref") for i in range(3)]
    tied += [_touch(i + 10, label=REFERENCE_UNRESOLVED, fingerprint="ref") for i in range(3)]
    assert decide(tied, clean_weight=3, flag_weight=4) is None
    equal_runner_up = [_touch(i, fingerprint="ref") for i in range(4)]
    equal_runner_up += [
        _touch(i + 10, label=REFERENCE_UNRESOLVED, fingerprint="ref") for i in range(4)
    ]
    assert decide(equal_runner_up, clean_weight=3, flag_weight=4) is None


def test_mixed_label_higher_flag_group_confirms_when_it_clears_four():
    touches = [_touch(i, fingerprint="ref") for i in range(3)]
    touches += [_touch(i + 10, label=REFERENCE_UNRESOLVED, fingerprint="ref") for i in range(4)]
    decision = decide(touches, clean_weight=3, flag_weight=4)
    assert isinstance(decision, Decision)
    assert decision.label == REFERENCE_UNRESOLVED
    assert decision.supporters == 4


def test_mixed_label_single_model_family_does_not_confirm():
    touches = [_touch(i, fingerprint="ref", model_family="claude-sonnet-4") for i in range(6)]
    touches.append(
        _touch(6, label=REFERENCE_UNRESOLVED, fingerprint="ref", model_family="gpt-5")
    )
    assert decide(touches, clean_weight=3, flag_weight=4) is None


def test_mixed_label_flag_still_needs_weight_four():
    short = [_touch(i, label=REFERENCE_UNRESOLVED, fingerprint="ref") for i in range(3)]
    short.append(_touch(3, fingerprint="ref"))
    assert decide(short, clean_weight=3, flag_weight=4) is None
    ready = [_touch(i, label=REFERENCE_UNRESOLVED, fingerprint="ref") for i in range(4)]
    ready.append(_touch(4, fingerprint="ref"))
    decision = decide(ready, clean_weight=3, flag_weight=4)
    assert isinstance(decision, Decision)
    assert decision.label == REFERENCE_UNRESOLVED
    assert decision.supporters == 4
    assert decision.weight == 4


def test_latest_submission_still_wins_when_labels_on_one_extraction_disagree():
    touches = [_touch(i, fingerprint="ref") for i in range(6)]
    earlier = _touch(6, label=REFERENCE_UNRESOLVED, fingerprint="ref")
    later = Touch(
        contributor_id=earlier.contributor_id,
        fingerprint="ref",
        label=CONSISTENT,
        weight=1.0,
        quote="q",
        evidence={"check": "reference"},
        created_at=earlier.created_at + timedelta(minutes=1),
        model_family=earlier.model_family,
    )
    decision = decide(touches + [earlier, later], clean_weight=3, flag_weight=4)
    assert decision is not None
    assert decision.label == CONSISTENT
    assert decision.supporters == 7

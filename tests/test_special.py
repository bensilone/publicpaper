"""Critical values for the distribution tails. Tolerance is absolute on p."""

import pytest

from publicpapers.checks.special import (
    chi2_survival,
    f_survival,
    normal_two_tailed,
    student_t_two_tailed,
)

# Published upper-tail critical values. At the critical point, p is 0.05
# (two-tailed for z and t, upper tail for chi-square and F).
CRITICALS = [
    (normal_two_tailed, (1.959963984540054,), 0.05),
    (student_t_two_tailed, (2.2281388519862735, 10), 0.05),
    (student_t_two_tailed, (2.042272456301237, 30), 0.05),
    (chi2_survival, (3.841458820694124, 1), 0.05),
    (chi2_survival, (11.070497693516351, 5), 0.05),
    (f_survival, (4.964602743730714, 1, 10), 0.05),
    (f_survival, (3.315829501273096, 2, 30), 0.05),
]


@pytest.mark.parametrize("fn,args,expected", CRITICALS)
def test_critical_values(fn, args, expected):
    assert fn(*args) == pytest.approx(expected, abs=1e-6)


def test_larger_statistic_is_smaller_p():
    assert student_t_two_tailed(4.0, 18) < student_t_two_tailed(1.0, 18)
    assert chi2_survival(10, 3) < chi2_survival(1, 3)
    assert f_survival(8, 2, 20) < f_survival(1, 2, 20)

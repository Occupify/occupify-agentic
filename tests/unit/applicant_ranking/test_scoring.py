from app.features.applicant_ranking.scoring import (
    compute_applicant_score,
    compute_budget_score,
    compute_timeline_score,
)


def test_budget_and_timeline_scores():
    assert compute_budget_score(None, 20_000_000, 40_000_000) is None
    assert compute_budget_score(35_000_000, 20_000_000, 40_000_000) == 1.0
    assert compute_budget_score(45_000_000, 20_000_000, 40_000_000) == 0.5
    assert compute_budget_score(60_000_000, 20_000_000, 40_000_000) == 0.0

    assert compute_timeline_score(None, 4.0) is None
    assert compute_timeline_score(6.0, 4.0) == 1.0
    assert compute_timeline_score(3.0, 4.0) == 0.5
    assert compute_timeline_score(1.0, 4.0) == 0.0


def test_compute_applicant_score_plain_vs_commercial():
    # Plain CV (no budget/timeline) -> uses 0.60*r + 0.30*c + 0.10*e
    score_plain, fits_plain, bd_plain = compute_applicant_score(r=0.8, c=0.9, e=1.0)
    assert score_plain == 85
    assert fits_plain is True
    assert set(bd_plain.keys()) == {"rerank", "skill_coverage", "experience"}

    # With budget/timeline -> over-budget applicant scores lower than in-budget twin
    s_in, fits_in, bd_in = compute_applicant_score(r=0.8, c=0.9, e=1.0, b=1.0, t=1.0)
    s_over, fits_over, bd_over = compute_applicant_score(r=0.8, c=0.9, e=1.0, b=0.0, t=0.0)
    assert s_in > s_over
    assert fits_in is True
    assert "budget" in bd_in and "timeline" in bd_over

    # Below threshold -> fits=False
    s_low, fits_low, _ = compute_applicant_score(r=0.1, c=0.0, e=0.0)
    assert s_low < 45
    assert fits_low is False

    # Zero skill coverage (NO_MATCH) must never be marked fits=True even if budget/timeline=1.0
    s_zero_skill, fits_zero_skill, _ = compute_applicant_score(r=0.6, c=0.0, e=0.8, b=1.0, t=1.0)
    assert s_zero_skill >= 45
    assert fits_zero_skill is False

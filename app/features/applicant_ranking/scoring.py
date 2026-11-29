from app.features.job_match.scoring import compute_experience_score

UC3_SCORING_VERSION = "uc3-v1"
FIT_THRESHOLD = 0.45


def compute_budget_score(
    proposed_budget: float | None,
    budget_min: float | None,
    budget_max: float | None,
) -> float | None:
    """Computes budget alignment score b in [0.0, 1.0], or None if applicant gave no budget."""
    if proposed_budget is None:
        return None
    if budget_max is None and budget_min is None:
        return 1.0
    upper = float(budget_max) if budget_max is not None else float(budget_min or 0.0)
    if upper <= 0:
        return 1.0
    if proposed_budget <= upper:
        return 1.0
    over_ratio = (proposed_budget - upper) / upper
    if over_ratio <= 0.20:
        return 0.5
    return 0.0


def compute_timeline_score(
    proposed_hours_per_day: float | None,
    job_hours_per_day: float | None,
) -> float | None:
    """Computes timeline/availability alignment score t in [0.0, 1.0], or None if unspecified."""
    if proposed_hours_per_day is None:
        return None
    if job_hours_per_day is None or job_hours_per_day <= 0:
        return 1.0
    if proposed_hours_per_day >= job_hours_per_day:
        return 1.0
    ratio = proposed_hours_per_day / job_hours_per_day
    if ratio >= 0.75:
        return 0.5
    return 0.0


def compute_applicant_score(
    r: float | None,
    c: float,
    e: float,
    b: float | None = None,
    t: float | None = None,
    reranker_available: bool = True,
) -> tuple[int, bool, dict[str, float]]:
    """Computes deterministic UC3 applicant fit score (0..100) and fit flag (S >= 0.45).

    - When neither budget (b) nor timeline (t) is provided (plain CV uploads):
      Normal:   S = 0.60*r + 0.30*c + 0.10*e
      Degraded: S = (0.30*c + 0.10*e) / 0.40
    - When budget or timeline is provided:
      Normal:   S = 0.45*r + 0.30*c + 0.10*e + 0.10*b_eff + 0.05*t_eff
      Degraded: S = (0.30*c + 0.10*e + 0.10*b_eff + 0.05*t_eff) / 0.55
    """
    has_commercial = (b is not None) or (t is not None)
    use_r = reranker_available and (r is not None)

    if not has_commercial:
        if use_r:
            s = 0.60 * float(r) + 0.30 * c + 0.10 * e
        else:
            s = (0.30 * c + 0.10 * e) / 0.40
        breakdown = {
            "rerank": round(float(r), 4) if use_r else 0.0,
            "skill_coverage": round(c, 4),
            "experience": round(e, 4),
        }
    else:
        b_eff = float(b) if b is not None else 1.0
        t_eff = float(t) if t is not None else 1.0
        if use_r:
            s = 0.45 * float(r) + 0.30 * c + 0.10 * e + 0.10 * b_eff + 0.05 * t_eff
        else:
            s = (0.30 * c + 0.10 * e + 0.10 * b_eff + 0.05 * t_eff) / 0.55
        breakdown = {
            "rerank": round(float(r), 4) if use_r else 0.0,
            "skill_coverage": round(c, 4),
            "experience": round(e, 4),
            "budget": round(b_eff, 4),
            "timeline": round(t_eff, 4),
        }

    s_clamped = max(0.0, min(1.0, round(s, 6)))
    match_score = round(s_clamped * 100.0)
    # Require both minimum composite score AND at least minimal skill coverage (>= 0.15)
    # so zero-skill-match (NO_MATCH) applicants are never marked as fitting due to budget/timeline alone.
    fits = (s_clamped >= FIT_THRESHOLD) and (c >= 0.15)
    return match_score, fits, breakdown


__all__ = [
    "FIT_THRESHOLD",
    "UC3_SCORING_VERSION",
    "compute_applicant_score",
    "compute_budget_score",
    "compute_experience_score",
    "compute_timeline_score",
]

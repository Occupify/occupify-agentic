"""Frozen #72 V1 evaluation evidence is archival after SRS retirement.

Keep original files/artifacts intact; these modules require the removed runtime
and must not be collected as supported V2 regression tests or executed here.
"""

collect_ignore = [
    "uc5_baseline",
    "test_uc5_eval_infrastructure.py",
    "test_uc5_comparison.py",
    "test_uc5_retry_history.py",
]

from evals.uc5.compare import compare


async def test_comparison_reproduces_identical_state_scenarios_and_known_baseline_gap():
    report = await compare()
    assert report["mode"] == "scripted_offline"
    previous = {row["scenario"]: row for row in report["results"] if row["approach"] == "previous"}
    current = {
        row["scenario"]: row for row in report["results"] if row["approach"] == "agent_tools"
    }
    assert previous.keys() == current.keys()
    assert len(current) == 6
    assert all(row["expected_state_pass"] for row in current.values())
    assert not previous["vietnamese_review"]["expected_state_pass"]
    assert all(
        row["expected_state_pass"] for name, row in previous.items() if name != "vietnamese_review"
    )
    for name in ("english_intake", "numbered_vietnamese_answers", "react_to_vue"):
        assert previous[name]["requirements"] == current[name]["requirements"]
    assert current["numbered_vietnamese_answers"]["analysis_calls_after_direct_answers"] == 0
    assert previous["numbered_vietnamese_answers"]["analysis_calls_after_direct_answers"] == 1

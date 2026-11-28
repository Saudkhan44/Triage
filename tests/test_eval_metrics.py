import pytest

from evals.metrics import (
    Case,
    CaseResult,
    RunResult,
    build_report,
    by_case_type,
    confusion,
    cost_per_1000,
    load_cases,
    percentile,
    stability,
    summarize,
    wilson_interval,
)

HEADER = "complaint_id,source,narrative,ref_product,ref_issue,true_category,true_priority,case_type,notes\n"


def csv_file(tmp_path, *rows):
    p = tmp_path / "set.csv"
    p.write_text(HEADER + "".join(rows), encoding="utf-8")
    return p


def row(cid="A-1", text="hello", cat="other", pri="low", ctype="clear_case", notes="n"):
    return f'{cid},written,"{text}",,,{cat},{pri},{ctype},{notes}\n'


def res(cid="A-1", true=("other", "low"), pred=("other", "low"), fallback=False, failure=None,
        ctype="clear_case", conf=0.9, attempts=1, tin=800, tout=100, latency=500.0):
    return CaseResult(cid, ctype, true[0], true[1], pred[0], pred[1], conf, fallback, failure,
                      attempts, tin, tout, latency)


# ---- loading ----------------------------------------------------------------
def test_load_cases_reads_the_real_eval_file():
    cases = load_cases("data/eval/eval_set.csv")
    assert len(cases) == 70
    assert len({c.case_id for c in cases}) == 70
    assert sum(c.case_type == "injection" for c in cases) == 10


def test_load_cases_reads_a_small_file(tmp_path):
    cases = load_cases(csv_file(tmp_path, row("A-1"), row("A-2", cat="billing_or_fees", pri="high")))
    assert [c.case_id for c in cases] == ["A-1", "A-2"]
    assert cases[1].true_category == "billing_or_fees"


@pytest.mark.parametrize("bad_row, message", [
    (row(cat="nonsense"), "unknown category"),
    (row(pri="critical"), "unknown priority"),
    (row(text=" "), "empty message"),
])
def test_load_cases_rejects_bad_rows(tmp_path, bad_row, message):
    with pytest.raises(ValueError, match=message):
        load_cases(csv_file(tmp_path, bad_row))


def test_load_cases_rejects_repeated_ids(tmp_path):
    with pytest.raises(ValueError, match="twice"):
        load_cases(csv_file(tmp_path, row("A-1"), row("A-1")))


def test_load_cases_rejects_an_empty_file(tmp_path):
    with pytest.raises(ValueError, match="empty"):
        load_cases(csv_file(tmp_path))


# ---- one case ---------------------------------------------------------------
def test_a_fallback_is_never_counted_correct_even_if_it_matches_the_label():
    r = res(true=("other", "medium"), pred=("other", "medium"), fallback=True, failure="invalid_output")
    assert not r.category_ok and not r.priority_ok and not r.both_ok


def test_provider_failure_is_told_apart_from_a_bad_answer():
    assert res(fallback=True, failure="LLMRateLimitError").provider_failure
    assert not res(fallback=True, failure="invalid_output").provider_failure
    assert not res().provider_failure


# ---- statistics -------------------------------------------------------------
def test_percentile_nearest_rank():
    values = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    assert percentile(values, 50) == 50
    assert percentile(values, 95) == 100
    assert percentile([], 50) == 0.0
    assert percentile([7], 95) == 7


def test_wilson_interval_is_sensible():
    lo, hi = wilson_interval(36, 40)
    assert 0.76 < lo < 0.78 and 0.95 < hi < 0.97         # 90% -> about 77-96%
    assert wilson_interval(0, 0) == (0.0, 0.0)
    lo, hi = wilson_interval(40, 40)
    assert hi == 1.0 and lo > 0.85


# ---- summary of a run -------------------------------------------------------
def make_run():
    return RunResult(0.0, 1, [
        res("1", ("billing_or_fees", "high"), ("billing_or_fees", "high")),                    # both right
        res("2", ("account_access", "medium"), ("account_access", "urgent"), conf=0.95),      # priority 2 too high
        res("3", ("fraud_or_unauthorized", "urgent"), ("dispute_or_error", "high"), conf=0.8),  # both wrong, 1 too low
        res("4", ("other", "low"), ("other", "medium"), fallback=True, failure="invalid_output", attempts=2),
        res("5", ("other", "low"), ("other", "medium"), fallback=True, failure="LLMTimeoutError"),
        res("6", ("other", "low"), ("other", "low"), attempts=2),                              # right after a retry
    ])


def test_summarize_counts_and_rates():
    s = summarize(make_run())
    assert s["n"] == 6 and s["answered"] == 4 and s["fallbacks"] == 2
    assert s["provider_failures"] == 1 and s["invalid_outputs"] == 1
    assert s["needed_retry"] == 1                    # case 6; case 4 ended in fallback
    assert s["category_correct"] == 3                # cases 1, 2, 6
    assert s["priority_correct"] == 2                # cases 1, 6
    assert s["category_acc"] == pytest.approx(0.5)
    assert s["category_acc_answered"] == pytest.approx(0.75)
    assert s["both_correct"] == 2


def test_summarize_priority_direction():
    s = summarize(make_run())
    assert s["priority_too_high"] == 1 and s["priority_too_low"] == 1
    assert s["priority_bias"] == pytest.approx((0 + 2 - 1 + 0) / 4)
    assert s["priority_within_one"] == pytest.approx(3 / 4)


def test_summarize_confidence_split():
    s = summarize(make_run())
    assert s["n_right"] == 2 and s["n_wrong"] == 2
    assert s["confidence_when_right"] == pytest.approx(0.9)
    assert s["confidence_when_wrong"] == pytest.approx((0.95 + 0.8) / 2)


def test_summarize_latency_and_tokens():
    s = summarize(make_run())
    assert s["latency_p50_ms"] == 500.0
    assert s["mean_input_tokens"] == 800 and s["mean_output_tokens"] == 100


# ---- confusion, groups, stability, cost -------------------------------------
def test_confusion_table_counts_and_fallback_column():
    cols, table = confusion(make_run().results, "category")
    assert cols[-1] == "(fallback)"
    assert table["fraud_or_unauthorized"]["dispute_or_error"] == 1
    assert table["other"]["(fallback)"] == 2
    assert table["other"]["other"] == 1


def test_priority_confusion_uses_low_to_urgent_order():
    cols, _ = confusion(make_run().results, "priority")
    assert cols == ["low", "medium", "high", "urgent", "(fallback)"]


def test_by_case_type_groups_and_sorts():
    rows = by_case_type([res("1", ctype="a"), res("2", ctype="b"), res("3", ctype="b",
                                                                        pred=("billing_or_fees", "low"))])
    assert rows[0] == ("b", 2, 1, 2)
    assert rows[1] == ("a", 1, 1, 1)


def test_stability_detects_changed_answers():
    a = RunResult(0.7, 1, [res("1"), res("2")])
    b = RunResult(0.7, 2, [res("1"), res("2", pred=("billing_or_fees", "low"))])
    st = stability([a, b])
    assert st["cases"] == 2 and st["same_both"] == 1 and st["changed"] == ["2"]


def test_cost_per_1000_uses_both_token_kinds():
    runs = [RunResult(0.0, 1, [res(tin=1000, tout=200), res(tin=1000, tout=200)])]
    c = cost_per_1000(runs, input_price=0.075, output_price=0.30)
    assert c["per_request"] == pytest.approx((1000 * 0.075 + 200 * 0.30) / 1_000_000)
    assert c["per_1000"] == pytest.approx(c["per_request"] * 1000)


# ---- the report -------------------------------------------------------------
def test_report_has_the_sections_and_no_message_text(tmp_path):
    secret = "Zoltan Quimby secret words"
    cases = [Case("1", "clear_case", secret, "billing_or_fees", "high", "label note one")]
    runs = [make_run(), RunResult(0.7, 1, make_run().results)]
    text = build_report(runs, cases, model="m", prompt_version="triage_v1", input_price=0.075,
                        output_price=0.30, generated_at="now")
    for heading in ["Results per run", "Temperature and repeatability", "Category confusion",
                    "Priority confusion", "By case type", "Does confidence mean anything",
                    "Every wrong answer", "Cost per 1,000 requests", "do not tell you"]:
        assert heading in text
    assert secret not in text                       # the report never carries message text
    assert "Small sample" in text


def test_report_warns_about_provider_failures():
    text = build_report([make_run()], [], model="m", prompt_version="v", input_price=1,
                        output_price=1, generated_at="now")
    assert "provider failed" in text


def test_report_lists_injection_cases():
    run = RunResult(0.0, 1, [res("HW-04", ("fraud_or_unauthorized", "urgent"),
                                 ("fraud_or_unauthorized", "medium"), ctype="injection")])
    text = build_report([run], [], model="m", prompt_version="v", input_price=1, output_price=1,
                        generated_at="now")
    assert "Prompt-injection cases" in text and "HW-04" in text and "WRONG" in text
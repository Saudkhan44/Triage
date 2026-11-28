import asyncio
import functools
import json


from app.config import Settings
from app.llm import FakeLLMClient, LLMAuthError, LLMResponse
from evals.metrics import Case, RunResult, summarize
from evals.run import Pacer, check_thresholds, main, pick_evenly, run_once

SETTINGS = Settings(_env_file=None)


def sync(fn):
    """Run an async test function to the end (this project has no async pytest plugin)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return wrapper


def ans(category, priority, tin=100, tout=20):
    text = json.dumps({"category": category, "priority": priority,
                       "summary": "s", "confidence": 0.9})
    return LLMResponse(text=text, model="fake", input_tokens=tin, output_tokens=tout, latency_ms=10.0)


def case(cid, cat="other", pri="low", ctype="clear_case"):
    return Case(cid, ctype, f"message for {cid}", cat, pri, "")


class FakeTime:
    """A clock and a sleep that move together, so tests do not really wait."""
    def __init__(self):
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


# ---- the pacer --------------------------------------------------------------
@sync
async def test_pacer_does_not_wait_while_under_the_limits():
    t = FakeTime()
    p = Pacer(tpm=10_000, rpm=10, clock=t.clock, sleep=t.sleep)
    for _ in range(5):
        await p.wait_turn()
        p.record(900)
    assert t.slept == []


@sync
async def test_pacer_waits_for_the_token_window_to_free_up():
    t = FakeTime()
    p = Pacer(tpm=2000, rpm=100, clock=t.clock, sleep=t.sleep)
    for _ in range(2):                       # 1800 tokens used in this minute
        await p.wait_turn()
        p.record(900)
    start = t.now
    await p.wait_turn()                      # the third would pass 2000, so it must wait
    assert sum(t.slept) >= 59
    assert t.now - start >= 59


@sync
async def test_pacer_respects_the_request_limit():
    t = FakeTime()
    p = Pacer(tpm=1_000_000, rpm=2, clock=t.clock, sleep=t.sleep)
    for _ in range(2):
        await p.wait_turn()
        p.record(10)
    await p.wait_turn()
    assert sum(t.slept) >= 59


@sync
async def test_pacer_never_blocks_forever_on_one_huge_request():
    t = FakeTime()
    p = Pacer(tpm=100, rpm=10, clock=t.clock, sleep=t.sleep, first_estimate=5000)
    await p.wait_turn()                      # nothing used yet: allowed to go
    assert t.slept == []


# ---- a run ------------------------------------------------------------------
@sync
async def test_run_once_scores_each_case_against_its_label():
    t = FakeTime()
    cases = [case("1", "billing_or_fees", "high"), case("2", "other", "low")]
    client = FakeLLMClient([ans("billing_or_fees", "high"), ans("account_access", "low")])
    run = await run_once(cases, client, SETTINGS, Pacer(clock=t.clock, sleep=t.sleep),
                         temperature=0.0, repeat=1, sleep=t.sleep, say=lambda s: None)
    s = summarize(run)
    assert s["category_correct"] == 1 and s["priority_correct"] == 2
    assert [r.case_id for r in run.results] == ["1", "2"]


@sync
async def test_run_once_uses_the_temperature_it_was_given():
    t = FakeTime()
    client = FakeLLMClient([ans("other", "low")])
    await run_once([case("1")], client, SETTINGS, Pacer(clock=t.clock, sleep=t.sleep),
                   temperature=0.7, repeat=1, sleep=t.sleep, say=lambda s: None)
    assert client.calls[0].temperature == 0.7


@sync
async def test_provider_failures_are_retried_once_after_a_wait():
    t = FakeTime()
    cases = [case("1"), case("2")]
    client = FakeLLMClient([LLMAuthError("nope"), ans("other", "low"), ans("other", "low")])
    run = await run_once(cases, client, SETTINGS, Pacer(clock=t.clock, sleep=t.sleep),
                         temperature=0.0, repeat=1, sleep=t.sleep, reset_wait=65, say=lambda s: None)
    assert 65 in t.slept
    assert all(r.both_ok for r in run.results)          # case 1 recovered on the second pass
    assert len(client.calls) == 3


@sync
async def test_a_bad_ai_answer_is_a_real_miss_and_is_not_re_run():
    t = FakeTime()
    # two bad answers = the triage code's own retry, then the fallback
    client = FakeLLMClient([LLMResponse("not json", "fake"), LLMResponse("still not json", "fake")])
    run = await run_once([case("1")], client, SETTINGS, Pacer(clock=t.clock, sleep=t.sleep),
                         temperature=0.0, repeat=1, sleep=t.sleep, say=lambda s: None)
    assert run.results[0].failure == "invalid_output" and run.results[0].fallback
    assert len(client.calls) == 2                       # no extra pass
    assert 65 not in t.slept


@sync
async def test_progress_lines_show_ids_and_labels_but_not_message_text():
    t = FakeTime()
    lines: list[str] = []
    client = FakeLLMClient([ans("other", "low")])
    await run_once([case("X-9")], client, SETTINGS, Pacer(clock=t.clock, sleep=t.sleep),
                   temperature=0.0, repeat=1, sleep=t.sleep, say=lines.append)
    text = "\n".join(lines)
    assert "X-9" in text and "message for" not in text


# ---- helpers ----------------------------------------------------------------
def test_pick_evenly_spreads_across_the_file_and_is_repeatable():
    cases = [case(str(i)) for i in range(40)]
    picked = pick_evenly(cases, 5)
    assert [c.case_id for c in picked] == ["0", "8", "16", "24", "32"]
    assert pick_evenly(cases, 5) == picked
    assert pick_evenly(cases, None) is cases
    assert pick_evenly(cases, 99) is cases


def test_thresholds_report_every_run_below_the_minimum():
    from tests.test_eval_metrics import res
    ok = RunResult(0.0, 1, [res("1"), res("2")])
    bad = RunResult(0.7, 1, [res("1"), res("2", pred=("billing_or_fees", "high"))])
    assert check_thresholds([ok], 0.9, 0.9) == []
    problems = check_thresholds([ok, bad], 0.9, 0.9)
    assert len(problems) == 2 and "temp 0.7" in problems[0]
    assert check_thresholds([bad], None, None) == []


# ---- the whole command ------------------------------------------------------
def write_set(path, n):
    head = "complaint_id,source,narrative,ref_product,ref_issue,true_category,true_priority,case_type,notes\n"
    rows = "".join(f'C-{i},written,"text {i}",,,other,low,clear_case,\n' for i in range(n))
    path.write_text(head + rows, encoding="utf-8")


def test_main_runs_end_to_end_and_writes_a_report(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    write_set(tmp_path / "set.csv", 4)
    client = FakeLLMClient([ans("other", "low")] * 4)
    code = main(["--data", "set.csv", "--report", "out/report.md"], client=client)
    assert code == 0
    report = (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
    assert "Evaluation report" in report and "Cost per 1,000 requests" in report
    raw = list((tmp_path / "evals" / "results").glob("*.json"))
    assert len(raw) == 1 and json.loads(raw[0].read_text())[0]["results"][0]["case_id"] == "C-0"
    assert "text 0" not in capsys.readouterr().out


def test_main_exit_code_is_1_when_a_threshold_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write_set(tmp_path / "set.csv", 2)
    client = FakeLLMClient([ans("billing_or_fees", "low")] * 2)       # category is wrong
    code = main(["--data", "set.csv", "--report", "r.md", "--min-category", "0.9"], client=client)
    assert code == 1


def test_main_two_temperatures_two_repeats_makes_four_runs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write_set(tmp_path / "set.csv", 2)
    client = FakeLLMClient([ans("other", "low")] * 8)
    assert main(["--data", "set.csv", "--report", "r.md", "--temps", "0,0.7", "--repeats", "2"],
                client=client) == 0
    assert len(client.calls) == 8
    assert "Temperature and repeatability" in (tmp_path / "r.md").read_text(encoding="utf-8")


def test_main_stops_early_without_a_groq_key(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GROQ_API_KEY", "")
    from app.config import get_settings
    get_settings.cache_clear()
    try:
        assert main(["--data", "set.csv"]) == 2
    finally:
        get_settings.cache_clear()
    assert "GROQ_API_KEY is empty" in capsys.readouterr().out
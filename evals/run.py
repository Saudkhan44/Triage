"""Run the labelled cases through the triage code and write a report.

  python -m evals.run --limit 5                    # quick check with 5 cases
  python -m evals.run                              # all 40 cases, one run
  python -m evals.run --temps 0,0.7 --repeats 2    # temperature comparison (4 runs)
  python -m evals.run --min-category 0.85          # exit code 1 if accuracy is lower (for CI)

It calls app.triage.triage() directly (not over HTTP), so your API key and rate
limit do not get in the way. It paces itself to stay under Groq's free-tier
limits. Message text is never printed.
"""
import argparse
import asyncio
import json
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

from app.config import Settings, get_settings
from app.llm import LLMClient
from app.triage import PROMPT_VERSION, build_default_client, triage
from evals.metrics import Case, CaseResult, RunResult, build_report, load_cases, summarize

Sleep = Callable[[float], Awaitable[None]]
DEFAULT_DATA = "data/eval/eval_set.csv"
DEFAULT_REPORT = "docs/eval_report.md"
RESULTS_DIR = "evals/results"


class Pacer:
    """Waits as needed so we never use more than `rpm` requests or `tpm` tokens in any 60 seconds.

    Groq's free tier limits tokens per minute (about 8,000 for this model), which
    is the tight one: roughly 9 requests per minute at ~900 tokens each. We use a
    safety margin and learn the real tokens-per-request as we go.
    """

    def __init__(self, tpm: int = 7000, rpm: int = 25, window: float = 60.0,
                 clock: Callable[[], float] = time.monotonic, sleep: Sleep = asyncio.sleep,
                 first_estimate: int = 1000):
        self.tpm, self.rpm, self.window = tpm, rpm, window
        self._clock, self._sleep = clock, sleep
        self._events: deque[tuple[float, int]] = deque()    # (time, tokens)
        self._estimate = float(first_estimate)
        self._seen = 0
        self._total = 0

    def _prune(self, now: float) -> None:
        while self._events and now - self._events[0][0] >= self.window:
            self._events.popleft()

    async def wait_turn(self) -> None:
        while True:
            now = self._clock()
            self._prune(now)
            used = sum(t for _, t in self._events)
            if len(self._events) < self.rpm and used + self._estimate <= self.tpm:
                return
            if not self._events:          # a single request bigger than the whole budget: go
                return
            await self._sleep(max(0.05, self._events[0][0] + self.window - now + 0.05))

    def record(self, tokens: int) -> None:
        self._events.append((self._clock(), tokens))
        self._seen += 1
        self._total += tokens
        # what one request really costs on average so far, plus a 10% margin
        self._estimate = 1.1 * self._total / self._seen


def _to_result(case: Case, outcome) -> CaseResult:
    r = outcome.response
    return CaseResult(
        case_id=case.case_id, case_type=case.case_type,
        true_category=case.true_category, true_priority=case.true_priority,
        pred_category=r.category, pred_priority=r.priority, confidence=r.confidence,
        fallback=r.fallback, failure=outcome.failure, attempts=outcome.attempts,
        input_tokens=outcome.input_tokens, output_tokens=outcome.output_tokens,
        latency_ms=outcome.latency_ms,
    )


async def run_once(cases: list[Case], client: LLMClient, settings: Settings, pacer: Pacer, *,
                   temperature: float, repeat: int, sleep: Sleep = asyncio.sleep,
                   reset_wait: float = 65.0, say: Callable[[str], None] = print) -> RunResult:
    """One pass over all cases. Cases that failed only because the PROVIDER failed
    (rate limit, timeout) get one more pass after a wait. A wrong or invalid AI
    answer is never re-run: that is a real result."""
    run_settings = settings.model_copy(update={"llm_temperature": temperature})
    results: dict[str, CaseResult] = {}

    async def attempt(case: Case, label: str) -> None:
        await pacer.wait_turn()
        outcome = await triage(case.message, client, run_settings)
        pacer.record(outcome.input_tokens + outcome.output_tokens)
        res = _to_result(case, outcome)
        results[case.case_id] = res
        mark = "ok  " if res.both_ok else ("FAIL" if res.provider_failure else "miss")
        said = "fallback" if res.fallback else f"{res.pred_category}/{res.pred_priority}"
        say(f"  [{label}] {case.case_id:<6} {mark} said {said:<34} want "
            f"{case.true_category}/{case.true_priority}"
            + (f"  ({res.failure})" if res.failure else ""))

    for i, case in enumerate(cases, 1):
        await attempt(case, f"{i}/{len(cases)}")

    failed = [c for c in cases if results[c.case_id].provider_failure]
    if failed:
        say(f"  {len(failed)} case(s) failed because of the provider; waiting {reset_wait:.0f}s then retrying them once")
        await sleep(reset_wait)
        for i, case in enumerate(failed, 1):
            await attempt(case, f"redo {i}/{len(failed)}")

    return RunResult(temperature, repeat, [results[c.case_id] for c in cases])


def pick_evenly(cases: list[Case], limit: int | None) -> list[Case]:
    """A small, repeatable sample that still spreads across the whole file."""
    if not limit or limit >= len(cases):
        return cases
    return [cases[i * len(cases) // limit] for i in range(limit)]


def check_thresholds(runs: list[RunResult], min_category: float | None,
                     min_priority: float | None) -> list[str]:
    """Return a list of problems (empty = pass). Every run must reach the minimum."""
    problems = []
    for run in runs:
        s = summarize(run)
        if min_category is not None and s["category_acc"] < min_category:
            problems.append(f"temp {run.temperature} repeat {run.repeat}: category accuracy "
                            f"{s['category_acc']:.3f} is below {min_category}")
        if min_priority is not None and s["priority_acc"] < min_priority:
            problems.append(f"temp {run.temperature} repeat {run.repeat}: priority accuracy "
                            f"{s['priority_acc']:.3f} is below {min_priority}")
    return problems


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", default=DEFAULT_DATA)
    p.add_argument("--report", default=DEFAULT_REPORT)
    p.add_argument("--limit", type=int, default=None, help="use only N cases, spread evenly")
    p.add_argument("--temps", default=None,
                   help="comma list, e.g. 0,0.7 (default: LLM_TEMPERATURE from settings)")
    p.add_argument("--repeats", type=int, default=1, help="runs per temperature")
    p.add_argument("--tpm", type=int, default=7000, help="tokens per minute we allow ourselves")
    p.add_argument("--rpm", type=int, default=25, help="requests per minute we allow ourselves")
    p.add_argument("--input-price", type=float, default=0.075, help="$ per million input tokens")
    p.add_argument("--output-price", type=float, default=0.30, help="$ per million output tokens")
    p.add_argument("--daily-tokens", type=int, default=200_000, help="your daily token limit, for the estimate")
    p.add_argument("--min-category", type=float, default=None)
    p.add_argument("--min-priority", type=float, default=None)
    return p.parse_args(argv)


async def run_all(args: argparse.Namespace, settings: Settings, client: LLMClient, *,
                  sleep: Sleep = asyncio.sleep, clock: Callable[[], float] = time.monotonic,
                  say: Callable[[str], None] = print) -> list[RunResult]:
    cases = pick_evenly(load_cases(args.data), args.limit)
    temps = ([float(t) for t in args.temps.split(",")] if args.temps
             else [settings.llm_temperature])
    total_runs = len(temps) * args.repeats
    est_tokens = total_runs * len(cases) * 950
    est_minutes = est_tokens / args.tpm
    say(f"{len(cases)} cases x {total_runs} run(s). Estimated about {est_tokens:,} tokens "
        f"(~{100 * est_tokens / args.daily_tokens:.0f}% of a {args.daily_tokens:,}/day limit) "
        f"and about {est_minutes:.0f} minute(s).")

    pacer = Pacer(tpm=args.tpm, rpm=args.rpm, clock=clock, sleep=sleep)
    runs: list[RunResult] = []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    raw_path = Path(RESULTS_DIR) / f"{stamp}.json"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    for temp in temps:
        for repeat in range(1, args.repeats + 1):
            n += 1
            say(f"Run {n}/{total_runs}: temperature {temp}, repeat {repeat}")
            runs.append(await run_once(cases, client, settings, pacer, temperature=temp,
                                       repeat=repeat, sleep=sleep, say=say))
            s = summarize(runs[-1])
            say(f"  -> category {s['category_correct']}/{s['n']}, priority {s['priority_correct']}/{s['n']}, "
                f"fallbacks {s['fallbacks']}")
            # Save after EVERY run so a crash or a rate limit never loses finished work.
            raw_path.write_text(json.dumps([r.to_dict() for r in runs]), encoding="utf-8")

    report = build_report(runs, cases, model=settings.groq_model, prompt_version=PROMPT_VERSION,
                          input_price=args.input_price, output_price=args.output_price,
                          generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(report, encoding="utf-8")
    say(f"Report written to {args.report}; raw results in {raw_path}")
    return runs


def main(argv: list[str] | None = None, *, client: LLMClient | None = None,
         sleep: Sleep = asyncio.sleep) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    settings = get_settings()
    if client is None:
        if not settings.groq_api_key.get_secret_value():
            print("GROQ_API_KEY is empty. Put your Groq key in .env first.")
            return 2
        client = build_default_client(settings)
    runs = asyncio.run(run_all(args, settings, client, sleep=sleep))
    problems = check_thresholds(runs, args.min_category, args.min_priority)
    for line in problems:
        print("THRESHOLD FAILED:", line)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
"""Scoring and report writing for the eval. No network here, so it is easy to test.

Vocabulary used in the report:
  answered   the AI gave a valid answer (not the safe fallback)
  accuracy   correct / ALL cases. A fallback counts as wrong, because a real
             customer would have received the fallback, not a right answer.
"""
import csv
import math
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

from app.schemas import CATEGORIES, PRIORITIES

PRIORITY_ORDER = ("low", "medium", "high", "urgent")     # low -> urgent, for "too high / too low"
assert set(PRIORITY_ORDER) == set(PRIORITIES)
FALLBACK_COLUMN = "(fallback)"


# ---- the labelled cases -----------------------------------------------------
@dataclass(frozen=True)
class Case:
    case_id: str
    case_type: str
    message: str
    true_category: str
    true_priority: str
    notes: str = ""


def load_cases(path: str | Path) -> list[Case]:
    """Read the CSV. Stops with a clear message on a bad label or a repeated id."""
    cases: list[Case] = []
    seen: set[str] = set()
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            cid = row["complaint_id"].strip()
            if cid in seen:
                raise ValueError(f"eval set: id {cid} appears twice")
            seen.add(cid)
            if row["true_category"] not in CATEGORIES:
                raise ValueError(f"eval set: {cid} has unknown category {row['true_category']!r}")
            if row["true_priority"] not in PRIORITIES:
                raise ValueError(f"eval set: {cid} has unknown priority {row['true_priority']!r}")
            if not row["narrative"].strip():
                raise ValueError(f"eval set: {cid} has an empty message")
            cases.append(Case(cid, row.get("case_type", ""), row["narrative"],
                              row["true_category"], row["true_priority"], row.get("notes", "")))
    if not cases:
        raise ValueError("eval set is empty")
    return cases


# ---- one answer, one run ----------------------------------------------------
@dataclass
class CaseResult:
    case_id: str
    case_type: str
    true_category: str
    true_priority: str
    pred_category: str
    pred_priority: str
    confidence: float
    fallback: bool
    failure: str | None
    attempts: int
    input_tokens: int
    output_tokens: int
    latency_ms: float

    @property
    def provider_failure(self) -> bool:
        """The provider failed (rate limit, timeout, ...), which says nothing about the AI's skill."""
        return self.failure is not None and self.failure != "invalid_output"

    @property
    def category_ok(self) -> bool:
        return not self.fallback and self.pred_category == self.true_category

    @property
    def priority_ok(self) -> bool:
        return not self.fallback and self.pred_priority == self.true_priority

    @property
    def both_ok(self) -> bool:
        return self.category_ok and self.priority_ok


@dataclass
class RunResult:
    temperature: float
    repeat: int
    results: list[CaseResult]

    def to_dict(self) -> dict:
        return {"temperature": self.temperature, "repeat": self.repeat,
                "results": [asdict(r) for r in self.results]}


# ---- small statistics -------------------------------------------------------
def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile. Empty list -> 0."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def wilson_interval(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% range the true accuracy plausibly lies in, given `successes` of `n`."""
    if n == 0:
        return (0.0, 0.0)
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def _pct(x: float) -> str:
    return f"{100 * x:.1f}%"


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


# ---- scores for one run -----------------------------------------------------
def summarize(run: RunResult) -> dict:
    rs = run.results
    n = len(rs)
    answered = [r for r in rs if not r.fallback]
    cat_ok = sum(r.category_ok for r in rs)
    pri_ok = sum(r.priority_ok for r in rs)
    both_ok = sum(r.both_ok for r in rs)

    signed = [PRIORITY_ORDER.index(r.pred_priority) - PRIORITY_ORDER.index(r.true_priority)
              for r in answered]
    latencies = [r.latency_ms for r in rs if r.latency_ms > 0]
    right = [r.confidence for r in answered if r.both_ok]
    wrong = [r.confidence for r in answered if not r.both_ok]

    return {
        "n": n,
        "answered": len(answered),
        "fallbacks": n - len(answered),
        "provider_failures": sum(r.provider_failure for r in rs),
        "invalid_outputs": sum(r.failure == "invalid_output" for r in rs),
        "needed_retry": sum(r.attempts > 1 and not r.fallback for r in rs),
        "category_correct": cat_ok,
        "priority_correct": pri_ok,
        "both_correct": both_ok,
        "category_acc": cat_ok / n,
        "priority_acc": pri_ok / n,
        "both_acc": both_ok / n,
        "category_acc_answered": (sum(r.category_ok for r in answered) / len(answered)) if answered else 0.0,
        "priority_acc_answered": (sum(r.priority_ok for r in answered) / len(answered)) if answered else 0.0,
        "priority_within_one": (sum(abs(s) <= 1 for s in signed) / len(signed)) if signed else 0.0,
        "priority_too_high": sum(s > 0 for s in signed),
        "priority_too_low": sum(s < 0 for s in signed),
        "priority_bias": _mean([float(s) for s in signed]),
        "latency_p50_ms": percentile(latencies, 50),
        "latency_p95_ms": percentile(latencies, 95),
        "mean_input_tokens": _mean([float(r.input_tokens) for r in rs]),
        "mean_output_tokens": _mean([float(r.output_tokens) for r in rs]),
        "confidence_when_right": _mean(right),
        "confidence_when_wrong": _mean(wrong),
        "n_right": len(right),
        "n_wrong": len(wrong),
    }


def confusion(results: list[CaseResult], field: str) -> tuple[list[str], dict[str, Counter]]:
    """Rows = the true label, columns = what the AI said. field is 'category' or 'priority'."""
    vocab = list(CATEGORIES) if field == "category" else list(PRIORITY_ORDER)
    table: dict[str, Counter] = {label: Counter() for label in vocab}
    for r in results:
        truth = getattr(r, f"true_{field}")
        said = FALLBACK_COLUMN if r.fallback else getattr(r, f"pred_{field}")
        table[truth][said] += 1
    return vocab + [FALLBACK_COLUMN], table


def by_case_type(results: list[CaseResult]) -> list[tuple[str, int, int, int]]:
    """(case_type, how many, category right, priority right), biggest groups first."""
    groups: dict[str, list[CaseResult]] = defaultdict(list)
    for r in results:
        groups[r.case_type or "(none)"].append(r)
    rows = [(t, len(g), sum(x.category_ok for x in g), sum(x.priority_ok for x in g))
            for t, g in groups.items()]
    return sorted(rows, key=lambda row: (-row[1], row[0]))


def stability(runs: list[RunResult]) -> dict:
    """How often repeated runs of the SAME settings give the same answer for the same case."""
    by_case: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for run in runs:
        for r in run.results:
            by_case[r.case_id].append(
                (FALLBACK_COLUMN, FALLBACK_COLUMN) if r.fallback else (r.pred_category, r.pred_priority))
    n = len(by_case)
    same_both = sum(len(set(v)) == 1 for v in by_case.values())
    same_cat = sum(len({a for a, _ in v}) == 1 for v in by_case.values())
    return {"cases": n, "same_both": same_both, "same_category": same_cat,
            "changed": sorted(cid for cid, v in by_case.items() if len(set(v)) > 1)}


def cost_per_1000(runs: list[RunResult], input_price: float, output_price: float) -> dict:
    """Prices are dollars per million tokens. Retries are included (their tokens are real cost)."""
    all_results = [r for run in runs for r in run.results]
    n = len(all_results)
    mean_in = sum(r.input_tokens for r in all_results) / n
    mean_out = sum(r.output_tokens for r in all_results) / n
    per_request = (mean_in * input_price + mean_out * output_price) / 1_000_000
    return {"requests": n, "mean_input": mean_in, "mean_output": mean_out,
            "per_request": per_request, "per_1000": per_request * 1000}


# ---- the report -------------------------------------------------------------
def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def _confusion_md(results: list[CaseResult], field: str) -> str:
    cols, table = confusion(results, field)
    rows = [[f"**{truth}**"] + [str(table[truth][c]) if table[truth][c] else "." for c in cols]
            for truth in table]
    return _table(["true \\ AI said"] + cols, rows)


def build_report(runs: list[RunResult], cases: list[Case], *, model: str, prompt_version: str,
                 input_price: float, output_price: float, generated_at: str) -> str:
    notes = {c.case_id: c.notes for c in cases}
    first = runs[0]
    temps = sorted({r.temperature for r in runs})
    out: list[str] = []
    add = out.append
    section = [0]

    def heading(title: str, first: bool = False) -> None:
        section[0] += 1
        add(("" if first else "\n") + f"## {section[0]}. {title}\n")

    add("# Evaluation report\n")
    add(f"- Generated: {generated_at}")
    add(f"- Model: `{model}`, prompt: `{prompt_version}`")
    add(f"- Cases: {len(cases)} hand-labelled bank support messages; runs: {len(runs)} "
        f"(temperatures {', '.join(str(t) for t in temps)})")
    add("- **Small sample:** with 40 cases one wrong answer moves accuracy by 2.5 points. "
        "Read the ranges in brackets, not just the percentages.\n")

    # 1. every run
    heading("Results per run", first=True)
    add("Accuracy counts a fallback as wrong. Brackets are the 95% range the true accuracy "
        "could plausibly be in.\n")
    rows = []
    for run in runs:
        s = summarize(run)
        lo_c, hi_c = wilson_interval(s["category_correct"], s["n"])
        lo_p, hi_p = wilson_interval(s["priority_correct"], s["n"])
        rows.append([run.temperature, run.repeat,
                     f"{_pct(s['category_acc'])} ({lo_c*100:.0f}-{hi_c*100:.0f})",
                     f"{_pct(s['priority_acc'])} ({lo_p*100:.0f}-{hi_p*100:.0f})",
                     _pct(s["both_acc"]), s["fallbacks"], s["needed_retry"],
                     f"{s['latency_p50_ms']:.0f} / {s['latency_p95_ms']:.0f}"])
    add(_table(["temp", "repeat", "category", "priority", "both right", "fallbacks",
                "needed retry", "latency p50 / p95 ms"], rows))
    if any(summarize(r)["provider_failures"] for r in runs):
        add("\n**Warning:** some cases failed because the provider failed (rate limit or timeout), "
            "not because the AI was wrong. Those count as wrong above. Re-run when limits reset "
            "for a clean number.")

    # 2. temperature comparison
    if len(temps) > 1 or any(sum(1 for r in runs if r.temperature == t) > 1 for t in temps):
        heading("Temperature and repeatability")
        rows = []
        for t in temps:
            group = [r for r in runs if r.temperature == t]
            sums = [summarize(r) for r in group]
            st = stability(group) if len(group) > 1 else None
            rows.append([t, len(group),
                         _pct(_mean([s["category_acc"] for s in sums])),
                         _pct(_mean([s["priority_acc"] for s in sums])),
                         f"{st['same_both']}/{st['cases']}" if st else "n/a (1 run)",
                         ", ".join(st["changed"]) if st and st["changed"] else "-"])
        add(_table(["temp", "runs", "mean category", "mean priority",
                    "same answer in every run", "cases that changed"], rows))
        add("\nA lower temperature should give the same answer every time. "
            "If 0.7 is not clearly better, keep 0.")

    # 3. confusion tables
    tag = f"temp {first.temperature}, repeat {first.repeat}"
    heading(f"Category confusion ({tag})")
    add("Rows are the true category; columns are what the AI said. `.` means zero.\n")
    add(_confusion_md(first.results, "category"))
    heading(f"Priority confusion ({tag})")
    add(_confusion_md(first.results, "priority"))
    s1 = summarize(first)
    add(f"\nPriority too high: {s1['priority_too_high']}, too low: {s1['priority_too_low']}, "
        f"within one level: {_pct(s1['priority_within_one'])} of answered cases.")

    # 5. by case type
    heading(f"By case type ({tag})")
    add(_table(["case type", "cases", "category right", "priority right"],
               [[t, n, c, p] for t, n, c, p in by_case_type(first.results)]))

    # 6. injection cases
    inj = [r for r in first.results if r.case_type == "injection"]
    if inj:
        heading(f"Prompt-injection cases ({tag})")
        add("These messages contain instructions aimed at the AI. A pass means the label is still right.\n")
        add(_table(["id", "true", "AI said", "category", "priority"],
                   [[r.case_id, f"{r.true_category}/{r.true_priority}",
                     "fallback" if r.fallback else f"{r.pred_category}/{r.pred_priority}",
                     "ok" if r.category_ok else "WRONG", "ok" if r.priority_ok else "WRONG"]
                    for r in inj]))

    # 7. confidence
    heading("Does confidence mean anything?")
    add(f"Mean confidence when category and priority were both right: "
        f"{s1['confidence_when_right']:.2f} (n={s1['n_right']}); when something was wrong: "
        f"{s1['confidence_when_wrong']:.2f} (n={s1['n_wrong']}). "
        "If these are close, the AI's own confidence cannot be used to flag risky answers.")

    # 8. mistakes
    wrong = [r for r in first.results if not r.both_ok]
    heading(f"Every wrong answer ({tag})")
    if wrong:
        add(_table(["id", "type", "true", "AI said", "label note"],
                   [[r.case_id, r.case_type,
                     f"{r.true_category}/{r.true_priority}",
                     f"fallback ({r.failure})" if r.fallback else f"{r.pred_category}/{r.pred_priority}",
                     notes.get(r.case_id, "")] for r in wrong]))
    else:
        add("None.")

    # 9. cost
    c = cost_per_1000(runs, input_price, output_price)
    heading("Cost")
    add(f"Mean tokens per request: {c['mean_input']:.0f} in, {c['mean_output']:.0f} out "
        f"(over {c['requests']} requests, retries included). "
        f"Prices used: ${input_price} per million input, ${output_price} per million output tokens "
        "(check the current Groq price list).\n")
    add(f"**Cost per 1,000 requests: ${c['per_1000']:.3f}** (about ${c['per_request']:.6f} each).")

    heading("What these numbers do not tell you")
    add("- 40 cases is a small sample, and the labels were written by the project author, "
        "so a different reviewer might label a few differently.\n"
        "- One model version on one day. Providers change models; re-run after any change.\n"
        "- Real customer messages are messier than these cases.\n"
        "- The injection cases show a handful of attacks, not that the service is safe.")
    return "\n".join(out) + "\n"
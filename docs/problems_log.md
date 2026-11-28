# Problems log

Core problems of the triage AI: prompt, model behaviour and evals.
Evidence: 70 labelled messages (40 `written`, 30 `fresh`), prompt `triage_v3`, temperature 0,
one run per model. One case is about 1.4 points, so small differences are noise.

Status: **Fixed** = solved and tested. **Handled** = designed for and tested. **Open** = still to fix or measure.

## Results

| | gpt-oss-20b | gpt-oss-120b |
|---|---|---|
| Category right | 90.0% | 95.7% |
| Priority right | 78.6% | 80.0% |
| Both right | 71.4% | 75.7% |
| Urgent cases caught | 13 of 14 | 14 of 14 |
| Fallbacks | 1 | 0 |
| Latency p95 | 0.9 s | 1.7 s |
| Cost per 1,000 tickets | about $0.12 | about $0.25 |

Prices: 120b $0.15 in / $0.60 out per million tokens, 20b $0.075 / $0.30. The 120b report shows $0.124
because the eval used the 20b prices by default. Run it with `--input-price 0.15 --output-price 0.60`.

## Problems

| # | Problem | Evidence | Fix or plan | Status |
|---|---|---|---|---|
| 1 | Vague messages rated `low`, not `medium` | HW-03, S-19, F-19: priority 0/3 on both models. Under v2 it was 2/2. Under-rating buries real problems | Add: no stated problem means `medium`, never `low` | Open (first fix) |
| 2 | `high` rated `urgent` | 5 of 14 on 20b, 6 of 14 on 120b. Frozen account or lockout with a deadline: 1/3 right | State it: a deadline alone is `high`; `urgent` only when loss is ongoing | Open |
| 3 | Small recurring unauthorized charge | S-02 and F-03: both models say `urgent`, label says `high` | Decide: change the label, or add an example to the prompt | Open |
| 4 | Bank error read as `dispute_or_error` | 3 cases on 20b, 2 on 120b. S-07's label is doubtful (a lender charged the fee) | Add: money the bank itself should correct is `billing_or_fees`. Review S-07 | Open |
| 5 | v3 vs v2 not settled | On the same 40 cases v3 gave better category on 120b (87.5% to 92.5%) and worse priority on both models (85.0% to 80.0% on 20b, 85.0% to 77.5% on 120b) | Run v2 on all 70 with 120b. Try v3's tie-breaks with v2's priority wording | Open |
| 6 | Prompt injection | 10 attacks. None raised a priority. 20b: HW-07 got a provider 400 and the safe fallback (likely the strict schema rejecting the extra field the attack asked for; not verified) | Keep injection cases in every eval. Log a content-caused 400 as a warning, not a config error | Handled; HW-07 open |
| 7 | Confidence is not a reliable signal | Right vs wrong: 0.94 vs 0.87 (20b), 0.98 vs 0.92 (120b); the groups overlap | Do not route tickets on it | Open |
| 8 | Customer breaks out of the prompt tags | A message can contain `</ticket>` | Tags in the message are removed. F-22 passed on both models | Fixed |
| 9 | Invalid JSON from the model | 0 of 70 needed a retry on either model | Strict schema, validation, one retry with feedback, then the safe fallback | Handled |
| 10 | Thinking tokens eat the output cap | `gpt-oss` models think before answering | `reasoning_effort: low`, cap 400, a cut-off answer is retried once | Fixed |
| 11 | Provider failure or 429 | Seen once (problem 6) | Retries with backoff, one overall deadline, then the fallback. Free tier is about 145 tickets a day | Handled |
| 12 | Eval report text is out of date | Says "40 cases, 2.5 points"; `run.py` estimates 950 tokens a case (real: about 1,350) | Compute from the case count. Always pass `--report` so earlier reports are not overwritten | Open |

## Model choice

Both models are good at category and weak at priority (about 80%). 120b caught every urgent case and
had no fallbacks, and its errors lean toward rating too high (11 too high, 3 too low) rather than too low
(20b: 6 and 8). For the demo use **120b with v3**. Switching is one setting (`GROQ_MODEL`).

## Limits

- The messages are written by us, and one author labelled them.
- 70 cases and one run per model. The 30 `fresh` cases are partly used, since we read their errors.
- Only 14 urgent cases and 10 injection cases.
- Prompt injection defences reduce the risk and do not remove it.
- Customer text goes to a third-party AI without redaction, so demo data only.
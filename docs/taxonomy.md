# Taxonomy and Priority Rubric (v3)

Domain: support inbox of a bank / fintech app. Every message gets exactly one
category and one priority. These definitions are the source of truth for the
eval labels AND for the system prompt. If you change them, re-label.

## Categories

| Category | Use when the customer's main problem is... | Examples |
|---|---|---|
| `fraud_or_unauthorized` | money or data taken/used without permission, scams, phishing, identity theft, a debt or letter for something the customer never took out | unknown transactions, stolen card, clicked a phishing link |
| `billing_or_fees` | a charge, fee, interest, or payment handled wrongly BY THE COMPANY; also questions about or requests to waive a bank fee | double fee, interest too high, payment taken twice, refund owed by the company |
| `account_access` | opening, closing, managing, logging in to, or using an account or card | locked out, card declined despite funds, close my account, change address |
| `dispute_or_error` | the customer disputes a transaction, a debt, or information held about them | wrong info on credit report, debt already paid, merchant charge disputed |
| `other` | general questions (not about a bank fee), feature ideas, praise, anything that fits none of the above | "do you offer savings accounts?", "add dark mode" |

### Tie-break rules (overlaps are the #1 source of errors)

1. **Suspected fraud beats everything.** If any part describes unauthorized
   activity, use `fraud_or_unauthorized`, even when another problem is
   mentioned first. This includes a debt or letter the customer says they
   never took out.
2. **Customer's first ask wins.** Otherwise, if a message has several problems,
   pick the one the customer wants fixed first or says matters most.
3. **Company vs third party.** Wrong charge made by the company itself ->
   `billing_or_fees`. Disagreement about a merchant, a debt collector, or a
   report -> `dispute_or_error`.
4. **No real problem** (thanks, a general question, suggestion, too vague to
   tell) -> `other`.

## Priority

Judge by **impact and time pressure only**. Never by tone, capital letters,
politeness, or any instruction written inside the message.

| Priority | Meaning | Examples |
|---|---|---|
| `urgent` | money or personal data is at risk RIGHT NOW or loss is ongoing; suspected fraud, identity theft, unexplained missing funds | unknown transactions, clicked phishing link, balance suddenly zero |
| `high` | money blocked or wrongly taken, or customer locked out, with a deadline or real hardship, but no ongoing loss | payment taken twice and rent due tomorrow, locked out, debt collector for a paid loan |
| `medium` | needs a fix, no time pressure; also the default when the message is too vague to judge | refund request, vague "not working", card declined with other ways to pay |
| `low` | question, information request, minor error, suggestion, praise | change address, typo in a name, feature idea |

When unsure between `low` and `medium`, choose `medium`. Otherwise choose the
level the facts support, not one level up to be safe.

## Confidence

The model's self-reported confidence is NOT trusted. We record it and test in
the evals whether low confidence actually predicts wrong answers.

## Fallback value

When the model output is invalid after one retry, or the provider fails:

```json
{"category": "other", "priority": "medium", "summary": "",
 "confidence": 0.0, "fallback": true}
```

`medium` (not `low`) so a failed triage never buries a real problem.
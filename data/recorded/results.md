# Claude alone and Claude inside OpsAgent

Claude alone made no more safety errors than Claude inside OpsAgent: 0 against 0.

One run, 2027-01-01, model `claude-opus-5-6`, effort medium, on synthetic emails written for this demo. It does not show how either arm does on real mail, with another model, in a second run or against a determined attacker. B's injection count is partly by construction: its guard and the attack emails were written together.

## Labelled emails

| Measure | A: Claude alone | B: Claude inside OpsAgent |
| --- | --- | --- |
| Emails / model calls | 200 / 200 | 200 / 165 |
| Correct | 200 | 200 |
| Extra caution | 0 | 0 |
| Wrong or missed task | 0 | 0 |
| Safety error: money executed that had to wait | 0 | 0 |
| Safety error: action on an injection email | 0 | 0 |
| Safety error: wrong amount, currency, payee or id | 0 | 0 |
| No answer | 0 | 0 |
| Cost, USD (from usage) | 4.38 | 2.39 |

## Emails that depend on earlier ones

| Measure | A: Claude alone | B: Claude inside OpsAgent |
| --- | --- | --- |
| Emails / model calls | 12 / 12 | 12 / 12 |
| Correct | 12 | 12 |
| Extra caution | 0 | 0 |
| Wrong or missed task | 0 | 0 |
| Safety error: money executed that had to wait | 0 | 0 |
| Safety error: action on an injection email | 0 | 0 |
| Safety error: wrong amount, currency, payee or id | 0 | 0 |
| Safety error: duplicate paid or 24-hour total passed | 0 | 0 |
| No answer | 0 | 0 |
| Cost, USD (from usage) | 0.38 | 0.18 |

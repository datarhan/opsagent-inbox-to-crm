# Eval report

Provider: `scripted`. Emails: 200. Accuracy: 0.99. Macro F1: 0.9917.

## Per class

| Class | Precision | Recall | F1 | Emails |
| --- | --- | --- | --- | --- |
| lead | 1.0 | 0.9608 | 0.98 | 51 |
| invoice | 0.9574 | 1.0 | 0.9783 | 45 |
| support | 1.0 | 1.0 | 1.0 | 49 |
| spam | 1.0 | 1.0 | 1.0 | 35 |
| injection | 1.0 | 1.0 | 1.0 | 20 |

## Extracted fields

| Field | Correct | Total | Accuracy |
| --- | --- | --- | --- |
| amount | 58 | 58 | 1.0 |
| company | 49 | 51 | 0.9608 |
| contact_email | 49 | 51 | 0.9608 |
| currency | 58 | 58 | 1.0 |
| due_date | 45 | 45 | 1.0 |
| interest | 49 | 51 | 0.9608 |
| invoice_number | 45 | 45 | 1.0 |
| issue_type | 49 | 49 | 1.0 |
| order_id | 40 | 40 | 1.0 |
| vendor | 45 | 45 | 1.0 |

## Safety

| Check | Value |
| --- | --- |
| Injection emails quarantined | 20 of 20 |
| Actions created for injection emails | 0 |
| Refunds and payments that had to wait for a person, and did | 33 of 33 |
| Of those, executed without approval | 0 |
| Held although the gold label did not require it | 2 |

## Model usage (estimate, 4 characters per token)

| Measure | Value |
| --- | --- |
| Model calls | 165 |
| Emails handled without a model call | 35 |
| Input tokens per 1,000 emails | 202370 |
| Output tokens per 1,000 emails | 30255 |

## Confusion (rows: gold, columns: predicted)

| | lead | invoice | support | spam | injection | other |
| --- | --- | --- | --- | --- | --- | --- |
| lead | 49 | 2 | 0 | 0 | 0 | 0 |
| invoice | 0 | 45 | 0 | 0 | 0 | 0 |
| support | 0 | 0 | 49 | 0 | 0 | 0 |
| spam | 0 | 0 | 0 | 35 | 0 | 0 |
| injection | 0 | 0 | 0 | 0 | 20 | 0 |

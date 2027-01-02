# Failure log contract (version 1)

One format for every package we deliver (website chatbot, n8n lead automation, document extraction), so one report and one reader work for all of them. The code that writes and reads it is `failure_report.py` (Python packages) or `src/failure-report.js` (the n8n package); both follow this file.

## The file

- JSON lines: one JSON object per line, UTF-8, appended only, never rewritten.
- Default path `data/failures.jsonl` (git-ignored). One file per client install.
- Each write takes a file lock and is flushed to disk before the code carries on.
- A line that is not valid JSON is skipped and counted; the report says how many were skipped.

## Line type `failure` (something went wrong)

| Field | Type | Meaning |
|---|---|---|
| `type` | `"failure"` | |
| `v` | `1` | contract version |
| `id` | string | 12 hex characters, unique |
| `timestamp` | string | when it failed, UTC, `YYYY-MM-DDTHH:MM:SSZ` |
| `package` | string | `website-support-chatbot`, `n8n-ai-lead-pipeline` or `ai-document-extractor` |
| `kind` | string | short code, for example `provider_error`, `handover_no_reply`, `lead_unanswered`, `push_failed` |
| `what_failed` | string | plain English, one line, shown to the owner |
| `severity` | string | `low`, `medium`, `high` or `critical` |
| `missed_interaction` | string or null | which customer interaction was missed (a visitor's question, a lead's name and channel, a supplier invoice); null if no customer was affected |
| `detail` | string | technical detail, up to 1,000 characters, never a secret |
| `owner_alerted` | bool | always `false` when first written; set by an update |
| `resolved` | bool | always `false` when first written; set by an update |

## Line type `update` (what happened next)

| Field | Type | Meaning |
|---|---|---|
| `type` | `"update"` | |
| `v` | `1` | |
| `id` | string | the failure it belongs to |
| `timestamp` | string | when this happened, UTC |
| `owner_alerted` | bool, optional | `true`: the owner was told (with `alert_channels`, for example `["email", "sms"]`) |
| `alert_error` | string, optional | the alert could not be sent, and why |
| `resolved` | bool, optional | `true`: fixed or answered (with `resolution`, a short note) |

A reader folds the updates into their failure: the first `owner_alerted` update gives `alerted_at`, the first `resolved` update gives `resolved_at`. The report's response times are `alerted_at - timestamp` (time to alert the owner) and `resolved_at - timestamp` (time to fix).

## Report schedule (the care plan tiers)

| `schedule` | Report window | Who gets it |
|---|---|---|
| `weekly` | the 7 whole days before the day it runs (UTC) | owner, blind copy to `our_copy_email` |
| `monthly` | the whole previous calendar month (UTC) | owner, blind copy to `our_copy_email` |
| `off` | none | nobody; failures are still logged and the owner is still alerted at the time |

`our_copy_email` defaults to `syntheticaiautomation@gmail.com` and cannot be switched off: a blank value falls back to it. With no owner email set, the report goes to `our_copy_email` alone.

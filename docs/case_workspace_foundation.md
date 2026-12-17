# Case workspace — foundation runbook

**Status:** slices 1 to 3 (cases, auth, schema; uploads, documents, soft delete; queue, worker, ingestion, sidecar, purge) MERGED to `dev` on 11 Dec 2026 as PRs #227, #228, #229 · slice 4 (analysis layer: confirmed playbook + rules, brief generation, approval queue) on `feat/case-workspace-slice4`, in review · **Design:** `Case_Workspace_Foundation_Design.md` (approved 30 Oct 2026 with amendments) · **Plan:** `Case_Study_Plan.md`

The case workspace is a feature-flagged router inside the existing API plus a separate worker process (`python -m workers.case_worker`). Cases, documents, jobs and audit live in the API's PostgreSQL next to the chat tables. Files live in the private `lawttorney-cases` bucket under `cases/{case_id}/`.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `CASE_WORKSPACE_ENABLED` | `0` | Mount `/pyapi/cases`. Off means every case path is 404. |
| `CASE_AUTH_MODE` | `jwt` | How the access token is checked: `jwt` = verify the HS256 signature here with `CASE_JWT_SECRET`; `node` = ask Node's user service (`CASE_NODE_VERIFY_URL`), no signing secret on this server. Any other value, or the chosen mode without its setting → every case route is 403 (fail closed). |
| `CASE_JWT_SECRET` | falls back to `USER_MEMORY_JWT_SECRET` | `jwt` mode: HS256 secret of Node's access token. Ignored in `node` mode. |
| `CASE_NODE_VERIFY_URL` | empty | `node` mode: Node's `POST /v2/api/user/auths/verify-token`, e.g. `https://test.lawttorney.com/v2/api/user/auths/verify-token` for dev. |
| `CASE_NODE_VERIFY_TIMEOUT_S` | `5` | `node` mode: per call (0.5–30). A timeout is 503 `auth_unavailable`. |
| `CASE_NODE_VERIFY_CACHE_S` | `120` | `node` mode: how long a confirmed token is remembered (under its sha256, never past its `exp`), so `/status` polling does not call Node each time. Also how long a user Node has just blocked can keep working. `0` = ask every time. |
| `CASE_JWT_CLAIM` | `userId` | Claim that carries the owner id; comma-separated list accepted. |
| `CASE_JWT_LEEWAY_S` | `30` | Clock skew tolerated on `exp` / `nbf`. |
| `CASE_AUDIT_VIEW_WINDOW_SEC` | `900` | `case_view` is written at most once per user per case per window (also covers `/status` polling). |
| `POSTGRES_URL` | required | The case store is Postgres-only. |
| `CASE_S3_BUCKET` | `lawttorney-cases` | Separate private bucket for case files (see Bucket below). |
| `CASE_S3_REGION` | `S3_REGION` (`ap-south-1`) | Region of that bucket. |
| `CASE_AWS_ACCESS_KEY_ID`, `CASE_AWS_SECRET_ACCESS_KEY` | empty | Optional key pair used only by the case client (an IAM user scoped to the case bucket). Both empty: boto3's default chain. One without the other is refused. |
| `CASE_S3_SSE` | `AES256` | `ServerSideEncryption` value `complete` expects on HEAD; anything else is rejected as `sse_missing`. |
| `CASE_MAX_FILE_MB` | `1024` | Per-file cap, checked at presign (declared) and complete (actual). |
| `CASE_MAX_DOCS_PER_CASE` | `500` | Counts uploading + stored documents. |
| `CASE_MAX_BYTES_PER_CASE_GB` | `5` | Same set, by size. |
| `CASE_PRESIGN_TTL_SEC` | `900` | Life of the presigned PUT. |
| `CASE_DOWNLOAD_TTL_SEC` | `300` | Life of a download URL. |
| `CASE_PURGE_GRACE_DAYS` | `7` | Soft delete → purge job `run_after`. |
| `CASE_JOB_MAX_ATTEMPTS` | `4` | `max_attempts` on ingest jobs created at complete. |
| `CASE_CLIENT_UPLOAD_ENABLED` | `0` | The client upload link: the lawyer's `/upload-link` routes and the public `/pyapi/case-upload`. Needs `CASE_WORKSPACE_ENABLED` too. Keep it off for real clients until the advocate's consent wording is in `config/case_client_consent.py`. |
| `CASE_CLIENT_LINK_DAYS` | `14` | Life of a link. |
| `CASE_RECORDINGS_ENABLED` | `0` | Write down audio and video. Off: they are stored as `unsupported`. Read by the API and the worker, so set it for both. |
| `CASE_TRANSCRIBE_MODEL` | `gemini-transcribe-1` | The speech model. An answer from any other model is refused (`transcribe_model`). |
| `CASE_RECORDING_MAX_MINUTES` | `180` | Longer recordings fail with `recording_too_long`. `/meta` shows it as `limits.recordings.max_minutes`. |
| `CASE_RECORDING_TIMEOUT_SEC` | `3600` | Worker: replaces `CASE_INGEST_TIMEOUT_SEC` for audio and video. |
| `CASE_TRANSCRIBE_PARALLEL` | `4` | Worker: parts of one recording read at the same time; also lines heard again at the same time. |
| `CASE_AMOUNT_CHECK_MODEL` | `gemini-3.8-flash` | Worker: the model that hears again every transcript line naming an amount (only names in `SUPPORTED_MODELS` of `core/case_amounts.py`; never another one quietly). Runs whenever recordings do. |
| `CASE_CLIENT_LINK_MAX_FILES`, `CASE_CLIENT_LINK_MAX_GB` | `100`, `2` | Caps of one link, fixed when it is made. The case's own caps still apply. |
| `CASE_CLIENT_EMAIL_ENABLED` | `0` | "Send link" by email. Works only when every setting below is there too; `/meta` then says `client_upload.email: true`. Otherwise the lawyer copies the link. |
| `CASE_CLIENT_UPLOAD_PAGE_URL` | empty | The app's upload page, `https`, without `#`. The emailed link is this plus `#<code>`. |
| `CASE_EMAIL_USER`, `CASE_EMAIL_PASSWORD` | empty | The Outlook (Microsoft 365) mailbox that sends, and its app password. The mailbox is also the sender's address. |
| `CASE_EMAIL_HOST`, `CASE_EMAIL_PORT` | `smtp.office365.com`, `587` | Outlook's mail server; the port must offer STARTTLS. The server must be able to reach it (some hosts block 587 going out). |

Worker (slice 3):

| Variable | Default | Meaning |
|---|---|---|
| `CASE_TMP_ROOT` | `<project>/case_tmp` | Scratch, one directory per job id; removed in a `finally`, swept at startup. |
| `CASE_JOB_LOCK_TTL_SEC` | `120` | Job lock; renewed every third of it. A worker that misses it loses the job. |
| `CASE_INGEST_TIMEOUT_SEC` | `900` | Extraction child killed after this; the attempt is `timeout` (transient). |
| `CASE_WORKER_POLL_SEC` | `2` | Idle sleep between claims. |
| `CASE_WORKER_SHUTDOWN_GRACE_SEC` | `30` | On SIGTERM, how long a running job may finish before it is released. |
| `CASE_HOUSEKEEPING_INTERVAL_SEC` | `600` | Expire stale uploads, sweep scratch, prune worker rows. |
| `CASE_UPLOAD_EXPIRE_HOURS` | `24` | `uploading` rows older than this become `expired`; a stray object is deleted. |
| `CASE_TMP_SWEEP_AGE_SEC` | `3600` | Age of a leftover `case_tmp/{job_id}` before the sweep removes it. |
| `CASE_RETRY_BACKOFF_SEC` | `30,120,600` | Delay before attempt 2, 3, 4… of a transient failure. |
| `CASE_CLASSIFY_ON_INGEST` | `0` | Gemini kind classification after extraction (bounded, never fatal). Off until evaluated. |
| `CASE_WORKER_METRICS_PORT` | `0` | Prometheus listener on `127.0.0.1:PORT`; `0` = none. |
| `CASE_WORKER_STALE_SEC` | `180` | Health: a worker unseen for longer is not live. |

There is no in-process concurrency setting: one job per process, run more processes (systemd unit copy or `--scale case-worker=N`); the queue is claimed with `SKIP LOCKED`.

## Identity and status contract

Every route needs the service key (`X-API-Key`) **and** `Authorization: Bearer <jwt>`. The owner of a case is the token's `userId`. There is no unsigned mode.

| Answer | `error` / `detail.code` | Meaning |
|---|---|---|
| 401 | `token_missing` | No `Authorization: Bearer` header. |
| 401 | `token_invalid` | Malformed, forged, issued to another user, or (node) the user does not exist. Sign in again. |
| 401 | `token_expired` | Genuine but past `exp`. The app refreshes it (`/v2/api/user/auths/refresh`) and retries once. |
| 403 | `user_blocked` | `node` mode: Node says the account is blocked. |
| 403 | `forbidden` (plain message) | Feature on but the sign-in check not configured on this server. |
| 503 | `auth_unavailable` | `node` mode: Node could not be asked (down, timeout, an HTML or 5xx answer). Fail closed; retry later, do not sign the user out. |
| 404 | `not_found` | Case or document does not exist **or belongs to someone else**. Every case path, `/meta` included, is 404 when the feature is off. |

`node` mode sends `POST CASE_NODE_VERIFY_URL` with the token in the `accesstoken` header and `{"userId": <the token's userId, a number when numeric>}`; only 200 with `"status": true` (and, when present, the same `data.userId`) is a yes. Only Node's own JSON refusals (`"status": false`) are treated as a verdict on the token. An already expired token is refused without asking Node. Tokens, emails and Node's answers are never logged. Health reports `auth_mode` and `auth_configured` (an unconfigured sign-in check makes the entry `warn`).

For local calls in `jwt` mode mint a token (`node` mode needs a real token from the app):

```
python scripts/mint_dev_jwt.py --user-id 42 --ttl 3600
```

## Schema

Created in code by `core/case_store.py` under a transaction advisory lock, versioned in `case_schema_version`. Version 1 creates `cases`, `case_documents`, `case_jobs`, `case_audit`, `case_workers` and their indexes. Version 2 adds `case_documents.s3_etag` (plus a partial index) and `case_documents.stored`. The ETag is a **hint only**: `complete` reports a sibling with the same ETag and size as `duplicate_hint`, and the worker marks `duplicate` after it has hashed the bytes and found a `ready` sibling with the same SHA-256; extraction is never skipped on ETag + size alone (an ETag collision with different bytes is possible). `stored` is set when `complete` accepts the object and drives the caps, `doc_count` / `bytes_total` and download, so an ingest failure (object retained) and a complete-time rejection (object deleted) can both be `failed` without the accounting guessing from status. The migration backfills `stored` from the status of rows written by a version 1 server. Version 3 adds `purged_at` on `cases` and `case_documents` and `stopped_at` / `current_job_id` on `case_workers`. Version 4 (slice 4) adds `case_briefs`, `case_suggestions` and the one-brief-in-flight partial unique index on `case_jobs`. Version 5 adds `cases.opposite_party`, `case_briefs.open_deadline` (what the list screen shows without opening the brief) and `case_suggestions.choice`. Version 6 adds `case_upload_links` (one live link per case, only the SHA-256 of its code) and `case_documents.link_id`. Version 7 adds `cases.client_email`, `cases.client_phone` and `sent_to` / `sent_at` / `send_error` on `case_upload_links`. Version 8 adds `case_documents.recording`. To migrate, append `(9, [statements])` to `MIGRATIONS`; never edit an applied version.

## Endpoints

All under `/pyapi/cases`, all rate-limited with the gateway's per-key limiter.

| Method | Path | Does | Audit |
|---|---|---|---|
| GET | `/meta` | UI suggestions and limits (caps, supported extensions); each matter type says whether it `has_checklist` | |
| POST | `` | create case (201) | `case_create` |
| GET | `` | list own cases, `?view=` one tab (`active`, `needs_attention`, `processing`, `brief_ready`, `archived`; omitted: all), `?matter_type=`; `counts` per tab | |
| POST | `/search` | the same list narrowed by words: body `{q, view?, matter_type?, limit?, offset?}`. Searches title, client, opposite party, case number and CNR. A POST so that names never reach an access log | |
| GET | `/{case_id}` | case detail | `case_view` (throttled) |
| PATCH | `/{case_id}` | intake fields, `status` active/archived | `case_update` (field names) |
| GET | `/{case_id}/status` | polling: `documents` counts by status, `pending`, `doc_count`, `bytes_total` | `case_view` (throttled) |
| DELETE | `/{case_id}` | soft delete case: tombstone, tombstone documents, cancel queued ingest jobs, schedule purge | `case_delete` |
| POST | `/{case_id}/documents/presign` | reserve a document row and return a presigned PUT (201) | `doc_presign` |
| POST | `/{case_id}/documents/{doc_id}/complete` | verify the object and queue it (idempotent); `duplicate_hint` names a stored sibling with the same ETag and size | `doc_complete` (`doc_id:outcome`) |
| GET | `/{case_id}/documents` | list, `?status=` filter, per-status `counts` | |
| GET | `/{case_id}/documents/{doc_id}` | detail | |
| GET | `/{case_id}/documents/{doc_id}/download` | short-lived presigned GET | `doc_download_url` |
| DELETE | `/{case_id}/documents/{doc_id}` | soft delete document, cancel its queued ingest job, schedule purge | `doc_delete` |

**A row of the list** is the case plus `brief` (latest: `brief_id`, `version`, `status`, `finished_at`), `documents_processing`, `documents_failed`, `missing_documents_pending`, `conflicts_pending`, `suggestions_pending`, `next_deadline` (`deadline_id`, `rule`, `date`, `uncertain`, `days_left`), `has_checklist` and `needs_attention`. The next deadline is the earliest step the papers do not show as done, so it may be in the past. A case needs attention when a document failed, a missing document or a conflict is waiting for a decision, or the next deadline is past or within 15 days.

## Upload flow

1. **presign**: body `{filename, size_bytes, content_type?, client_sha256?}`. The filename is sanitised (path, control and reserved characters removed, Unicode kept) and the extension decides the type; the server picks the canonical `Content-Type` and signs it. Key: `cases/{case_id}/raw/{doc_id}.{ext}`. The row is `uploading` and already holds a slot against the caps. `duplicate_hint` names an existing document with the same client hash (a warning for the UI, never enforced).
2. **browser PUT** to `upload.url` with exactly `upload.headers`. Encryption comes from the bucket default.
3. **complete**: HEAD (exists, size equals the declared size and is within the cap, `ServerSideEncryption` equals `CASE_S3_SSE`), then a ranged GET of the first 8 KB sniffed against the extension. Outcome: `queued` (+ one `ingest` job, enforced unique per document) or `unsupported` (audio and video while `CASE_RECORDINGS_ENABLED` is off: stored, no job; `POST …/read` queues them once it is on). The answer carries `stored: true` and, when a stored sibling has the same ETag and size, `duplicate_hint`; that hint is advisory and the job is queued regardless. Calling complete again returns the row unchanged.

Rejections mark the row `failed` with `error_code`, delete the object (by version id) and answer:

| Code | HTTP | Where |
|---|---|---|
| `unsupported_type` | 422 | presign; `allowed` lists the extensions |
| `file_too_large` | 413 | presign |
| `case_doc_cap`, `case_bytes_cap` | 413 | presign |
| `case_not_active` | 409 | presign on an archived case |
| `object_missing` | 409 | complete before the PUT landed |
| `size_mismatch`, `sse_missing`, `mime_mismatch` | 422 | complete |
| `storage_error` | 503 | complete, S3 unreachable (row stays `uploading`, retry later) |
| `not_downloadable` | 409 | download of a row that is not `stored` (`uploading`, rejected at complete, `expired`) |

Supported extensions: `pdf docx xlsx csv txt md png jpg webp` (ingested; same set as the chat upload) and `mp3 wav m4a aac ogg opus flac amr mp4 mov mkv webm 3gp avi` (see Recordings; stored as `unsupported` while the switch is off). Images must match exactly (a PNG under `.jpg` is a mismatch); text extensions accept any clean UTF-8/UTF-16 text; executables, legacy `.doc`, zips that are not Word or Excel packages and unknown binaries are mismatches.

Document statuses: `uploading → queued | unsupported | failed`, then (slice 3) `queued → processing → ready | duplicate | failed`, housekeeping `uploading → expired` after 24 h, and `any → deleted` on soft delete. `duplicate` is only ever set by the worker, with `duplicate_of` pointing at the `ready` document whose SHA-256 matched.

## Client upload link

The lawyer clicks "Send link" and we email the client a link for the case, or the lawyer copies a link and passes it on. The client has no account: they open our page, agree to one paragraph, and send files into that case. Code: `core/case_client_upload.py`, `core/case_email.py`; both doors share `core/case_uploads.py`, so a file is checked, stored and read the same way whoever sent it. A document says where it came from in `source` (`lawyer` / `client`).

**Lawyer's side** (under `/pyapi/cases/{case_id}`, service key + login, owner only):

| Method and path | Does | Errors |
|---|---|---|
| `POST /upload-link` body `{"from_name"?}` | Makes a link (201). `from_name` is shown to the client. `code` is in this answer only; we keep its hash. A link made earlier for the case stops working. | 409 `case_not_active`; 404 `client_upload_off` |
| `POST /upload-link/send` body `{"from_name"?, "email"?, "reply_to"?}` | Makes a link and emails it (201). Goes to `email`, which is then saved on the case (not if it was refused), or to the case's `client_email`. `reply_to` is the lawyer's own address. Answers like the row above plus `sent_to`, `sent_at`; `code` is the emailed one, for a "Copy link" beside it. | 422 `email_required`, `email_refused`; 409 `just_sent` (same address within a minute), `case_not_active`; 429 `email_limit`; 503 `email_off`, `email_not_sent`; 404 `client_upload_off` |
| `GET /upload-link` | Latest link: `state` (`active`, `expired`, `off`), `expires_at`, `files_received`, `bytes_received`, `last_received_at`, `first_opened_at`, `consent_at`, `sent_to`, `sent_at`, `send_error`. | 404 `no_upload_link` |
| `DELETE /upload-link` | Switches it off. Files already received stay. | 404 `no_upload_link` |

**The email** (`config/case_client_email.py`, our draft, English and Marathi) comes from our Outlook mailbox under the lawyer's name ("Adv. S. Rao via Lawttorney"); a reply goes to `reply_to`. It never comes *from* the lawyer's address, which mail services would refuse. It names the advocate and nothing about the case, in case the address is wrong. Every send is a new link, because only the hash of the old one is kept: the old link ends, also when the email then fails (the answer is an error, `send_error` says why, and sending again makes another). `sent_at` means the mail service took it, not that it was delivered; a bounce is not seen, `first_opened_at` is the proof. Limits per 24 hours: 10 emails per case, 100 per lawyer. `from_name` and `reply_to` are what the app sends; we have no list of lawyers' names to check them against.

**Outlook's password login ends.** Microsoft switches SMTP login with a password off by default at the end of December 2026; a Microsoft 365 administrator can switch it back on, and the last day is to be announced in the second half of 2027 ([Exchange team, 27 Jan 2026](https://techcommunity.microsoft.com/blog/exchange/updated-exchange-online-smtp-auth-basic-authentication-deprecation-timeline/4489835)). When it stops, "Send link" answers 503 `email_not_sent`, the log says `Client email not sent error=SMTPAuthenticationError code=535`, and copying the link still works. The lasting way is Microsoft Graph's `sendMail` with an app registration limited to this one mailbox; only `LinkMailer` in `core/case_email.py` changes. The mailbox may keep a copy of each email in Sent Items, links included, so keep it to few people.

**The address the client gets** is built by the frontend when the lawyer copies it: `<app>/<upload page>#<code>`. The code goes after `#` because a browser never sends that part to a server; the page reads it and passes it in the `X-Upload-Code` header. It must never be put in a path or a query string, which servers log. The page should not load third-party scripts.

**Client's side** (`/pyapi/case-upload`, no service key and no login, `X-Upload-Code` on every call):

| Method and path | Does | Errors |
|---|---|---|
| `GET` (the prefix itself) | What the page shows: `from_name`, `expires_at`, `consent` (`agreed`, `version`, `text` in `en` and `mr`), `limits` (`max_file_bytes`, `files_left`, `bytes_left`, `extensions`), `files` sent through this link. Opening it uses nothing up. | 404 `link_not_found`; 410 `link_expired`, `link_off` |
| `POST /consent` body `{"version", "lang"}` | Records what the client agreed to. Asked once per case: when `consent.agreed` is already `true`, the page skips the paragraph. | 409 `consent_changed` (reload the page) |
| `POST /documents/presign` | Same body as the lawyer's presign; answers `file_id` and `upload`. | 403 `consent_required`; 413 `link_file_cap`, `link_bytes_cap`, `file_too_large`; 422 `unsupported_type` |
| `POST /documents/{file_id}/complete` | Same checks as the lawyer's complete. | 404 `file_not_found`; 409 / 422 as in Upload flow |

**Consent is asked once per case.** A new link keeps the consent given on an earlier link of the same case, with the time the client agreed (so `consent_at` can be earlier than the link). It is asked again only when the wording changes (`VERSION` in `config/case_client_consent.py`), when the new link is emailed to a different address than the one that agreed, or for another case. The client has no account and never sees the Terms of Use, so the paragraph itself says that an outside AI service reads the papers.

A file is `uploading`, `received` or `rejected` to the client. Whether we could read it, or already had it, is for the lawyer only. The answers never carry the case id, title, parties or the lawyer's own files, and there is no download or delete. Received files are read automatically; a brief runs only when the lawyer asks. Calls are limited to 300 a minute per address and 120 per link (never per `X-API-Key`, which anyone can make up), so `TRUSTED_PROXY_IPS` must be set behind nginx. Deleting the case ends the link, archiving it pauses the link, and the purge blanks `from_name` and `sent_to`. The case's `client_phone` is kept for a later one-time code; nothing uses it yet.

## Tests

```
# fast suites (no database, no AWS)
EMBEDDING_SERVICE_URL=http://127.0.0.1:9 python -m pytest tests/test_case_jwt_auth.py tests/test_case_auth.py tests/test_case_auth_node.py tests/test_case_routes.py tests/test_case_health.py tests/test_case_sniff.py tests/test_case_s3.py tests/test_case_documents.py tests/test_case_extract.py tests/test_case_worker.py tests/test_case_brief.py tests/test_case_screens.py tests/test_case_client_upload.py tests/test_case_send_link.py tests/test_case_recordings.py -q

# Postgres-backed suites (throwaway schema per run)
docker run --rm -d --name case-pg -e POSTGRES_PASSWORD=t -p 5433:5432 postgres:16-alpine
TEST_POSTGRES_URL=postgresql://postgres:t@localhost:5433/postgres python -m pytest tests/test_case_store_pg.py tests/test_case_store_pg_docs.py tests/test_case_store_pg_jobs.py tests/test_case_store_pg_briefs.py tests/test_case_store_pg_links.py -q
```

Without `TEST_POSTGRES_URL` the Postgres suites skip locally; with `CI=true` they fail. CI: `.github/workflows/ci-case-workspace.yml` starts a Postgres service and runs all the case suites (PyMuPDF, python-docx and openpyxl are installed for the extraction fixtures; Vision OCR is monkeypatched, so no credentials are needed). `tests/test_case_s3.py` checks the real boto3 parameters with `botocore.stub` (no network); `tests/case_support.FakeCaseS3` stands in for S3 everywhere else.

`GET /pyapi/health` carries a `case_workspace` entry: `{"status": "off"}` with the flag off; with it on, `ok` plus `schema_version`, `bucket`, `latency_ms` and `queue` (`workers_live`, `last_seen_age_s`, `queued` = runnable now, `scheduled` = queued with `run_after` still ahead, such as a purge in its grace period or a retry in backoff, `running`, `oldest_queued_s`), `warn` when runnable jobs are queued and no worker has been seen within `CASE_WORKER_STALE_SEC` (overall health degrades), or `error` when the store is unreachable. An idle worker heartbeats every 60 s, so an empty queue does not make it look gone.

Error bodies: case routes raise `HTTPException(detail={"code": ...})`. The gateway keeps its envelope (`error`, `message`, `request_id`), puts the specific code in `error` and adds the object as `detail`, so clients read `detail.code`. Request-validation failures on `/pyapi/cases` answer `detail: {"code": "validation_error", "fields": [...]}` and their request body is never logged (case titles, filenames).

## Logging rule

Case code logs ids, counts, codes and durations only. Never a title, client name, filename, extracted text or anything a lawyer typed. Helpers that take a name for log lines receive the `doc_id`. `tests/test_case_documents.py::test_no_filename_or_content_appears_in_logs` runs a sentinel filename and sentinel content through presign, complete, list, download and delete with a handler on every case logger.

## Bucket (decision 4, final 30 Oct 2026)

Case files live in a **separate private bucket**, `lawttorney-cases` (`CASE_S3_BUCKET`, region `CASE_S3_REGION`, default `ap-south-1`). Not a `cases/` prefix in the public `lawttorney` bucket: Block Public Access and versioning are bucket-wide, and the judgment pipelines' credentials must not be able to write or delete client files. Keys are always `cases/{case_id}/...`; there is no prefix setting.

Bucket configuration (created by the admin):

- Block Public Access on (all four settings); versioning on; default encryption SSE-S3 (`AES256`).
- Lifecycle: abort incomplete multipart uploads after 1 day; expire noncurrent versions after 30 days as a backstop to purge.
- CORS for the web origins: `PUT`, `GET`, `HEAD`; allowed headers `Content-Type`, `x-amz-server-side-encryption`; expose `ETag`.
- IAM policy for the API and worker credentials, scoped to `arn:aws:s3:::lawttorney-cases/cases/*` (plus `s3:ListBucket` / `s3:ListBucketVersions` on the bucket with a `cases/` prefix condition): `s3:PutObject`, `s3:GetObject`, `s3:GetObjectVersion`, `s3:DeleteObject`, `s3:DeleteObjectVersion`. No other principal has access.

### Real-bucket smoke test (run once, before the slice 2 PR opens)

```
python scripts/case_bucket_smoke.py --base https://tool.lawttorney.com --api-key "$API_KEY" \
    --secret "$CASE_JWT_SECRET" --user-id 42 --origin https://tool.lawttorney.com \
    --bucket lawttorney-cases --region ap-south-1
```

It walks presign → CORS preflight from the web origin → PUT with the signed headers → complete (sniff and SSE verified) → download URL serves the same bytes with the filename in `Content-Disposition` → anonymous GET and HEAD of the raw key are 403 → a PNG under `.pdf` is rejected and its object removed → soft delete. Every step prints PASS or FAIL and the exit code is non-zero on any failure. The script has not been run yet: it waits for the bucket.

## Worker (slice 3)

```
python -m workers.case_worker            # loop; SIGTERM stops cleanly
python -m workers.case_worker --once     # claim and run at most one job, print the outcome (ops / smoke)
python -m workers.case_worker --types purge
```

Deployment: `deploy/systemd/lawttorney-case-worker.service` (enable when the flag goes on; `TimeoutStopSec=90` covers the shutdown grace) or the `case-worker` service in `deploy/docker-compose.prod.yml` under the `cases` profile. On the dev box, `.github/workflows/deploy.yml` restarts it on every deploy like the background runner (SIGTERM drain, then `nohup python -m workers.case_worker >> logs/case_worker.log`). The worker refuses to start with `CASE_WORKSPACE_ENABLED` off (exit code 2).

**Job lifecycle.** `claim_job_sync` is the only `SKIP LOCKED` query: it takes the next `queued` job whose `run_after` has passed, or a `running` job whose `lock_expires_at` has passed (dead worker; the lost attempt is written to `history` with `worker_lost`). Every claim counts an attempt. A guard thread renews the lock every `ttl/3`; if a renewal fails the job belongs to someone else and the worker writes nothing more for it (the extraction child is killed). `finish_job_sync` is guarded by `locked_by`, so a late finish after a reclaim is ignored.

| Attempt ends with | Document | Job |
|---|---|---|
| success | `ready` (or `duplicate`) | `done` |
| permanent error (`encrypted_pdf`, `empty_pdf`, `corrupt_file`, `object_missing`, `size_mismatch`, `unsupported_type`; recordings: `no_audio_track`, `no_speech`, `recording_too_long`, `transcribe_model`) | `failed`, `error_code` set, object kept, still counted and downloadable | `failed` |
| transient error (`extract_error`, `ocr_error`, `transcribe_error`, `timeout`, `storage_error`, `internal`), attempts < max | back to `queued` with the last `error_code` | `queued`, `run_after = now + backoff` |
| transient error at `max_attempts` | `failed` | `failed` |
| reclaimed more often than `max_attempts` | `failed`, `worker_lost` | `failed`, `worker_lost` |
| lock lost mid-job | untouched (the new owner continues) | untouched |
| SIGTERM after the grace period | back to `queued` | `queued` now, attempt not counted (`release`) |
| document deleted meanwhile | tombstone untouched | `cancelled` (`doc_deleted`) |

**Ingest.** Download by key and `s3_version_id` (streamed, sha256 computed on the way; size must equal the row) → **authoritative dedupe**: a `ready` sibling in the same case with the same sha256 makes this document `duplicate` (`duplicate_of`), with its own copy of the sibling's sidecar re-stamped with its `doc_id`, so a later purge of the original takes nothing away from it. Client hashes and ETags never decide this. Otherwise → extraction in a **spawned child process** per job (`core/case_extract.py`; `spawn`, not `fork`, so the child inherits neither the psycopg pool nor boto's sockets) through the three public wrappers in `core/file_processor.py` (`extract_pdf_pages`, `extract_image_page`, `extract_office_text`, additive, given the `doc_id` as their log name) → sidecar → optional kind classification → row `ready` with `page_count`, `chars_total`, `ocr_pages`, `extractor`, `text_key`, `meta_key`.

Why a child process: PyMuPDF, python-docx and a stuck Gemini call cannot be interrupted from a thread, and restarting the whole worker would abort the other jobs in flight. The parent polls the child, kills it (`Process.kill`) on `CASE_INGEST_TIMEOUT_SEC`, on a lost lock or on shutdown, and reads the result from `case_tmp/{job_id}/result.json`; a child that dies without a result is a transient `extract_error`.

PDF policy (the chat upload path's, plus one case-only rule): text layer per page plus raster coverage; pages whose layer is a scanner app's junk OCR, image-backed pages with no layer, and (case workspace only, 14 Dec 2026) pages whose text is drawn as 20 or more small images covering 10% of the page over a layer of at most 600 characters (the India Post tracking printout) are re-read with Vision OCR one page at a time (cached per file hash and page in `chroma_store/.ocr_cache`); a garbled non-Latin layer or junk on most pages sends the whole file to OCR. OCR that returns nothing for the whole file (or for three or more pages) is `ocr_error`, transient, so an expired key retries instead of producing an empty sidecar.

**Sidecar** `cases/{case_id}/extracted/{doc_id}/text.jsonl`, one JSON object per line, `doc_id` on every line:

```json
{"doc_id":"…","unit":"page","page":3,"index":2,"heading":null,"text":"…","source":"layer","confidence":null,"chars":1830}
{"doc_id":"…","unit":"page","page":4,"index":3,"heading":null,"text":"…","source":"ocr","confidence":null,"chars":910}
{"doc_id":"…","unit":"section","page":null,"index":0,"heading":"1. Background","text":"…","source":"docx","confidence":null,"chars":640}
{"doc_id":"…","unit":"sheet","page":null,"index":0,"heading":"Ledger","text":"…","source":"xlsx","confidence":null,"chars":2210}
```

`page` is 1-based and authoritative for PDFs and images (empty pages are written with `text: ""`), `null` for DOCX / TXT / MD sections (blocks of at most 4000 characters at paragraph boundaries; `heading` is the first paragraph when it looks like one) and for XLSX / CSV sheets. `source` is `layer`, `ocr`, `docx`, `text`, `xlsx` or `csv`; `confidence` is reserved (the OCR helpers do not report one). A duplicate's lines also carry `duplicate_of`. `meta.json` next to it: `sidecar_schema`, ids, `ext`, `size_bytes`, `sha256`, `extractor` (`pdf_text` | `pdf_text+ocr_pages` | `pdf_ocr` | `image_ocr` | `docx` | `xlsx` | `csv` | `txt` | `md`), `page_count`, `chars_total`, `ocr_pages`, `lines`, `duplicate_of`, `created_at`.

**Housekeeping** (startup and every `CASE_HOUSEKEEPING_INTERVAL_SEC`): `uploading` rows older than `CASE_UPLOAD_EXPIRE_HOURS` → `expired` (never counted; a stray object is deleted; audit `doc_expire` by user `system`); `case_tmp/{uuid}` directories older than `CASE_TMP_SWEEP_AGE_SEC` removed (`core/file_gc.py` never touches `case_tmp`, which lives outside `uploads/`, `chroma_store/` and the system temp dir); worker rows unseen for a week pruned.

**Metrics.** `lawtech_case_jobs_total{type,outcome}` and `lawtech_case_ingest_seconds`, served by the worker itself on `127.0.0.1:CASE_WORKER_METRICS_PORT` (a separate process cannot share the API's multiproc dir).

Inspecting the queue:

```sql
SELECT type, status, COUNT(*) FROM case_jobs GROUP BY 1, 2;
SELECT job_id, doc_id, attempts, last_error_code, run_after, locked_by, lock_expires_at
  FROM case_jobs WHERE status IN ('queued','running') ORDER BY priority, run_after;
SELECT worker_id, last_seen_at, stopped_at, current_job_id, jobs_done, jobs_failed FROM case_workers;
```

## Deletion and purge

Soft delete (API) tombstones the row(s), cancels queued ingest jobs (never purge jobs) and inserts a `purge` job with `run_after = now + CASE_PURGE_GRACE_DAYS`. The purge job (worker) first checks the target is still `deleted` (`purge_target_sync`; a live row makes the job `cancelled` with `purge_refused`), then lists **every object version and delete marker** under the document's raw key and `extracted/{doc_id}/` folder, or under `cases/{case_id}/` for a case, and deletes them by `VersionId` in batches of 1000 (`delete_all_versions`, which refuses any prefix that is not one of those three shapes). Then it blanks `filename` on the tombstoned document row(s) and, for a case, `title`, the parties, `client_email`, `client_phone`, `case_number`, `cnr` and `objective` on the case row, sets `purged_at`, and writes `doc_purge` / `case_purge` audit rows with the number of versions deleted. Categorical fields (`stage`, `forum`, `matter_type`, `our_side`) and hashes stay. Ids are never reused. A purge that cannot reach S3 is `storage_error` and retried with the normal backoff; the bucket lifecycle rule (noncurrent versions expire after 30 days) is the backstop if it keeps failing.

## Logging rule, worker side

The worker logs `job_id`, `doc_id`, `case_id`, sizes, page and line counts, codes and durations. Scratch files are `case_tmp/{job_id}/{doc_id}.{ext}`; the extraction helpers receive the `doc_id` as their log name; exceptions go through `short_err`. `tests/test_case_worker.py::test_no_filename_or_text_in_worker_logs` and `tests/test_case_extract.py::test_no_filename_or_text_in_extraction_logs` run a sentinel filename and sentinel content through ingest, failure and purge with a handler on every case logger and the file-processor logger.

## Analysis layer (slice 4): playbook, brief rules, brief generation

**Status:** built on `feat/case-workspace-slice4` (off `dev` d12d8a9). The config is confirmed; the brief pipeline, the `brief` job, the brief and suggestion endpoints and the approval permission check are wired. Anything that needs the ten test cases, the answer keys or the graders stays held; the evaluation harness may be scaffolded but not run.

**Provenance.** The legal content comes from the Case Workspace lawyer questionnaire (blank sent 18 Nov 2026). Three returns exist:

| Return | What it is | How it is used |
|---|---|---|
| 7 Dec 2026, the advocate's own answers (Word for the web) | Tables B1 to B5 corrected, C1/C2/C4, D1 (12 rows), D3, E1, F1 answered; most free-text lines blank | **Built from.** Every such entry is `status: "confirmed"` and quotes his words in `lawyer_answer`. |
| 9 Dec 2026, "Final" copy (desktop Word) | Same answers plus a proposal layer that fills every blank, written about the advocate in the third person; one of his answers changed (B1 "Anything missing": "NA" to three additions). | Each item became one switch in `config/case_rules.PROVISIONAL`, default = the stricter reading, and was put to him on the 9 Dec sign-off sheet (`Cheque_Playbook_Signoff_2026-12-09.md`). |
| **11 Dec 2026, the sign-off sheet returned** (answers highlighted, not ticked) | Q1 yes: keep all three B1 additions. Q2 option B: a return reason other than insufficient funds is **met-but-flagged**, never a verdict. Q3: India-only recordings. No objection to the Part 3 defaults. | **Every switch is `status: "confirmed"` at its 9 Dec value**, with `decided_by: "Sagar Dipak Giri"`, `decided_on: 2026-12-11`. The playbook carries `confirmed_on` / `confirmed_by`; the three B1 additions are confirmed elements that keep their switch, so a later "no" still removes them by config. `PROVENANCE` records the confirmation. |
| **16 Dec 2026, follow-up answers** (relayed by the product owner; the writer is not named) | The India-only rule for recordings does not need to stay. Uploading the chat text and photos separately, instead of a WhatsApp ZIP, is acceptable. Clients and advocates have not yet been told about outside AI services, and no consent has been taken. | `h3_recordings_india_only` is now `False`. ZIP files stay refused. Consent comes before real client papers: the Terms of Service for the lawyer, `config/case_client_consent.py` for the client. |

Where his cell lost its first word (B1 row 3, B2 rows 4 and 5, C1 Document inventory) the readable part is built and the gap is marked (`placement_pending_confirmation` on the inventory section; not covered by the sign-off, still open). B1 row 1 was left blank by him: the draft wording stands as `status: "draft"`; the 9 Dec gloss on it (s.139 presumption, flag when only the client's word supports the debt) is the confirmed switch `b1_row1_presumption_gloss`.

**Files.**

| File | Holds |
|---|---|
| `config/case_playbooks/cheque_dishonour_ni138.py` | B1 elements (6 + 3 confirmed additions), B2 documents per element with `often_missing`, B3 deadlines with `counts_from` / `when_unknown` / service rules **and the anchor wiring** (`anchor`, `fallback_anchor`, `derived_from`, `check_against`, `check_fallback`), B4 defences with frequency, B5 stage map. |
| `config/case_rules.py` | C1 section order, D1 matrix, D3 phrases, E1 approvals, the 13 confirmed switches (`decided_by` / `decided_on`), `PROVENANCE`. |
| `core/case_playbook.py`, `core/case_rules.py` | Pydantic schemas + loaders. `active_elements(switch_on)` drops any element whose switch is off; `can_approve` / `can_reject(kind, role, involves_filing_or_deadline)` hold the advocate's E1 answer but are not enforced (see Suggestions below); a confirmed switch must record who decided it and when. |
| `core/case_brief_schema.py` | `BriefDraft`: what the model returns (every item cites a pack label `D1..Dn` + page; `Anchor` dates by kind; `ReturnMemo` verbatim). Stored side: `Check`, `DeadlineRow`. |
| `core/case_brief_prompt.py` | `build_pack(documents, sidecars, max_chars)`: labels ready documents in upload order, keeps every document's head, cuts the longest from the end under `CASE_BRIEF_MAX_INPUT_CHARS`, lists unread pages per document (F2) and documents with no readable text (media, duplicates, failed). `build_prompt`: D1 rows as STATE / FLAG ONLY / NEVER, D3 phrases, C3 never-trust list, the playbook's elements, documents, deadline anchors, defences and stage map, the B1a return-reason instruction, then the pack. |
| `core/case_brief_llm.py` | The one model call, on `core/bench_research_llm.py`'s guard: `CASE_BRIEF_MODEL` (default `gemini-3.8-flash`) must be in `SUPPORTED`, the response must come from that model (Google re-routes retired names without an error), `finish_reason == STOP`, parse under the schema. Transient errors retried twice on the same model; nothing falls back to another model. |
| `core/case_deadlines.py` | B3 arithmetic. The model supplies anchor dates with cites; the code counts (days; calendar months end-of-month clamped; first day excluded). Every row is a flag (D1 row 1) and shows the date counted from and the computed date; a fallback anchor or an inferred / client-word date makes the row `computed_uncertain`; no date makes it `unknown` with the playbook's `when_unknown` line. The complaint window starts the day after the 15-day window ends. |
| `core/case_brief_filter.py` | The rules applied to the model's answer: cites resolve to document ids and pages in range (unread pages refused); ungrounded items move to Unverified claims; row 3 absence rewritten to the D3 form ("Proof that X: Not found in the uploaded documents"); rows 6 / 8 / 11 removed; row 4 statute paraphrase moved unless retrieved text was supplied; row 7 both sources or moved; row 12 defect conclusions turned into flags; rows 9 / 10 pending; snapshot capped at five lines; summary length noted; an evidence row for every active element (`review` for advocate-review rows, B1a met-flagged with the memo reason verbatim and its page, OCR-sourced values flagged, s.139 gloss). Emits `Check` records of everything it changed. |
| `core/case_brief.py` | `run_brief_job`: sidecars from S3 -> pack -> prompt -> model -> filter -> `case_briefs` (`ready`) + `case_suggestions` (`pending`). Permanent errors (configuration, model mismatch, no readable documents) fail the brief at once with a code the advocate sees; transient ones retry through the queue. Statute retrieval is a hook (`statute_lookup`) left unwired, so Applicable law is references only (D1 row 4). |
| `core/case_quotes.py` | Whether a quoted passage is on the page it is cited to. Letters and digits only, so line breaks and punctuation never decide. Each cite gets `quote_check`: `found`, `other_page` (with `quote_found_on`), `not_found`, or null when it cannot be told (a cut page, or a table whose words are all there in another order). A wrong quote is kept and marked, never removed; `checks` carries the document label and page only. |
| `core/case_store.py` schema v4, v5 | `case_briefs` (versions per case; `brief`, `checks`, `inputs`, `meta` JSONB; one `queued`/`running` brief per case, enforced by a partial unique index on `case_jobs`), `case_suggestions` (one row per `(case_id, key)`: a later brief that proposes the same thing updates the payload and keeps the decision, E2; a pending row the latest brief no longer raises becomes `closed` and opens again if a later one raises it). The key of a missing paper follows the paper (`paper_sorts` in the playbook), so a decision survives a new wording; next steps and client questions are still compared as written. Case purge blanks both. |
| `workers/case_worker.py` | Job type `brief` dispatched to `run_brief_job`; a failed job always fails its brief row; metric `lawtech_case_brief_seconds`. `--types brief` runs a brief-only worker. |
| `scripts/case_playbook_render.py` | Markdown of playbook + rules with the advocate's words, the status and the decision on every line. |
| Tests | `tests/test_case_playbook.py`, `tests/test_case_rules.py` (data pinned to 7 + 11 Dec), `tests/test_case_deadlines.py`, `tests/test_case_brief.py` (pack, prompt, filter, orchestration with a fake model, worker dispatch, routes, approvals, E2 carry-over, purge), `tests/test_case_store_pg_briefs.py` (the SQL). |

**Endpoints (slice 4).** All under `/pyapi/cases/{case_id}`, same auth as the rest (service key + JWT), owner-scoped (someone else's case is a 404).

| Method and path | Does | Errors |
|---|---|---|
| `POST /brief` | Queues one brief over the ready documents; 202 with the brief row (`status: queued`, `version`). | 409 `brief_in_progress` while one is queued or running; 409 `no_ready_documents`; 409 `case_not_active`. |
| `GET /brief` | Latest brief with `status` (`queued` / `running` / `ready` / `failed`), `brief` (sections in C1 order, `deadlines`, `parties`, `anchors`, `footer`), `checks`, `meta` (usage, usd, documents used, unread pages), `error_code` / `error_detail`. Which model wrote the brief is stored (`case_briefs.model_requested`, `model_version` and the same keys in `meta`) but never sent to the browser, and model and company names are taken out of `error_detail` (user, 17 Dec 2026). Poll this or `/status` (`brief`, `suggestions_pending`). | 404 when no brief exists. |
| `GET /briefs`, `GET /briefs/{brief_id}` | Versions without bodies; one version with body. | |
| `GET /suggestions?status=&kind=` | The approval queue with counts per status. `kind`: `missing_document`, `next_step`, `client_question`, `conflict`. | 422 `bad_status`. |
| `POST /suggestions/{id}/approve`, `.../reject` (body `{"note"}` optional) | Records the owner's decision. There are no roles (product decision, 15 Dec 2026): a case is visible to its owner only, so any suggestion in it is theirs to decide. `involves_filing_or_deadline` stays on each suggestion so the screen can ask for a second confirmation. `decided_role` stays in the answer and is always null. | 404 when the case or suggestion is not the caller's. |
| `POST /suggestions/{id}/approve` on a `conflict` (body `{"choice": "a" \| "b" \| "both", "note"?}`) | The side the advocate relies on. The latest brief's deadlines are counted again from that side, by code and in the same transaction; the flag still names the other date. `both` leaves the deadline uncertain and the conflict decided. The choice holds in later briefs as long as the same documents give the same dates. | 422 `choice_required`; 422 `choice_not_allowed` on any other kind. |
| `POST /suggestions/{id}/reopen` | Undo: pending again, and a choice on a conflict is taken out of the deadlines. | 404. |

**Settings.** `CASE_BRIEF_MODEL` (default the project's flash model), `CASE_BRIEF_THINKING_LEVEL` (`medium`), `CASE_BRIEF_TIMEOUT_SEC` (900), `CASE_BRIEF_MAX_INPUT_CHARS` (600,000), `CASE_BRIEF_MAX_OUTPUT_TOKENS` (65,535), `CASE_BRIEF_MAX_ATTEMPTS` (3).

**Not in this slice.** Statute text retrieval for Applicable law (hook only); the F1 OCR samples; the document-inventory placement confirmation; the evaluation run against the ten test cases.

**Reading the rules in code.** `mode` on a D1 row is `state`, `flag` or `never`; `requires` names the rendering conditions the filter must see before a state or flag passes (`counted_from_date_shown`, `phrase:absent_document`, `retrieved_text_shown`, `both_sources_shown`, `approval_status:pending`, `evidence_only_no_conclusion`). Computed deadlines are flag-only (row 1) and always show the date counted from and the computed date (B3). When the papers show two dates for the start (two dated anchors of one kind, or a contradiction in the brief where both sides speak about that event), the row is `computed_uncertain` and its flag gives the other date, its page and the last date it leads to; the code does not choose (row 8). A deadline marked `court_filing` in the playbook also flags a last day that falls on a Sunday; court holidays are not checked. **Case types with no playbook** (every type except cheque dishonour today): the advocate's answer A2 is "Show the brief without the missing-documents section and say clearly that no checklist exists for this case type. Never invent a checklist." `missing_documents`, `evidence_table` and `deadlines` then come back empty with `available: false` and a `note` to show in their place; the deadlines note tells the advocate to check limitation themselves, because an empty list must not read as "no deadline". Rule codes (`D1 row 7`, `E3`, `B1a`) stay in code and `checks`: they never appear in a brief, where `D1` means the first document. An absent document is always the D3 phrase; `NEVER_SAY_ABSENT_AS` is the floor of the filter's banned wordings.

## Recordings (audio and video)

Off by default (`CASE_RECORDINGS_ENABLED`). It also stays off if `h3_recordings_india_only` in `config/case_rules.py` is set back to `True`. Switch it on with test recordings only until the Terms of Service section about outside AI services is live.

**How a recording is read** (`core/case_transcribe.py`, in the same child process as every other file). The sound track is decoded to 16 kHz mono with PyAV (no ffmpeg program on the server; nothing is kept from the picture). It is cut into parts of 14 minutes with 2 minutes of overlap, because the speech model separates voices only up to 15 minutes. Each part is sent inline with `store: false` and comes back as words with times and voice labels. Voice labels are matched across parts by who speaks at the same moment in the overlap; that is code, not a model. The words become lines of about 20 seconds, one voice per line. Sound that is loud enough to be speech but has no words gets its own line, "[Sound here, but no words were written down]", so a gap is visible.

**Amounts heard again** (`core/case_amounts.py`, 17 Dec 2026). Every line that names an amount of money is heard a second time, from its own seconds of sound (one second either side), by another model (`CASE_AMOUNT_CHECK_MODEL`) that is **not shown the transcript**, so it cannot simply agree. The line's own amounts come from its text: digits by code (a number counts only next to ₹ / Rs / rupees / `/-`, thousand / lakh / crore in Hindi, Marathi, Gujarati or English, or grouping commas, so dates, times, cheque, UTR and phone numbers are left out); amounts written in words ("तीस हजार", "एक लाख रुपये") by one text-only call that never hears the sound ("तीस हजारी कोर्ट" is a court). Every amount of the line must be among those heard again: `same`, `differs`, or `not_checked` when the second listening failed. `differs` and `not_checked` are marked "Check this amount". **The words are never changed**: which reading is right is for the advocate, who can listen. Amounts heard only in the extra seconds around the line are ignored.

**Sidecar lines**: `{"unit":"segment","page":7,"start":750.9,"end":768.2,"speaker":"S1","source":"asr","text":"…"}`, plus `"amount_check": {"status": "differs", "first": [45000.0], "second": [4500.0]}` on a line that names an amount. `page` is the line number, so cites, quote checks and search work as for paper. Paper lines are unchanged.

**`recording`** on a document row: `duration_s`, `speakers` (`id`, `label`, `name`, `first_at`, `seconds`), `languages`, `labels_may_repeat` (a voice in a later part could not be matched, so one person may appear under two numbers), `unheard_s`, `amounts_to_check` (lines marked "Check this amount"), `parts`. The models, usage and cost (`model`, `usage`, `usd`, `second_listening`) are stored but never returned.

| Method and path | Does | Errors |
|---|---|---|
| `GET /documents/{doc_id}/transcript` | The lines with times and voices, names filled in. A line naming an amount has `amount_check`: `{status, note, second_listening}`, for example `{"status": "differs", "note": "Check this amount", "second_listening": ["₹4,500"]}`; `note` is empty when the amounts agree; `null` on lines with no amount. `notes` then says how many lines are marked. Audit `doc_transcript`. | 409 `no_transcript`; 503 `storage_error` |
| `PUT /documents/{doc_id}/speakers` (body `{"names": {"S1": "…", "S2": ""}}`) | The advocate names the voices; an empty name takes it away. Audit `doc_speakers` (no names in it). The next brief uses them. | 409 `no_transcript`; 422 `unknown_speaker` |
| `POST /documents/{doc_id}/read` | Queues a recording that was stored while the switch was off, or that failed. Asking twice queues once. Audit `doc_read`. | 409 `not_a_recording`, `recordings_off`, `not_stored` |

**In the brief.** A cite to a recording has `page: null`, `recording: true`, `at` ("12:30"), `at_seconds` and `speaker`. Nobody is named or given a role unless the advocate named the voice; the check `c3_speaker` lists the recordings with unnamed voices. Every item that rests on a recording carries "From a recording: check the words, the amounts and who is speaking."; one that rests on recordings alone under `proved_by_documents` also carries "Heard in a recording: this shows it was said, not that it is true." A date heard only in a recording makes the deadline `uncertain`. A cite to a line marked "Check this amount" carries the same `amount_check` (`status`, `note`, `second_listening`) wherever it appears (chronology, facts, parties, contradictions, issues, evidence table, risks, client questions); the items with `flags` (chronology, facts, evidence table, strengths and risks) also get "Check this amount: a second listening of D4 at 31:04 heard ₹4,500." (or "… could not be listened to a second time."), whatever the C3 switch says, and `checks` gets `amount_differs` / `amount_not_checked`. The model writing the brief is never told what was heard again.

**Measured on 16 Dec 2026** (recordings made for the test, no client data): a 48-minute meeting took 25 to 85 seconds and about 0.20 USD; the right voice for 99.7% of the talking time; line starts within 0.2 s for 95% of lines. Of its 528 numbers, one amount was misheard in two of five readings (4,500 written as 45,000); the rest were right every time. The error is random, so reading the same file again can give a different amount. On public sets of 20 speakers per language, wrong words were 5.5% in clean Hindi, 14.6% Marathi and 13.3% Gujarati, and 18 to 25% at telephone quality. So a transcript is a working aid: amounts, dates and names must be checked by ear, and the line's time is there for that. Not tested: a real AMR call recording, three or more people talking over each other.

**Second listening, measured on 17 Dec 2026** on the same 48-minute recording, three runs over two readings: 91 lines with amounts heard again each time, in 100 to 160 seconds, for about 0.06 USD. In the reading that wrote "₹45 हज़ार", that line was marked both times, heard again as ₹4,500, which is what was said; in the reading that wrote ₹4,500, nothing was marked. No line whose amount was right was ever marked `differs`. In the first run two lines came back malformed once and were `not_checked`; a malformed answer is now asked for again, and the later runs had none. Where the test voice itself said a wrong number, both readings agree with what was said: the check catches mishearing, not a wrong word spoken.

Tests: `tests/test_case_recordings.py`.

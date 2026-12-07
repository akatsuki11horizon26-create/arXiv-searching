# arXiv Physics Daily Review

A GitHub Actions pipeline that collects new papers from eight arXiv categories, screens them with Gemini, records every screened paper in Google Sheets, and writes a Japanese detailed review to Google Drive.

## Schedule

- Daily at 02:30 UTC / 11:30 JST
- Manual execution: GitHub Actions → **Daily arXiv Physics Review to Drive** → **Run workflow**

## Repository secrets

Add these four values under **Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Value |
|---|---|
| `GOOGLE_OAUTH_TOKEN` | Entire contents of the locally generated OAuth `token.json` file (must include a refresh token) |
| `GEMINI_API_KEY` | API key from Google AI Studio |
| `DRIVE_FOLDER_ID` | ID of the destination Google Drive folder |
| `SPREADSHEET_ID` | ID of the Google spreadsheet used as the master index |

Enable the Google Drive API and Google Sheets API in the Google Cloud project. Configure the OAuth consent screen and authorize the Google account that owns the destination Drive folder and spreadsheet. Generate the OAuth token with the Drive and Sheets scopes used by `main.py`.

## Behavior

- Categories: `physics.soc-ph`, `cond-mat.soft`, `physics.bio-ph`, `cond-mat.stat-mech`, `nlin.AO`, `physics.flu-dyn`, `cs.RO`, and `cs.MA`.
- Duplicate detection uses the version-independent arXiv ID.
- Gemini (`gemini-3.5-flash-lite`, free tier) scores all new papers (1–5) and produces an index summary.
- Gemini then reviews papers scoring 4 or 5, plus **all** papers tagged `physics.soc-ph` or `cond-mat.soft` regardless of score.
- An incomplete or invalid Stage 1 response fails the run rather than silently assigning a low score.

## Request pacing

- Gemini batches (Stage 1) and review chunks (Stage 2) run concurrently, up to `GEMINI_MAX_CONCURRENCY` at a time (default `3`).
- Every Gemini request, retries included, first takes a slot from one shared limiter, so request starts are at least `GEMINI_MIN_INTERVAL_SECONDS` apart (default `5`, i.e. at most 12 requests per minute). The total number of requests per run is unchanged, so daily quota use is the same. Both values can be overridden as environment variables if your Gemini tier allows a different rate.
- The order of reviews in the Doc does not depend on which request finishes first.
- arXiv is never called concurrently: the RSS feed is a single request, and the API fallback pages through results one request at a time, at least 3 seconds apart, as arXiv's API terms require.

## Saving to Drive and Sheets (`storage.py`)

- Every Google API attempt uses a freshly built client and HTTP connection (120 s socket timeout), so a connection opened before the long Gemini stages is never reused.
- Transient failures (`BrokenPipeError`, connection resets, timeouts, HTTP 429/500/502/503/504, Drive rate-limit 403) are retried up to 5 times with exponential backoff. Other errors fail immediately.
- The Google Doc is saved **before** the Sheets ledger. A paper is marked as processed only after its review is in Drive.
- Re-running is safe:
  - Sheets: existing arXiv IDs are re-read before every append and only missing IDs are written; the result is verified afterwards.
  - Drive: each digest stores a key derived from the set of arXiv IDs it covers (`properties.arxivDigestKey`). If a run saved the Doc but failed before Sheets, the next run finds that Doc, skips Stage 2 (saving Gemini quota) and only writes the ledger. A same-named file without this key is never overwritten; the new Doc gets a ` (2)` suffix.
- The log ends with a `=== Save summary ===` block showing the Drive URL and the number of rows written.

## Tests

```
pip install -r requirements-dev.txt
python -m pytest -q
```

## First run

After configuring all four secrets and sharing the Google resources, run the workflow manually and inspect the Actions log, the `Master_Index` tab, and the generated Google Doc before relying on the daily schedule.

The workflow has not been validated against live Google/Gemini credentials as part of repository setup. The first manual run must be checked before relying on the daily schedule.

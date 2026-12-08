# arXiv Physics Daily Review

A GitHub Actions pipeline that collects new papers from eight arXiv categories, screens them with Gemini, records every screened paper in Google Sheets, and writes a Japanese detailed review to Google Drive.

## Schedule

- Scheduled for 02:30 UTC / 11:30 JST. GitHub starts scheduled workflows late under load; between 2026-12-05 and 12-07 the actual start was 10:42–11:54 UTC (19:42–20:54 JST). Anything that needs the day's results by a fixed time should trigger the workflow itself (see below) instead of relying on the schedule.
- On-demand execution via the API (used by the daily review task when today's rows are missing): `POST /repos/{owner}/{repo}/actions/workflows/arxiv_daily.yml/dispatches` with `ref=main`. Runs are serialized by the workflow's `concurrency` group, and a run that finds no new IDs exits in under a minute.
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

## `Master_Index` columns

`arxiv_id, title, primary_cat, all_cats, submit_date, relevance_score, stage1_summary, abs_url, processed_date, authors, abstract`

- `relevance_score` and `stage1_summary` are Gemini output. Everything else comes from arXiv (RSS, or the API fallback) verbatim, so reviewers can check the Gemini drafts against the source abstract without fetching arxiv.org.
- `authors` and `abstract` were added on 2026-12-08. When an older sheet is opened, only the missing header cells (`J1:K1`) are written; rows added before that date keep those columns empty. A header that disagrees with this layout is never overwritten; the run fails instead.
- Cells are capped at 45,000 characters (Sheets rejects >50,000); only very long author lists are affected.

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

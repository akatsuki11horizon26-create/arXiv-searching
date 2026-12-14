# arXiv Physics Daily Review

A GitHub Actions pipeline that collects new papers from eight arXiv categories, screens them with Gemini, records every screened paper in Google Sheets, and writes a Japanese detailed review to Google Drive.

## Schedule

- arXiv's RSS feed refreshes once a day around midnight US Eastern time (14:00 JST in winter, 13:00 JST in summer). Before that, it still lists the previous announcement: on 2026-12-09 a run at 13:08 JST found 0 new papers and one at 15:37 JST found 275.
- The workflow therefore polls hourly from 14:17 to 23:17 JST on JST weekdays (`17 5-14 * * 1-5`, UTC). The first run after the feed refreshes does the review; later runs find nothing new, run only the backfill below, and exit in about a minute. Runs are serialized by the workflow's `concurrency` group.
- GitHub starts scheduled runs late under load (8–11 hours observed in early December 2026) and can skip them. Polling makes it likely that at least one slot runs, not that it runs on time. Anything that needs the day's results by a fixed time should trigger the workflow itself:
  - API: `POST /repos/{owner}/{repo}/actions/workflows/arxiv_daily.yml/dispatches` with `ref=main` (used by the daily review task when today's rows are missing). Optional input `backfill_days` (default 7).
  - Manual: GitHub Actions → **Daily arXiv Physics Review to Drive** → **Run workflow**.
- GitHub disables scheduled workflows in a public repository after 60 days without repository activity; re-enable it from the Actions tab if that happens.

## Repository secrets

Add these four values under **Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Value |
|---|---|
| `GOOGLE_OAUTH_TOKEN` | Entire contents of the locally generated OAuth `token.json` file (must include a refresh token) |
| `GEMINI_API_KEY` | API key from Google AI Studio |
| `DRIVE_FOLDER_ID` | ID of the destination Google Drive folder |
| `SPREADSHEET_ID` | ID of the Google spreadsheet used as the master index |

Enable the Google Drive API and Google Sheets API in the Google Cloud project. Configure the OAuth consent screen and authorize the Google account that owns the destination Drive folder and spreadsheet. Generate the OAuth token with the Drive and Sheets scopes used by `main.py`.

## Renewing the Google OAuth token

If a run fails with `invalid_grant: Token has been expired or revoked`, Google no longer accepts the refresh token in `GOOGLE_OAUTH_TOKEN`. A new browser consent is required; no CI job can do that for you. On your own computer, in this repository:

```
pip install google-auth-oauthlib
python scripts/refresh_google_token.py --upload --run
```

This opens Google's consent page (sign in with the account that owns the Drive folder and spreadsheet), writes a new `token.json`, updates the secret with `gh secret set`, and starts the workflow. The OAuth client is read from `credentials.json` (or `--client-secrets PATH`); without one, the client ID/secret inside your old `token.json` is reused.

**Why it expires:** while the OAuth consent screen is in **Testing** status, Google expires refresh tokens after 7 days. (The switch to user OAuth was committed on 2026-12-04 07:14 UTC; the last successful run was 2026-12-11 06:37 UTC and the first `invalid_grant` failure 2026-12-11 22:02 UTC, which fits this limit, though Google's error does not say which cause applies.) To stop the weekly expiry, set Google Cloud Console → APIs & Services → OAuth consent screen → Publishing status to **In production**. Unverified apps with the `drive` scope then show a warning screen at consent, but you can still proceed for your own account.

## Behavior

- Categories: `physics.soc-ph`, `cond-mat.soft`, `physics.bio-ph`, `cond-mat.stat-mech`, `nlin.AO`, `physics.flu-dyn`, `cs.RO`, and `cs.MA`.
- Duplicate detection uses the version-independent arXiv ID.
- Gemini (`gemini-3.5-flash-lite`, free tier) scores all new papers (1–5) and produces an index summary.
- Gemini then reviews papers scoring 4 or 5, plus **all** papers tagged `physics.soc-ph` or `cond-mat.soft` regardless of score.
- An incomplete or invalid Stage 1 response fails the run rather than silently assigning a low score.

## `Master_Index` columns

`arxiv_id, title, primary_cat, all_cats, submit_date, relevance_score, stage1_summary, abs_url, processed_date, authors, abstract`

- `relevance_score` and `stage1_summary` are Gemini output. Everything else comes from arXiv (RSS, or the API fallback) verbatim, so reviewers can check the Gemini drafts against the source abstract without fetching arxiv.org.
- `authors` and `abstract` were added on 2026-12-08. When an older sheet is opened, only the missing header cells (`J1:K1`) are written. A header that disagrees with this layout is never overwritten; the run fails instead.
- **Backfill.** Every run, after the review is saved (or when nothing new was found), rows processed within the last `BACKFILL_DAYS` days (default 7; `0` disables) whose `abstract` is empty get `authors`/`abstract` filled in:
  1. from the feed the run just read (no extra request), then
  2. from the arXiv API `id_list` query, newest rows first, at most `BACKFILL_MAX_API_LOOKUPS` papers (default 600) per run, 100 IDs per request, 3.2 s apart.
  Only columns J and K of those rows are written, and only after re-reading column A confirms the row still holds the same arXiv ID. A backfill error is logged (`[Backfill] ...`) and never fails the run. For older rows, run the workflow manually with a larger `backfill_days`.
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

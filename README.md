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
- Gemini 2.5 Flash scores all new papers (1–5) and produces an index summary.
- Gemini 2.5 Pro reviews papers scoring 4 or 5, plus **all** papers tagged `physics.soc-ph` or `cond-mat.soft` regardless of score.
- An incomplete or invalid Stage 1 response fails the run rather than silently assigning a low score.

## First run

After configuring all four secrets and sharing the Google resources, run the workflow manually and inspect the Actions log, the `Master_Index` tab, and the generated Google Doc before relying on the daily schedule.

The workflow has not been validated against live Google/Gemini credentials as part of repository setup. The first manual run must be checked before relying on the daily schedule.

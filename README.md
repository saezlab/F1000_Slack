# Saezlab Zotero-to-Slack & Email Bot (`F the Bot`)

Automated daily bot that monitors configured subcollections in the Saezlab Zotero group library for newly added or newly annotated papers and posts formatted summaries to **Slack** and **HTML/plain-text email** (including Readwise/RSS-style email feeds).

---

## Architecture Overview

1. **Active Workflow:** [`.github/workflows/bot_daily_posting_pyzotero_last_modified.yml`](.github/workflows/bot_daily_posting_pyzotero_last_modified.yml) (`Daily Last-Modified Zotero Bot`)
2. **Main Bot Script:** [`post_to_slack_last_modified.py`](post_to_slack_last_modified.py)
3. **Google Drive Helpers:** [`download_google_file.py`](download_google_file.py) and [`upload_google_file.py`](upload_google_file.py)
4. **State File (`state_pybot_updated.csv`):** Stored on the lab's Google Shared Drive under [`shared_drive_docs/F1000_bot`](https://drive.google.com/drive/folders/<YOUR_DRIVE_FOLDER_ID>). Each row maps one Zotero subcollection to one Slack channel and a semicolon-separated list of recipient emails:

   ```csv
   channel,subcollectionID,lastDate,receiverMails
   papers_channel,COLL_KEY_1,2026-12-17T08:00:00Z,member1@ebi.ac.uk;inbox@feed.readwise.io
   topic_channel,COLL_KEY_2,2026-11-26T10:12:30Z,member1@ebi.ac.uk
   ```

### How Detection & Filtering Work

On each run, for every row in `state_pybot_updated.csv`, [`post_to_slack_last_modified.py`](post_to_slack_last_modified.py):
- Queries Zotero for top-level items in `subcollectionID` with `dateModified > lastDate`, and child `note` items whose parent belongs to `subcollectionID` with `dateModified > lastDate`.
- **Ignores Zoplicate duplicate-merge timestamp bumps:** Pre-existing papers (`dateAdded <= lastDate`) carrying a `dc:replaces` merge relation — along with pre-existing child notes (`note.dateAdded <= lastDate`) reparented in the same merge transaction (`|parent.dateModified - note.dateModified| <= 10s`) — are automatically skipped so bulk deduplication does not re-post old papers. Brand-new notes (`note.dateAdded > lastDate`) and genuine edits to existing notes on old papers are still posted.
- **Stays quiet when there are 0 updates:** If `new_count == 0` for a subcollection, no Slack message or email is sent and Google Drive upload is skipped if no `lastDate` changed.
- **Formats Slack cards & emails:**
  - Replaces `@Name` mentions in Zotero notes with Slack `<@USER_ID>` tags using a Google Sheet mapping (`SLACK_IDS_URL`), matching exact full names, first/given names (including short names like `@Ali` and hyphenated names like `@MarcAntoine`), surnames, and typo-tolerant fuzzy matches while ignoring email addresses (`user@domain`) and tokens like `Graphs@EBI`.
  - Truncates author lists longer than 8 to `first 4, ..., last 4`.
  - Separates each paper in Slack with a native Block Kit horizontal divider (`{"type": "divider"}`) and disables automatic link unfurl previews.
- **Failure safety:**
  - `lastDate` for a subcollection is only advanced if Slack posting had `0` failures for that channel.
  - Emails are sent over a single reused Gmail SMTP connection with retries; if Slack succeeded and an email failed, `lastDate` still advances (preventing duplicate Slack posts the next day) while the script exits `1` so GitHub Actions flags the failure.
  - `bot.log` is **always** uploaded as the `bot-log-last-modified` workflow artifact (even when a run fails).

---

## Configuration & Secrets Reference

All runtime credentials live in **GitHub Settings → Secrets and variables → Actions** on `saezlab/F1000_Slack`:

| Secret Name | Purpose | Where It Comes From / How to Rotate |
| :--- | :--- | :--- |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Base64-encoded JSON key for Google Drive access | GCP project **`<YOUR_GCP_PROJECT>`**, service account `<service-account>@<gcp-project>.iam.gserviceaccount.com`. Encode with `base64 < key.json \| tr -d '\n'`. Ensure [`shared_drive_docs/F1000_bot`](https://drive.google.com/drive/folders/<YOUR_DRIVE_FOLDER_ID>) is shared with this email as Editor / Contributor. |
| `STATEFILE_LASTMODIFIED_FILE_ID` | Google Drive file ID of `state_pybot_updated.csv` | Extracted from the Drive file URL (`https://drive.google.com/file/d/<FILE_ID>/view`) inside `shared_drive_docs/F1000_bot`. |
| `ZOTERO_API_KEY` | Read-only Zotero API key for the group library | Generated under Zotero Settings → Feeds/API with read access to the Saezlab group library. |
| `ZOTERO_LIBRARY_ID` | Numeric Zotero group library ID | Saezlab group library ID (visible in Zotero group URLs: `zotero.org/groups/<ID>/...`). |
| `SLACK_API_KEY` | Slack Bot User OAuth Token (`xoxb-...`) | Slack App settings (`F the Bot`) → OAuth & Permissions (scopes: `chat:write`, `channels:join`). |
| `GMAIL_PASSWORD` | Gmail App Password for `zotero-bot@example.com` | Google Account `zotero-bot@example.com` → Security → 2-Step Verification → App passwords. |
| `SLACK_IDS_URL` | CSV export URL of the name → Slack ID sheet | Google Sheet with columns `Names` and `ID` (Slack member ID `U...`), formatted as a direct CSV export link (`/export?format=csv`). |

*(Legacy/optional secrets still present in the repo: `STATEFILE_FILE_ID` for the disabled [`bot_daily_posting_pyzotero.yml`](.github/workflows/bot_daily_posting_pyzotero.yml) workflow, and `ZOTERO_WRITE_API_KEY` for [`monthly_zotero_pdf_cleanup.yml`](.github/workflows/monthly_zotero_pdf_cleanup.yml).)*

---

## Scheduling (13:00 Europe/Berlin Weekdays)

GitHub Actions' built-in `schedule:` trigger on public repositories often suffers from multi-hour runner queue delays. We therefore use a two-layer setup:

1. **Primary on-time trigger (Google Apps Script → `workflow_dispatch` at ~12:58 Europe/Berlin):** Starts the workflow in ~3 seconds so updates post right around **13:00 CET/CEST** Mon–Fri.
2. **Automatic fallback (native GitHub `schedule:` in [`bot_daily_posting_pyzotero_last_modified.yml`](.github/workflows/bot_daily_posting_pyzotero_last_modified.yml)):** Has DST-aware `57 10 * * 1-5` (CEST) and `57 11 * * 1-5` (CET) crons. Whenever a `workflow_dispatch` run has already succeeded within the last `22.5` hours, the delayed native `schedule:` run skips itself in `<1s`. If the Apps Script token ever expires, the native `schedule:` fallback takes over automatically so no updates are missed.

### Setting Up or Transferring the Google Apps Script Trigger

If a new maintainer takes over (or when rotating the GitHub token before it expires):

1. **Create a Fine-grained GitHub PAT** at [github.com/settings/personal-access-tokens/new](https://github.com/settings/personal-access-tokens/new):
   - **Resource owner:** `saezlab`
   - **Repository access:** Only select repositories → `saezlab/F1000_Slack`
   - **Repository permissions:** `Actions: Read and write` (`Metadata: Read-only` is added automatically)
   - Click **Generate token and request access** and ask a `saezlab` organization owner to approve it at `https://github.com/organizations/saezlab/settings/personal-access-tokens-requests`.
2. **Create/update the Google Apps Script** at [script.google.com](https://script.google.com):
   - Open **⚙️ Project Settings** → **Script Properties** → set `GITHUB_TOKEN` = `<your fine-grained PAT>`.
   - In **`< >` Editor** (`Code.gs`), paste:

     ```javascript
     function triggerZoteroSlackBot() {
       // "u" = ISO day of week in Europe/Berlin (1 = Mon ... 5 = Fri, 6 = Sat, 7 = Sun)
       const isoDay = Number(Utilities.formatDate(new Date(), "Europe/Berlin", "u"));
       if (isoDay >= 6) return;

       const token = PropertiesService.getScriptProperties().getProperty("GITHUB_TOKEN");
       const url = "https://api.github.com/repos/saezlab/F1000_Slack/actions/workflows/bot_daily_posting_pyzotero_last_modified.yml/dispatches";
       const resp = UrlFetchApp.fetch(url, {
         method: "post",
         contentType: "application/json",
         headers: {
           Authorization: "Bearer " + token,
           Accept: "application/vnd.github+json",
           "X-GitHub-Api-Version": "2022-11-28",
         },
         payload: JSON.stringify({ ref: "master" }),
         muteHttpExceptions: true,
       });
       if (resp.getResponseCode() !== 204) {
         throw new Error("GitHub dispatch failed (" + resp.getResponseCode() + "): " + resp.getContentText());
       }
     }

     function installWeekdayTrigger() {
       ScriptApp.getProjectTriggers().forEach(t => ScriptApp.deleteTrigger(t));
       ScriptApp.newTrigger("triggerZoteroSlackBot")
         .timeBased()
         .atHour(12)
         .nearMinute(58)
         .everyDays(1)
         .inTimezone("Europe/Berlin")
         .create();
     }
     ```

   - Select `installWeekdayTrigger` in the top toolbar dropdown and click **Run** once.
   - *(Tip: Do **not** open the trigger under `⏰ Triggers` and click **Save** in the web dialog — the web dropdown only supports 1-hour windows and would overwrite `.nearMinute(58)` with a random minute between 12pm and 1pm.)*

---

## Maintainer Runbook (Common Tasks)

### 1. Add/remove an email subscriber or add a new Zotero subcollection
1. Open `state_pybot_updated.csv` inside [`shared_drive_docs/F1000_bot`](https://drive.google.com/drive/folders/<YOUR_DRIVE_FOLDER_ID>).
2. Edit `receiverMails` (semicolon-separated, e.g. `alice@ebi.ac.uk;bob@ebi.ac.uk`) or add a new row:
   - `channel`: Slack channel name (without `#`) or channel ID (`C...`). **Make sure `@F the Bot` is invited to that Slack channel (`/invite @F the Bot`)!**
   - `subcollectionID`: 8-character Zotero collection key (from the Zotero web URL: `.../collections/<KEY>`).
   - `lastDate`: Current UTC timestamp in ISO format (e.g. `2026-12-17T12:00:00Z`) so only items modified after now are posted.
   - `receiverMails`: Semicolon-separated list of at least one recipient email.

### 2. Add a new lab member for `@Name` tagging in Slack
1. Open the Google Sheet pointed to by `SLACK_IDS_URL`.
2. Add a row with `Names` (their full name or display name, e.g. `Jane Doe`) and `ID` (their Slack Member ID starting with `U...`, found in Slack under **View profile → `⋮` → Copy member ID**).
3. If an `@mention` in a Zotero note did not tag someone, download the `bot-log-last-modified` artifact from the GitHub Actions run and check `bot.log` for `Unmatched @mention`, `Ambiguous @mention`, or `Low-confidence @mention` warnings.

### 3. Removing duplicates in Zotero (Zoplicate)
- You can safely run Zoplicate duplicate merges — the bot ignores pre-existing merged items (`dc:replaces` with `dateAdded <= lastDate`) and reparented old notes.
- **Best practice:** Run bulk Zoplicate merges *after* the daily 13:00 run if someone just imported a brand-new duplicate of a months-old unposted paper from another collection that same morning (otherwise Zotero resets `dateAdded` on the merged record to the older item's date before 13:00).

### 4. Dry-run testing & unit tests
- **On GitHub Actions (safe dry-run):** Go to **Actions → Daily Last-Modified Zotero Bot → Run workflow**, check **`test_mode` (`true`)**, and run it (or via CLI: `gh workflow run bot_daily_posting_pyzotero_last_modified.yml -f test_mode=true`). This runs against live Zotero & Drive without posting to Slack/email or overwriting `state_pybot_updated.csv`, and uploads `bot.log` as an artifact so you can inspect the formatted output.
- **Locally:**
  ```bash
  pip install -r requirements.txt

  # Run unit tests (26 tests covering Drive sync, merge filtering, Slack formatting, @mentions, and failure handling)
  python -m unittest discover -s tests -v

  # Download state file locally (service_account.json & state_last_modified.csv are git-ignored)
  python download_google_file.py \
    --file_id YOUR_STATEFILE_LASTMODIFIED_FILE_ID \
    --output_path state_last_modified.csv \
    --service_account_file service_account.json

  # Run bot in --test mode (no Slack/email sent, local CSV untouched)
  python post_to_slack_last_modified.py \
    --file_path state_last_modified.csv \
    --zotero_api_key YOUR_ZOTERO_API_KEY \
    --zotero_library_id YOUR_ZOTERO_LIBRARY_ID \
    --slack_token YOUR_SLACK_API_KEY \
    --gmail_password YOUR_GMAIL_APP_PASSWORD \
    --slack_ids_url YOUR_SLACK_IDS_CSV_URL \
    --test
  ```

---

## Other Tools & Legacy Scripts in This Repository

### Monthly Zotero PDF Cleanup
- Script: [`clean_zotero_pdfs.py`](clean_zotero_pdfs.py) · Workflow: [`.github/workflows/monthly_zotero_pdf_cleanup.yml`](.github/workflows/monthly_zotero_pdf_cleanup.yml) (currently disabled; requires `ZOTERO_WRITE_API_KEY`). Cleans up old PDF attachments in Zotero to stay within group storage quota.

### Sciwheel-to-Zotero Migration Tool (2025)
- Script: [`move_notes_sciwheel_zotero.py`](move_notes_sciwheel_zotero.py). Exports publications and notes/highlights from Sciwheel to RIS (and optional raw JSON) for import into Zotero:
  ```bash
  export SCIWHEEL_API_KEY="your-api-key"
  python move_notes_sciwheel_zotero.py --project-id 419191 --output-dir ./exports
  ```

### Legacy F1000 / Sciwheel R Bot (Retired)
- Scripts: [`bot.R`](bot.R), [`data_dump.R`](data_dump.R), [`sciwheel_stats_process.R`](sciwheel_stats_process.R) · Workflows: `bot_daily_posting.yml`, `bot_monthly_dump.yml` (disabled). Connected the lab's previous F1000/Sciwheel library to Slack prior to the 2025 Zotero migration. Historical R data dumps were copied to [`shared_drive_docs/F1000_bot`](https://drive.google.com/drive/folders/<YOUR_DRIVE_FOLDER_ID>).

---

## License
This project is licensed under the MIT License.

# Setting up the connections

Everything is set in the app's Settings page, nothing is hard-coded.

1. **intervals.icu** (free): create an account → Settings → connect Garmin → turn on uploading planned workouts to Garmin.
   Settings → Developer → API key. Set your heart-rate zones there to your lab values.
2. **Google Calendar** (optional; a service account, no expiring login). The coach plans around your appointments and puts the
   workouts in with their start time.
   - *Only want to see the workouts in Google?* Then you don't need any of this: intervals.icu can
     [export its calendar as a link](https://forum.intervals.icu/t/576), which Google Calendar takes under *Other calendars → From URL*.
     The workouts then have no start time (they should show as all-day entries), Google reads such a link again only after hours,
     and the coach sees no appointments.
   - Choose the calendar: the app reads and writes this one only. To let the coach plan around your appointments, take the calendar
     that holds them; the workouts then go into it too. A new, empty calendar only receives workouts.
   - [Make a project](https://console.cloud.google.com/projectcreate) and enable the
     [Google Calendar API](https://console.cloud.google.com/apis/library/calendar-json.googleapis.com). If Google asks which data you
     will use, it is *Application data*. You need no API key.
   - Open [Service accounts](https://console.cloud.google.com/iam-admin/serviceaccounts), create one with just a name, open it, and
     take *Keys → Add key → Create new key → JSON*. A file is downloaded.
   - In Google Calendar, open the calendar's *Settings and sharing* → *Share with specific people* and add the service account's
     e-mail with the right to make changes and see all event details. Further down is the *Calendar ID*.
   - Put the *Calendar ID* and the whole text of the file into the app's Settings, save, and press *Fetch latest runs* on Today.
     The times of your appointments then show there, as "busy" unless you share the titles. Delete the downloaded file: it is a key.
   - Event titles are hidden from the AI by default (it only sees "busy"). Switch in Settings if you want it to see titles.
3. **Claude**, first match wins:
   1. an Anthropic API key saved in Settings (create one in the Claude Console: https://platform.claude.com/keys/api-keys);
   2. `CLAUDE_CODE_OAUTH_TOKEN` in the server environment (`.env`): the coach runs on your Claude subscription through
      the Claude Code CLI (`claude -p`, no tools, no session kept). Create the token with `claude setup-token`. The
      Docker image ships the CLI; with `run.sh`, install Claude Code on the machine first;
   3. `ANTHROPIC_API_KEY` (or `ANTHROPIC_AUTH_TOKEN`) in the server environment.

   The model is set in Settings (default `claude-opus-5-5`), with high effort on every path.

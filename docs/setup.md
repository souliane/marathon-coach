# Setting up the connections

Everything is set in the app's Settings page, nothing is hard-coded.

1. **intervals.icu** (free): create an account → Settings → connect Garmin → turn on uploading planned workouts to Garmin.
   Settings → Developer → API key. Set your heart-rate zones there to your lab values.
2. **Google Calendar** (service account, no expiring login):
   - console.cloud.google.com → new project → enable *Google Calendar API*.
   - IAM → Service accounts → create → Keys → add JSON key. Paste the JSON into Settings.
   - In Google Calendar create a calendar (e.g. "Training") → Settings and sharing → *Share with specific people*:
     add the service account's e-mail with *Make changes to events*. Copy the *Calendar ID* into Settings.
   - The app reads and writes this one calendar only. To let the coach plan around your meetings, use the ID of the
     calendar that holds them, shared with *Make changes to events*; the workouts then go into it too.
   - Event titles are hidden from the AI by default (it only sees "busy"). Switch in Settings if you want it to see titles.
3. **Claude**, first match wins:
   1. an Anthropic API key saved in Settings (create one in the Claude Console: https://platform.claude.com/keys/api-keys);
   2. `CLAUDE_CODE_OAUTH_TOKEN` in the server environment (`.env`): the coach runs on your Claude subscription through
      the Claude Code CLI (`claude -p`, no tools, no session kept). Create the token with `claude setup-token`. The
      Docker image ships the CLI; with `run.sh`, install Claude Code on the machine first;
   3. `ANTHROPIC_API_KEY` (or `ANTHROPIC_AUTH_TOKEN`) in the server environment.

   The model is set in Settings (default `claude-opus-5-5`), with high effort on every path.

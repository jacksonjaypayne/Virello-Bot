# Running Virello

Use Python 3.13 and install requirements.txt in a virtual environment. Run
`python main.py` to build the command tree offline, then `python -m unittest discover -v`.
Local development defaults to an in-memory database and skips Discord login.
Tests use temporary storage. Keep production credentials in Railway only.

## Releases

Push work to `development`. After checks pass, merge into `test`. GitHub checks
dependencies, compilation, startup and tests again. Only a passing tip of
`test` is fast-forwarded to `production` by the promotion job. Never push
directly to production as that bypasses the workflow. Revert on test for rollback.
Railway follows production with RAILWAY_ENVIRONMENT_NAME=production and
RAILWAY_GIT_BRANCH=production. Keep its SQLite volume mounted.

For a named release bump VERSION in releases.py and add a matching section
in CHANGELOG.md. Each deployed commit adds a history entry once. Additional
builds of the same version link to the GitHub comparison.

## Discord

Administrators can inspect /settings or supply an option and a channel or role.
The two boards require an existing message by this bot. Old messages and Discord
permissions are unchanged. Update private channel permissions when changing roles.
Release notices default to the admin guide. Meeting invitations and notes use
separate destinations. Settings changes are audited in SQLite.

Leadership can use /aiusage with an optional YYYY-MM UTC period. AI_MONTHLY_BUDGET_USD
defaults to 5. Developer alerts at 80% and 100% do not stop meetings. Estimated USD
uses [gpt-transcribe](https://developers.openai.com/api/docs/models/gpt-transcribe)
audio duration and [GPT-4.1 mini](https://developers.openai.com/api/docs/models/gpt-4.1-mini)
token counts. Review rates in usage.py when pricing changes. Other models are
counted as unpriced. No historical backfill or account-wide billing access.

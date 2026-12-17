# nsls2api-slack

Create private proposal channels, update topics, and invite missing members
using nsls2api's Slack spec GET and registration PUT. This client is maintained
and tested alongside those endpoints, independently of the API server package.

## Install and run

From the nsls2api repository, using Python 3.12 or newer:

```bash
pip install ./clients/nsls2api-slack
nsls2api-slack --beamline BMM --proposal 314159
```

The command above is a preview. **Only `--apply` permits writes.** Dry runs
read nsls2api but construct no Slack client, make no Slack calls, and make no
registration PUT. There are no config or credential files.

| Option | Purpose |
| --- | --- |
| `--facility` | `nsls2` (default), `lbms`, or `cfn` |
| `--beamline` | Enable a beamline, case-insensitive; repeat for multiple |
| `--proposal` | Select a proposal; repeat for multiple |
| `--apply` | Explicitly allow channel creation, maintenance and registration |

Without `--proposal`, process the current cycle and commissioning proposals,
deduplicating IDs. Without any enabled beamlines, warn and exit 0 without
requests. A selected proposal gets its general channel plus only its enabled
beamline channels. Only enabled beamlines' managers and bots are invited;
proposal e-mails apply to all selected channels.

## Credentials

These variables must already be in the process environment, even for a dry run:

| Environment variable | Value |
| --- | --- |
| `NSLS2API_URL` | `https://api.nsls2.bnl.gov` or `https://api-dev.nsls2.bnl.gov` |
| `NSLS2API_KEY` | Admin API key for that API host |
| `SLACK_BOT_TOKEN` | Bot token with access to the relevant private channels |

The key is sent as the raw `Authorization` header, never in a URL or with a
Bearer prefix. Missing settings fail loudly without printing values. Tokens
must not appear in arguments, logs or committed files. AAP deployment is a
separate step: it will inject these values from an AAP credential for each run,
without storing secrets on oddjob.

Required bot scopes: `groups:write`, `groups:read`, `users:read`, and
`users:read.email`. Reinstall the app after adding scopes. Permissions alone
do not make a different bot a member of existing private channels.

## Slack app

`slack/nsls2-proposal-channels-app.yaml` is a manifest for a Slack app with
just these scopes. It holds only the app's name and scopes, so it is safe to
keep in this public repository. To create the app:

1. Go to <https://api.slack.com/apps>, choose **Create New App**, then
   **From an app manifest**, pick the workspace and paste the manifest.
2. Install the app to the workspace (a workspace admin may have to approve it).
3. Copy the **Bot User OAuth Token** (`xoxb-...`) from **OAuth & Permissions**
   straight into the credential store of the job that runs the client, as
   `SLACK_BOT_TOKEN`. Never put it, or the app's client or signing secret, in
   git, a ticket or a chat message.

The bot can only manage private channels it is a member of. It is a member of
every channel it creates. To have it maintain a channel that someone else
created, invite the bot to that channel first.

## Safety and failure behavior

- Stored IDs are never replaced. Inaccessible, public or archived channels
  fail rather than triggering recreation.
- `name_taken` is resolved by paging through the bot's private channels; no
  visible match is a failure. Member lists are also paginated.
- Missing workspace users are counted without logging e-mails or inviting
  them to the workspace. No members are removed.
- Channel failures do not stop later channels or proposals. Exit 0 means
  success (including preview/no-op); any operational failure produces exit 1.
  Invalid CLI arguments or missing settings exit nonzero.
- Newly acquired IDs are registered even if subsequent topic or membership
  synchronization fails, so the next run reuses them and retries maintenance.
- Network timeouts are explicit. 429/5xx responses get at most three attempts
  and at most 60 seconds of waiting per call. A longer `Retry-After` fails
  rather than retrying too early. This is not an overall run-time limit.

There are no bookmarks, workspace invitations, member removals or Entra
authentication in this first pass. **Do not use the old Slack-creation POST
alongside this client:** it replaces the whole stored channel list.

Dev is a copy of production. An applied dev test invites real proposal members;
pick a proposal without stored or existing `pass-ID` channels. Delete test
channels afterwards; **do not archive them**. A different dev bot cannot access
private channels created by the production bot.

## Tests

Install the client before running nsls2api's root test command:

```bash
pip install ./clients/nsls2api-slack
python -m pytest
```

CI installs this package and runs both suites on Python 3.12 and 3.13:

- `clients/nsls2api-slack/tests`: network-free unit tests using fake API and
  Slack responses; runnable without MongoDB:

  ```bash
  pip install './clients/nsls2api-slack[test]'
  python -m pytest clients/nsls2api-slack/tests
  ```

- `src/nsls2api/tests/clients`: contract tests against the real in-process
  API and the existing disposable MongoDB fixture; only Slack is faked.
  Follow the API repository's test setup and never point the fixtures at a
  shared database: they drop collections after each test.

Licensed under the repository's BSD 3-Clause license.

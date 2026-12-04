# wrgpt-buddy

Local companion for the WRGPT email poker game. It ingests the dealer's emails
(from Gmail or `.eml` files), parses them into hand state, and serves a small
Django web UI. See `spec.md` for the design.

## Setup

```sh
uv sync
uv run manage.py migrate
cp .env.example .env          # then set DJANGO_SECRET_KEY (bin/deploy does this for you)
```

Gmail OAuth: create a Desktop OAuth client in Google Cloud ([console][gcp]),
save it as `secrets/gmail-client.json`, then:

```sh
uv run manage.py gmail_auth   # opens a browser, writes secrets/gmail-token.json
```

## Everyday commands

```sh
uv run manage.py import_eml path/to/file.eml   # ingest a saved email
uv run manage.py poll_gmail                    # fetch new mail from Gmail
uv run manage.py reparse                       # re-run parsers over stored mail
uv run manage.py backfill_analyses --dry-run   # queue analyses of my past moves this year (runs after live work);
                                               # --redo re-analyzes ones already done
uv run pytest poker -q                         # tests
```

## Running locally

```sh
DJANGO_DEBUG=1 uv run manage.py runserver
```

## Deployment (always-on Mac)

Gunicorn listens on `0.0.0.0:8017` (every interface, so also `http://<lan-or-tailnet-ip>:8017`);
static files come from whitenoise
(`staticfiles/`); [local-redirector][lr] provides tailnet-only HTTPS at
<https://poker.kloninger.com/> (also `wrgpt.` and `wrgpt-buddy.kloninger.com`).

```sh
bin/install-launchd     # renders deploy/launchd/*.plist.in into /Library/LaunchDaemons (sudo), loads all three
bin/deploy              # waits for any running analysis (worker paused), then sync, migrate,
                        # collectstatic, restart web and the recommend worker; --now skips the wait
bin/status              # launchd state (system domain), log tails, last poll result
bin/uninstall-launchd   # sudo
```

The jobs are system LaunchDaemons that run as your user, so they start at boot with nobody
logged in; `bin/install-launchd`, `bin/deploy` and `bin/uninstall-launchd` ask for sudo.
Jobs: `com.sefk.wrgpt-buddy.web` (gunicorn, KeepAlive) and
`com.sefk.wrgpt-buddy.poll` (`bin/poll` every 180s). A failed poll writes
`POLL FAILED (exit N)` and the error to `poll.err.log`, and `bin/status`
reports the non-zero exit. Typical cause: expired Gmail auth, so re-run
`manage.py gmail_auth`.

`com.sefk.wrgpt-buddy.recommend` (`bin/recommend-worker`, KeepAlive) is the
recommendation worker described below. It runs under launchd with `HOME` and a
`PATH` that includes `~/.local/bin` and `/opt/homebrew/bin`, because it shells
out to the `claude` CLI.

There is no login: anyone who can reach it sees everything, including hole
cards for a hand in progress, and can press Ask models. The local-redirector
shares are tailnet-only, which is the access control. `ALLOWED_HOSTS`
defaults to `*`; `CSRF_TRUSTED_ORIGINS` is empty by default, since the
proxy's `X-Forwarded-Host`/`-Proto` make POSTs same-origin.

## Recommendations

For each decision point where it is your turn, the app asks four models what to
do: three local models served by LM Studio (Qwen, gpt-oss and Qwen Flash), one at
a time, then Sonnet through the `claude` CLI. A judge turn then continues the
Sonnet conversation, reusing its prompt cache, with the local answers added, and
compares them all. Each local model is graded against Sonnet: agree, same
action with a different size, or different action. Model names and settings are
in `buddy/settings.py` (`ADVICE_*`). Before each local call the app checks
`lms ps` and runs `lms load` (32k context, 1h TTL) if the model isn't loaded,
because JIT loads right after a reboot have stalled. The request timeout then
covers inference only (`ADVICE_LOCAL_TIMEOUT_S`, 300s).

Local models are asked for a strict JSON schema, except the ones in
`ADVICE_NO_SCHEMA_MODELS` (default gpt-oss and Qwen Flash, comma-separated). A schema
constrains decoding from the first token, so gpt-oss never gets its reasoning
phase and wrote half-finished thoughts into the answer ("…", "Wait…"), about
a third of the time. Without the schema it thinks first, and the reply is parsed
tolerantly (code fences, a list `reasoning`, a quoted `command`). Qwen Flash
behaves the same way: under the schema it skips thinking entirely.

Qwen Flash is `mlx-community/qwen3.8-flash-next` (MLX 4-bit, about 112 GB), so it
needs a big machine: the first load takes about 90s, then each answer about
35-80s with 1.5k-4k thinking tokens. It used to run on OpenRouter
(`qwen/qwen3.8-flash`). That path still works: set `OPENROUTER_API_KEY` and
`ADVICE_REMOTE_MODELS` (`model_id=Label`, comma-separated) to add hosted models.

Each recommendation shows its cost in two parts. **Billed** is what OpenRouter
charged, if any remote model is configured (the local models are free). **Notional** is Sonnet and the judge turn at
API list prices, as reported by the `claude` CLI; the Claude subscription covers
those, so it isn't money spent.

The analysis runs automatically when it is your turn, but the web UI never shows a
recommendation before you act: the hand page says only "Ready" until your move is
in the log, then shows the models' advice next to what you did. You can also
press Ask models (or Retry) to queue one. The history page grades each model
against your actual move.

```sh
uv run manage.py recommend              # analyze once, now
uv run manage.py recommend_worker       # long-running loop that handles queued/automatic requests
uv run manage.py recommend_worker --once  # a single pass, then exit
```

The worker is a launchd daemon (`bin/install-launchd` loads it; `bin/status` shows
its state and log tails). Logs: `~/Library/Logs/wrgpt-buddy/recommend.{out,err}.log`.

## Bankroll and analytics

The history page shows your bankroll after each hand and your current bankroll in
the heading. The Analytics tab graphs it per tournament (hand sequence by default,
or real time), with a dashed marker wherever you moved to another table. A new
tournament starts when a table change doesn't carry the bankroll over (see
`poker/bankroll.py`). `?t=<n>&x=time` preselects a view.

The Player ranking chart ranks everyone in the tournament, not just your table. It
uses the tournament-wide standings scraped from wrgpt.org
(`poker/standings.py`, at most every 30 minutes, run at the end of each poll; or
`manage.py scrape_standings --force`). Until a snapshot exists it falls back to the
players seen at your tables. One snapshot per day is kept (plus the newest), and the
"Tournament stacks" chart plots the stack range of everyone still in (25th–75th
percentile, median, average) from them, next to your own stack.

Friends are tracked too: `WRGPT_FRIENDS` (comma-separated player names, default
`OakTownDad,bdubbb`, matched case-insensitively) adds a line per friend to the
Tournament stacks chart and highlights them, with their neighbours, in the Player
ranking. Their history comes from the stored snapshots, so it is there from the
first one.

## Where things live

- Logs: `~/Library/Logs/wrgpt-buddy/{web,poll,recommend}.{out,err}.log`
- Secrets: `secrets/` (Gmail client and token) and `.env` (Django secret key); both are gitignored
- Database: `db.sqlite3`
- Config reference: `.env.example`

[gcp]: https://console.cloud.google.com/apis/credentials
[lr]: ../local-redirector/README.md

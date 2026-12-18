# mail-agents

Small self-hosted agents that read a mailbox, let an LLM pick out what matters and put the result where you
will see it. The prompts, calendar items and push messages are in **Dutch**.

| Agent | Reads | Produces |
|---|---|---|
| **School** (`app.py`) | Social Schools notification mails and their PDF attachments | Calendar items: activities, things to bring, deadlines, days off |
| **Private mail** (`priveagent.py`) | All other mail, minus the senders you exclude | Calendar items: appointments, trips, tickets, deliveries, payments |
| **Invoices** (`factuur.py`) | Runs inside the private mail agent | Invoice files in Seafile, as `<dir>/<year>/Factuur <company> <date>.pdf` |

They share one code base and one Docker image. The calendar is any CalDAV server (built for Radicale); push goes
through ntfy and/or Home Assistant.

## How it works

1. New mail is read over IMAP. The mailbox is opened read-only: nothing is moved, deleted or marked as read.
2. The LLM extracts items with a fixed JSON schema and quotes the sentence each item is based on.
3. A second pass compares new items with what is already planned that day: a duplicate, part of an existing
   activity, or separate.
4. Each day gets one all-day item, plus one item per activity with a time. Things to bring are listed inside the
   activity they belong to. An item you delete from the calendar stays deleted.

Guards against made-up data: the private mail agent drops an item when its date is not literally in the mail, and
invoice dates that cannot be found in the mail or PDF fall back to the date the mail was sent.

Invoices are taken from an attachment or a direct download link. Links must be https to a public host and must
return a real PDF. An invoice behind a login gives a push message with the link instead. Files are compared by
hash, so nothing is saved twice.

## Privacy

Mail text is sent to the LLM provider you configure. With OpenRouter, requests only go to providers that do not
train on the data and, by default, keep none of it (`OPENROUTER_ZDR`). Use `LLM_PROVIDER=ollama` to keep
everything on your own hardware. Put senders such as banks in `EXCLUDE_FROM`; their mail never reaches the model.

State, downloaded attachments and the Social Schools session are stored in `data/`. That folder and the `.env`
files are in `.gitignore`.

## Run it

```bash
cp .env.example .env
cp .env.prive.example .env.prive
chmod 600 .env .env.prive     # then fill them in
docker compose up -d --build
docker compose logs -f
```

Both examples start with `DRY_RUN=true`, which only logs what would happen. A dry run does mark mails as
processed, so delete `data/*/state.db` before you switch to `DRY_RUN=false`. Seafile uploads are **not** covered by
`DRY_RUN`: leave `SEAFILE_TOKEN` empty, or set `FACTUUR_LOCAL_DIR=/data/facturen` to write to a local folder.

Only want one agent? `docker compose up -d --build schoolagent` (or `priveagent`).

## Useful commands

```bash
# one run instead of a loop
docker compose run --rm schoolagent python app.py --once

# test the Social Schools login
docker compose run --rm schoolagent python app.py --ss-check

# save invoices from older mail, without push messages
docker compose run --rm priveagent python priveagent.py --facturen-sinds 2026-01-01 --limit 5

# preview a rebuild of the school calendar (--live really does it, after a backup)
docker compose run --rm schoolagent python rebuild.py --dry

# compare models on the same mails; never writes to the calendar
docker compose run --rm schoolagent python compare.py --fetch
docker compose run --rm schoolagent python compare.py MODEL_A MODEL_B
```

## Social Schools

`socialschools.py` is an unofficial client for the web app and is not affiliated with Social Schools. It logs in
with your own parent account, makes about one request per second and only fetches attachments of mails it is
processing. It can break when the web app changes; mail is still processed without attachments if it does.

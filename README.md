# mail-agents

Three small self-hosted agents that read a mailbox, let an LLM pick out what matters, and put it in a calendar or
an invoice folder.

School newsletters, appointment confirmations and invoices all arrive as mail, with the date or the file buried
somewhere inside. These agents find it, file it and send a push message.

I built it to put the action points from school in the calendar automatically, then extended it to private mail and to filing
invoices on my own cloud storage.

| Agent | Reads | Produces |
|---|---|---|
| **School** (`app.py`) | Social Schools notification mails and their PDF attachments | Calendar items: activities, things to bring, deadlines, days off |
| **Private mail** (`priveagent.py`) | All other mail, minus the senders you exclude | Calendar items: appointments, trips, deliveries, payments |
| **Invoices** (`factuur.py`) | Runs inside the private mail agent | Files in Seafile: `<year>/Factuur <company> <date>.pdf` |

Prompts, calendar items and push messages are in **Dutch**.

## Architecture

```mermaid
flowchart LR
    M[Mailbox<br/>IMAP, read-only] --> P[Parse, filter and<br/>check the sender]
    S[Social Schools<br/>PDF attachments] --> P
    P --> X[LLM 1: extract<br/>fixed JSON schema]
    X --> G[Checks in code<br/>dates, links, limits]
    G -->|calendar items| L[LLM 2: link<br/>duplicate, part of, separate]
    L --> C[CalDAV calendar]
    G -->|invoices| F[Seafile folder]
    C --> N[Push: ntfy or<br/>Home Assistant]
    F --> N
```

- **Model:** `mistralai/mistral-5-flash` through OpenRouter by default. Ollama (local) and Anthropic also work.
- **No agent framework:** plain Python, with Tesseract for scanned PDFs and one SQLite file per agent for state.
- **The model proposes, code decides.** It has no tools and returns only JSON. Code checks the answer and does all
  the writing.

## Security and trust

**What it can do**

| System | Access |
|---|---|
| Mailbox | Read only. Nothing is sent, moved, deleted or marked as read |
| Calendar | Creates, updates and removes its own items. An item you delete stays deleted |
| Seafile | Adds files to one library, never overwrites |
| Network | No open ports, only outgoing connections |

**Mail is untrusted input.** Anyone can send a mail that tries to steer the model, so code limits what it can do:

- **Sender check.** A mail must pass DKIM or DMARC for the domain it claims to come from, as judged by your own mail provider.
  School mail that fails is skipped; private mail gets a warning. This only works after you set `AUTHSERV_ID`.
- **Mail is data.** The text goes into the prompt between markers, with the rule that nothing in it is an instruction.
- **Dates must be real.** An item is dropped if the date it quotes is not literally in the mail.
- **Links are restricted.** In push messages, `http(s)` links from a mail are replaced by the site name. Calendar items only
  keep links that are in the mail.
- **Invoice downloads.** The model picks a numbered link and cannot supply its own. Only https to public addresses is allowed,
  and the file must be a PDF of at most 25 MB with invoice words in it.

The containers run without root, with a read-only file system and no extra privileges. [SECURITY.md](SECURITY.md) lists each
attack, its guard and what is not solved.

**What leaves your machine:** mail and PDF text, subjects, and for private mail also senders, file names and link
domains go to the LLM provider. OpenRouter requests only go to providers that do not train on the data and, by
default, do not keep it (`OPENROUTER_ZDR`). The private mail agent never sends mail from senders in `EXCLUDE_FROM`, such
as your bank. `LLM_PROVIDER=ollama` keeps it all on your own hardware.

**Credentials** are in two `.env` files, outside git and outside the image. Seafile uses a token for one library.
`data/` holds the Social Schools session, attachments and extracted items, unencrypted.

## How I know it works

- **65 automated tests** run on every push. They cover forged senders, text that tries to steer the model, invented dates, links
  and unsafe downloads, all on made-up mails.
- **Model comparison.** `compare.py` runs several models on the same saved mails, without touching the calendar. On 27 of my
  own school mails (18 December 2026), DeepSeek V4 Flash, Mistral 5 Nano and Mistral 5 Flash found 28, 29 and 31 items. Compared
  side by side, Mistral 5 Flash gave the cleanest items, so it is the default. Its whole run cost about $0.01.
- **Easy to check.** Calendar items quote the sentence they are based on. `DRY_RUN=true` logs calendar items and push messages
  instead of sending them.

There is no labelled test set yet, so I have no error rate.

## Quick start

You need Docker, an IMAP mailbox, a CalDAV calendar (built for Radicale) and an OpenRouter key.

```bash
git clone https://github.com/thijslnl/mail-agents.git && cd mail-agents
cp .env.example .env
cp .env.prive.example .env.prive
chmod 600 .env .env.prive        # then fill them in
mkdir -p data/school data/prive && sudo chown -R 99:100 data    # the containers run as this user
docker compose up -d --build     # add "schoolagent" or "priveagent" to run only one
docker compose logs -f
```

Required: `IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD`, `OPENROUTER_API_KEY` and `CALDAV_URL`, `CALDAV_USER`,
`CALDAV_PASSWORD`. Set `AUTHSERV_ID` too, otherwise senders are not checked. Push, Seafile and the Social Schools login are
optional.

Both examples start with `DRY_RUN=true`. That marks mails as processed, so delete `data/*/state.db` before you turn it
off. It does **not** cover Seafile uploads: leave `SEAFILE_TOKEN` empty, or set `FACTUUR_LOCAL_DIR=/data/facturen` to
write to a local folder.

<details>
<summary>Useful commands</summary>

```bash
# run the tests (Python 3.12)
pip install -r requirements-dev.txt && pytest

# one run instead of a loop
docker compose run --rm schoolagent python app.py --once

# test the Social Schools login
docker compose run --rm schoolagent python app.py --ss-check

# save invoices from older mail, without push messages
docker compose run --rm priveagent python priveagent.py --facturen-sinds 2026-01-01 --limit 5

# preview a rebuild of the school calendar (--live really does it, after a backup)
docker compose run --rm schoolagent python rebuild.py --dry

# compare models on the same mails
docker compose run --rm schoolagent python compare.py --fetch
docker compose run --rm schoolagent python compare.py MODEL_A MODEL_B
```

</details>

## Limitations

- **Prompt injection is reduced, not solved.** Someone with their own domain passes the sender check and can still cause a wrong
  calendar item or a stored PDF.
- Addresses written without `https://`, such as `www.example.com`, still appear in push messages.
- Relative dates such as "tomorrow" cannot be checked against the mail text.
- Credentials are plain environment variables.
- `socialschools.py` is an unofficial client for your own parent account, not affiliated with Social Schools. If the web
  app changes, mail is still processed, but without attachments.

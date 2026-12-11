# obsidian-vault-web

A self-hosted web companion for an [Obsidian](https://obsidian.md) vault that lives in a Git repository.
Open it from a phone or tablet, browse and search your notes, drop a quick memo into your inbox
(committed and pushed to Git), and ask an AI concierge questions that are answered from your own notes.

> This is an independent, unofficial project. It is not affiliated with or endorsed by Obsidian.md.

## Why

Obsidian on a desktop is great, but when the PC is not around you still want to
capture a thought, look something up, or ask "what did I write about X last month?".
This app keeps **the Git repository as the single source of truth** for your Markdown and only
stores a search index on the server, so you can stop using it at any time and your vault is untouched.

## Features

- **Browse** – collapsible folder tree, Markdown rendering (wikilinks resolved), "open on GitHub" link
- **Search** – keyword search combined with semantic search (pgvector) using reciprocal rank fusion
- **Quick capture** – title + body → a new file in `00_Inbox/YYYY-MM-DD-<title>.md`, committed and pushed
- **AI concierge** – RAG chat (Claude) that cites the notes it used as `[[Note#Heading]]` links; read-only
- **Read aloud** – an answer can be read aloud with ElevenLabs text-to-speech. Audio is synthesized once per
  message and kept in private storage, so replaying it costs nothing
- **Voice conversation** (`/voice`) – talk to the concierge through the ElevenLabs Agents Platform over WebRTC.
  The agent searches your vault through a webhook tool; the webhook checks a shared secret and a per-session
  token that decides whose vault is searched. Conversations have a time limit and end after a long silence
- **Sync** – one button pulls the repository, re-indexes only the files changed since the last sync,
  and fills in embeddings that could not be created earlier
- **Multi-tenant, no public sign-up** – accounts are created on the server; each user has an isolated vault configuration, clone and index. Email/password + TOTP MFA

## Design principles

1. Markdown lives in Git. The database holds only paths, titles, frontmatter, chunks and embeddings.
2. The web app **never edits existing notes** (avoids conflicts with unpushed desktop changes);
   it only adds new files under the inbox folder. Existing notes link out to GitHub for editing.
3. The AI has **no write access** to the vault. Chat history stays in PostgreSQL, not in the vault.
4. Git access uses a repository-scoped **deploy key** (write) generated per user and stored encrypted.

## Stack

Django 5.2 + Django Ninja · PostgreSQL 15 with pgvector · SvelteKit 5 (Svelte 5) · Docker Compose ·
Anthropic API (answers) · OpenAI embeddings (`text-embedding-3-small`, optional) ·
ElevenLabs (read aloud and voice conversation, optional)

## Quick start (development)

```bash
cd vault-web-core
cp .env.example .env            # fill in ANTHROPIC_API_KEY, OPENAI_API_KEY (optional), FIELD_ENCRYPTION_KEY
docker compose -f docker-compose.dev.yml up -d --build
docker compose -f docker-compose.dev.yml exec backend python manage.py createsuperuser   # accounts are created on the server
```

Open http://localhost:5173, log in, and go to **Vault 設定** (`/settings/vault`):

1. Generate a deploy key and register the public key on your vault repository
   (Settings → Deploy keys, **Allow write access**).
2. Enter the SSH URL of the repository (`git@github.com:you/your-vault.git`), the branch, and save.
3. Run the connection test, then press **同期 (Sync)** to clone and index the vault.

Every account has its own configuration, deploy key, clone and index; nothing is shared between users.
If several projects run on the same machine, add `-f docker-compose.local-ports.yml` (see `PROJECT.md`).

## Configuration

Per-user settings (repository URL, branch, author, inbox folder, excluded folders, GitHub link
template, deploy key) live in the database and are edited on `/settings/vault`. The private key is
stored encrypted with `FIELD_ENCRYPTION_KEY` and never leaves the server.

Server-wide environment variables:

| Variable | Meaning |
|---|---|
| `VAULT_DATA_DIR` | Parent directory for per-user clones, keys and locks (default `/vault-data` in Docker) |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` | Answer generation |
| `OPENAI_API_KEY` | Embeddings. Leave empty to run keyword search only |
| `FIELD_ENCRYPTION_KEY` | Fernet key used for MFA secrets and deploy keys |
| `ELEVENLABS_API_KEY` | Read aloud. Leave empty to hide the button |
| `ELEVENLABS_AGENT_ID`, `VOICE_TOOL_SECRET` | Voice conversation, together with `ELEVENLABS_API_KEY`. Create the agent with `python manage.py setup_voice_agent` |

See `vault-web-core/.env.example` for the full list and `API_CONTRACT.md` for the HTTP API.

### Telling the AI concierge about your vault (optional)

If your vault contains `.vault-web/concierge.md`, its body (frontmatter removed, up to 4,000
characters) is added to the concierge's system prompt under "この vault の案内". Use it for hints the
search cannot infer, for example which ledger is the authoritative record, how you write dates, or
which notes are dated snapshots. Only this one fixed path is read (dot folders stay excluded from
browsing, indexing and the AI's tools; symlinks are refused). The content is treated as data you
wrote, not as a security boundary. Without the file, no extra section is added.
Existing deployments that used `VAULT_*` variables and `secrets/vault_deploy_key` can be migrated with
`python manage.py vault_config_import --user <email> --repo-url <url> --deploy-key-file <path> --adopt-clone <dir>`.

## Repository layout

```
vault-web-core/
├── backend/            Django + Django Ninja (accounts, vault)
├── frontend-sveltekit/ SvelteKit 5 app
└── docker-compose*.yml dev / prod / local-ports / shared-proxy overrides
```

Developer rules (environment checks, restart rules, test commands) are in `PROJECT.md`.
Production notes are in `vault-web-core/PRODUCTION_DEPLOYMENT.md`.

## Privacy note for contributors

Never put real vault content (note titles, names, snippets) into code, tests, docs or commit messages.
Tests use a throw-away bare repository with fictional notes.

## License

MIT – see `LICENSE`.

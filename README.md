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
- **Sync** – one button pulls the repository and re-indexes only the files that changed
- **Single-user by design** – no public sign-up; the account is created on the server. Email/password + TOTP MFA

## Design principles

1. Markdown lives in Git. The database holds only paths, titles, frontmatter, chunks and embeddings.
2. The web app **never edits existing notes** (avoids conflicts with unpushed desktop changes);
   it only adds new files under the inbox folder. Existing notes link out to GitHub for editing.
3. The AI has **no write access** to the vault. Chat history stays in PostgreSQL, not in the vault.
4. Git access uses a repository-scoped **deploy key** (write) stored outside the repo.

## Stack

Django 5.2 + Django Ninja · PostgreSQL 15 with pgvector · SvelteKit 5 (Svelte 5) · Docker Compose ·
Anthropic API (answers) · OpenAI embeddings (`text-embedding-3-small`, optional)

## Quick start (development)

```bash
cd vault-web-core
cp .env.example .env            # fill in ANTHROPIC_API_KEY, OPENAI_API_KEY (optional), FIELD_ENCRYPTION_KEY, VAULT_REPO_URL
mkdir -p secrets
ssh-keygen -t ed25519 -N "" -f secrets/vault_deploy_key -C "obsidian-vault-web"
# Register secrets/vault_deploy_key.pub on your vault repository as a deploy key WITH write access.

docker compose -f docker-compose.dev.yml up -d --build
docker compose -f docker-compose.dev.yml exec backend python manage.py createsuperuser   # the only account
docker compose -f docker-compose.dev.yml exec backend python manage.py reindex_vault      # first full index
```

Open http://localhost:5173, log in, press **同期 (Sync)**, and browse your vault.
If several projects run on the same machine, add `-f docker-compose.local-ports.yml` (see `PROJECT.md`).

Set `VAULT_BRANCH` if the app should work on a branch other than `main`
(handy while developing: test memos land on a branch instead of your real `main`).

## Configuration

| Variable | Meaning |
|---|---|
| `VAULT_REPO_URL` | SSH URL of the vault repository (required) |
| `VAULT_BRANCH` | Branch to pull from / push to (default `main`) |
| `VAULT_GITHUB_BLOB_URL` | Template for "open on GitHub" links; derived automatically for GitHub URLs |
| `VAULT_INBOX_DIR` | Folder for quick captures (default `00_Inbox`) |
| `VAULT_INDEX_EXCLUDE_DIRS` | Top-level folders excluded from the index (default `scripts,tmp,logs,config,templates`) |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` | Answer generation |
| `OPENAI_API_KEY` | Embeddings. Leave empty to run keyword search only |

See `vault-web-core/.env.example` for the full list and `API_CONTRACT.md` for the HTTP API.

## Repository layout

```
vault-web-core/
├── backend/            Django + Django Ninja (accounts, vault)
├── frontend-sveltekit/ SvelteKit 5 app
├── docker-compose*.yml dev / prod / local-ports / shared-proxy overrides
└── secrets/            deploy key (git-ignored)
```

Developer rules (environment checks, restart rules, test commands) are in `PROJECT.md`.
Production notes are in `vault-web-core/PRODUCTION_DEPLOYMENT.md`.

## Privacy note for contributors

Never put real vault content (note titles, names, snippets) into code, tests, docs or commit messages.
Tests use a throw-away bare repository with fictional notes.

## License

MIT – see `LICENSE`.

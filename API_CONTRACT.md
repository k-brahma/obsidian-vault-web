# vault API 契約（backend / frontend 共通の正本）

backend（Django Ninja）と frontend（SvelteKit）を別々に作るための取り決め。
**どちらかが変えたくなったら、先にこのファイルを更新してから実装する。**

- すべて JWT 認証（`Authorization: Bearer`）。既存の `accounts` と同じ `AuthBearer`。
- prefix は `/api/vault/`。
- エラーは既存と同じ `{"detail": "..."}`（`ErrorSchema`）。
- 日時は ISO 8601（UTC、`Z` 付き）。
- パス（`path`）は vault ルートからの相対パス。区切りは `/`。先頭に `/` を付けない。例: `00_Inbox/2026-09-06-メモ.md`

## 1. 状態

### `GET /api/vault/status/`

```json
{
  "branch": "main",
  "head_commit": "f4f3a12…",
  "head_committed_at": "2026-09-06T04:12:00Z",
  "last_synced_at": "2026-09-06T04:20:00Z",
  "last_indexed_at": "2026-09-06T04:20:30Z",
  "note_count": 1776,
  "chunk_count": 9800,
  "embedding_enabled": true,
  "github_repo_url": "https://github.com/your-name/your-vault"
}
```

`last_synced_at` / `last_indexed_at` / `head_commit` は一度も同期していなければ `null`。

### `POST /api/vault/sync/`

`git fetch` + `pull --ff-only`（または rebase）→ 変更のあった `.md` だけ再インデックス。同期処理は同時に 1 本だけ（ロック中は 409）。

```json
{
  "pulled": true,
  "head_commit": "…",
  "changed": 12,
  "indexed": 12,
  "removed": 1,
  "embedded_chunks": 40,
  "duration_ms": 3200
}
```

- 409: `{"detail": "sync already running"}`
- 502: git / GitHub に到達できない

## 2. ツリーと閲覧

### `GET /api/vault/tree/`

vault の `.md` を含むディレクトリツリー。除外ディレクトリ（ドット始まり、`scripts`、`tmp`、`logs`、`config`、`templates`）は含めない。ファイルは `.md` のみ。

```json
{
  "root": {
    "name": "",
    "path": "",
    "type": "dir",
    "children": [
      {
        "name": "00_Inbox",
        "path": "00_Inbox",
        "type": "dir",
        "children": [
          {
            "name": "2026-09-06-メモ.md",
            "path": "00_Inbox/2026-09-06-メモ.md",
            "type": "file",
            "title": "メモ",
            "size": 1234,
            "modified_at": "2026-09-06T04:12:00Z",
            "github_url": "https://github.com/your-name/your-vault/blob/main/00_Inbox/2026-09-06-%E3%83%A1%E3%83%A2.md?plain=1"
          }
        ]
      }
    ]
  }
}
```

- ディレクトリは名前順、ファイルは名前順。`children` は dir → file の順。
- `title` はファイル名から `.md` を外したもの（frontmatter の `title` があればそちら）。
- `github_url` の `path` 部分は URL エンコード済み。branch は `VAULT_BRANCH`。

### `GET /api/vault/notes/?path=<path>`

```json
{
  "path": "00_Inbox/2026-09-06-メモ.md",
  "title": "メモ",
  "content": "---\ntitle: …\n---\n\n# 本文 …",
  "frontmatter": {"title": "…", "tags": ["a", "b"]},
  "body": "# 本文 …",
  "size": 1234,
  "modified_at": "2026-09-06T04:12:00Z",
  "github_url": "https://github.com/…?plain=1",
  "backlinks": [
    {"path": "10_Daily/2026-09-06.md", "title": "2026-09-06"}
  ]
}
```

- `content` は frontmatter 込みの生テキスト。`body` は frontmatter を除いた本文。
- `backlinks` は第1段階では**空配列でもよい**（インデックスに wikilink があれば返す）。
- 400: path が不正（`..`、絶対パス、`.md` 以外、除外ディレクトリ）
- 404: 存在しない

### `GET /api/vault/resolve/?name=<wikilink 名>`

`[[ノート名]]` をパスに解決する。`name` は `#見出し` や `|表示名` を除いた部分。

```json
{"path": "40_Knowledge/Web開発/Django Svelte 開発.md", "title": "Django Svelte 開発"}
```

- 同名が複数あるときは Obsidian と同じく最も浅いパスを返す。
- 404: 見つからない

## 3. 検索

### `GET /api/vault/search/?q=<query>&limit=20`

キーワード検索（第1段階は本文・タイトルの部分一致、スペース区切りは AND）。embedding があれば意味検索と混ぜる（RRF）。

```json
{
  "query": "読書 メモ",
  "results": [
    {
      "path": "40_Knowledge/読書/2026-09-02 架空の本 読書メモ.md",
      "title": "2026-09-02 架空の本 読書メモ",
      "heading": "## 要点",
      "snippet": "…この本の **読書** メモは…",
      "score": 0.82,
      "modified_at": "2026-09-02T10:00:00Z",
      "github_url": "https://github.com/…?plain=1"
    }
  ]
}
```

- `snippet` はプレーンテキスト（HTML なし）。前後 80 文字程度。
- `heading` は該当チャンクの見出し（なければ `null`）。
- 空の `q` は 400。

## 4. クイックメモ（Inbox に新規追加）

### `POST /api/vault/capture/`

```json
{"title": "思いついたこと", "body": "本文（Markdown）"}
```

- `title` は任意。空なら `YYYY-MM-DD-HHMM-memo` を使う。
- 保存先は `00_Inbox/YYYY-MM-DD-<title>.md`。同名があれば `-2`, `-3` …。
- ファイル名に使えない文字（`/ \ : * ? " < > |`）は `-` に置換。
- ファイル内容:

```markdown
---
date: 2026-09-06
source: vault-web
---

# 思いついたこと

本文
```

- 処理: ファイル作成 → `git add` → `git commit`（author は `VAULT_GIT_AUTHOR_*`、message `Add inbox note: <title>`）→ `git pull --rebase` → `git push`。
- push に失敗したら commit は残したまま 502 を返す（次の sync / capture で再 push を試みる）。
- **既存ファイルは絶対に上書きしない**。

レスポンス（201）:

```json
{
  "path": "00_Inbox/2026-09-06-思いついたこと.md",
  "title": "思いついたこと",
  "commit": "abc1234",
  "pushed": true,
  "github_url": "https://github.com/…?plain=1"
}
```

## 5. AI コンシェルジュ（RAG チャット）

スレッドはユーザー単位で複数持てる。会話履歴は DB（PostgreSQL）に保存し、vault には書かない。

### `GET /api/vault/chat/threads/`

```json
[
  {"id": 12, "title": "読書メモの整理", "created_at": "…", "updated_at": "…", "message_count": 6}
]
```

`updated_at` 降順。

### `POST /api/vault/chat/threads/`

```json
{"title": ""}
```

→ 201 で上と同じ形（title 空なら最初のユーザー発言の先頭 40 文字を後で入れる）。

### `GET /api/vault/chat/threads/{id}/`

```json
{
  "id": 12,
  "title": "…",
  "created_at": "…",
  "updated_at": "…",
  "messages": [
    {"id": 1, "role": "user", "content": "…", "created_at": "…", "sources": []},
    {"id": 2, "role": "assistant", "content": "…", "created_at": "…",
     "sources": [{"path": "…", "title": "…", "heading": "## …", "github_url": "…"}]}
  ]
}
```

### `DELETE /api/vault/chat/threads/{id}/` → 204

### `POST /api/vault/chat/threads/{id}/messages/`（SSE）

```json
{"message": "最近読んだ本のメモを要約して"}
```

`Content-Type: text/event-stream`。SSE の形式は次のとおり（`sources` → `delta` → `done`）:

```
data: {"sources": [{"path": "...", "title": "...", "heading": "## ...", "github_url": "..."}]}

data: {"delta": "回答の断片"}

data: {"delta": "…"}

data: {"done": true, "message_id": 34}
```

- 最初に `sources`（検索で使ったノート、最大 8 件）を 1 回流し、その後 `delta` を流す。
- 失敗時は `data: {"error": "..."}` で終わる。
- 回答本文には出典を `[[ノート名#見出し]]` の形で含めるよう system prompt で指示する。frontend は `[[…]]` を `/vault/note?path=` へのリンクに変換する（`resolve` API で解決）。
- ユーザー発言は受信時に保存、assistant 発言は完了時に保存。
- AI は**読み取り専用**。vault への書き込みツールは持たせない。

## 6. frontend の画面と API の対応

| 画面 | 用途 | 使う API |
|---|---|---|
| `/capture` | クイックメモ（ログイン後の初期画面） | `POST capture/` |
| `/vault` | ツリー表示。ファイルをクリックで右（モバイルは下）に本文、GitHub で開くリンク | `GET tree/`, `GET notes/` |
| `/vault/note?path=…` | ノート単体表示（検索結果・チャット出典からの遷移先） | `GET notes/`, `GET resolve/` |
| `/search` | キーワード検索 | `GET search/` |
| `/chat` と `/chat/[id]` | AI コンシェルジュ | `chat/threads/*` |
| `/settings/account` | 既存（アカウント・MFA） | 既存 |

ナビ: 保存 / ノート / 検索 / AI相談（`nav.capture` / `nav.vault` / `nav.search` / `nav.chat`）。
右上の「同期」ボタン（または `/vault` 内）で `POST sync/` を呼び、結果をトーストで出す。

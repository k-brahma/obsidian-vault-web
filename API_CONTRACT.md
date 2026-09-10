# vault API 契約（backend / frontend 共通の正本）

backend（Django Ninja）と frontend（SvelteKit）を別々に作るための取り決め。
**どちらかが変えたくなったら、先にこのファイルを更新してから実装する。**

- すべて JWT 認証（`Authorization: Bearer`）。既存の `accounts` と同じ `AuthBearer`。
- **マルチテナント**: vault の設定・clone・索引・チャットはすべて `request.auth`（ログインユーザー）に紐づく。他ユーザーのデータは存在しないものとして扱う（404、一覧に出ない）。設定が無いユーザーには §7 の `409 vault not configured` を返す。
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
  "speech_enabled": true,
  "github_repo_url": "https://github.com/your-name/your-vault",
  "configured": true
}
```

`speech_enabled` は読み上げ（ElevenLabs）が使えるか（`ELEVENLABS_API_KEY` の有無）。frontend はこれが `false` なら読み上げボタンを出さない。

`configured` が `false`（設定なし）のときは他の値は `null` / 0 で返す（status だけは 409 にしない）。`last_synced_at` / `last_indexed_at` / `head_commit` は一度も同期していなければ `null`。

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

- `body` は 100,000 文字まで（超過は 422）。`title` は任意（**100 文字まで**。超えると 400 `title too long`）。空なら `YYYY-MM-DD-HHMM-memo` を使う。ファイル名は UTF-8 で 200 バイトに切り詰める。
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
     "sources": [{"path": "…", "title": "…", "heading": "## …", "github_url": "…"}],
     "has_audio": true}
  ]
}
```

`has_audio` は読み上げ音声を保存済みか（assistant 発言のみ `true` になりうる）。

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

### `POST /api/vault/chat/threads/{id}/messages/{message_id}/speech/`（読み上げ）

assistant 発言の読み上げ音声を返す。body なし。

→ 200 `Content-Type: audio/mpeg`（本文は MP3。`X-Speech-Cached: true|false` は保存済みを返したか）

- 音声は発言ごとに **1 回だけ** ElevenLabs で合成し、サーバの非公開ストレージ（`STORAGES['vault_audio']`、既定 `MEDIA_ROOT/private/chat_audio/<user>/<thread>/<message>.mp3`）に保存する。2 回目以降は保存済みを返す（ElevenLabs は呼ばない）。
- 読み上げ本文は Markdown を平文にしたもの（`[[ノート名#見出し]]` はノート名だけ、コードブロックは「（コードは省略します）」、見出し・箇条書き・強調の記号は除去）。`ELEVENLABS_MAX_CHARS`（既定 2000）を超えるぶんは文末で切る。
- 音声ファイルは URL では配信しない（この API が認可の境界）。スレッド削除で発言と一緒に消える。
- 404: 他人のスレッド、URL のスレッドに属さない発言、または assistant 以外の発言
- 422: `{"detail": "nothing to read aloud"}`（記号だけで読む本文が無い）
- 502: `{"detail": "speech synthesis failed"}`（ElevenLabs が音声を返さなかった。何も保存しない）
- 503: `{"detail": "speech not configured"}`（`ELEVENLABS_API_KEY` 未設定。保存済みの音声があればそれを返す）
- レート制限は `THROTTLE_VAULT_SPEECH_RATE`（PROD 既定 `20/m`）。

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

## 7. ユーザーごとの vault 設定（マルチテナント）

vault の接続情報は `.env` ではなく DB の `VaultConfig`（ユーザーに 1:1）に持つ。サーバ側の `.env` に残るのは `VAULT_DATA_DIR`（clone・鍵・ロックを置く親ディレクトリ）と AI のキーだけ。

- clone 先: `<VAULT_DATA_DIR>/<user.id>/repo`、鍵: `<VAULT_DATA_DIR>/<user.id>/ssh/`、ロック: `<VAULT_DATA_DIR>/.locks/<user.id>.lock`。ユーザーをまたいで共有しない（ロックだけ作業領域の外に置くのは、設定削除で保持中のロックごと消えて排他が破れるのを防ぐため）。
- Deploy Key の秘密鍵は DB に **暗号化**（`FIELD_ENCRYPTION_KEY`、MFA secret と同じ方式）して保存し、API からは**絶対に返さない**。返すのは公開鍵と fingerprint だけ。
- `repo_url` は SSH 形式のみ受け付ける: `git@host:owner/repo.git` または `ssh://git@host/owner/repo.git`。`-` 始まり・空白・`ext::`・`file://`・ローカルパス・`https://` は 400。さらに **SSH ユーザーは `git` のみ、ホストはサーバ設定 `VAULT_ALLOWED_GIT_HOSTS`（既定 `github.com` / `gitlab.com` / `bitbucket.org` / `codeberg.org`）に完全一致するもののみ、IP アドレス表記とポート指定は不可**（内部ネットワークへの到達確認に使われないようにするため）。`branch` は `git check-ref-format --branch` に通る名前のみ（`-` 始まり不可）。
- `repo_url` か `branch` を変更したら、そのユーザーの clone・`Note`・`NoteChunk`・`SyncState` を破棄する（索引は旧リポジトリのものなので）。チャット履歴は残す。レスポンスに `"reset": true` を含める。
- 設定が無い状態で §1〜§5 の API（`status/` を除く）を呼ぶと `409 {"detail": "vault not configured"}`。frontend は 409 を受けたら `/settings/vault` へ誘導する。

### `GET /api/vault/config/`

```json
{
  "configured": true,
  "repo_url": "git@github.com:your-name/your-vault.git",
  "branch": "main",
  "git_author_name": "vault-web",
  "git_author_email": "vault-web@example.com",
  "inbox_dir": "00_Inbox",
  "index_exclude_dirs": ["scripts", "tmp", "logs", "config", "templates"],
  "github_blob_url": "https://github.com/your-name/your-vault/blob/{branch}/{path}?plain=1",
  "deploy_key_public": "ssh-ed25519 AAAA… vault-web (user@example.com)",
  "deploy_key_fingerprint": "SHA256:…",
  "has_deploy_key": true,
  "clone_present": true,
  "updated_at": "…"
}
```

設定が無ければ `configured: false` で、他は既定値（`repo_url` は `""`、`has_deploy_key` は `false`）。

### `PUT /api/vault/config/`

```json
{
  "repo_url": "git@github.com:your-name/your-vault.git",
  "branch": "main",
  "git_author_name": "vault-web",
  "git_author_email": "vault-web@example.com",
  "inbox_dir": "00_Inbox",
  "index_exclude_dirs": ["scripts", "tmp"],
  "github_blob_url": ""
}
```

- 無ければ作成、あれば更新。`github_blob_url` が空なら GitHub の URL から自動導出（GitHub 以外は空 = リンクなし）。値を入れる場合は `https://` 始まりで `{path}` を含み、置換子は `{branch}` と `{path}` だけ（他の `{`・`}` は 400）。
- `inbox_dir` はパスの安全規則（相対・`..` なし・ドット始まりなし）に従う 1 階層以上のディレクトリ名。
- `git_author_name`（100 文字まで）と `git_author_email`（254 文字まで）は、改行・制御文字・`<`・`>` を含められない。`git_author_email` は簡易的な形式チェックを通る必要がある。**この 2 つは省略可**で、省略時は既存値を維持する（既存値が無い / 検証を通らない場合は既定値 `vault-web` / `vault-web@example.com`）。
- `github_blob_url` に `GET` が返した導出値をそのまま送り返した場合は「指定なし」として扱う（そのまま保存すると、あとで `repo_url` を変えても旧リポジトリへのリンクが固定されるため）。
- レスポンスは `GET` と同じ形に `"reset": true|false` を足したもの。
- 400: 検証エラー（`detail` に理由）。保存済みの `repo_url` が現在の許可ホストから外れている場合も 400（`detail` は `repo_url is no longer allowed: …`）。
- 409: そのユーザーの同期 / クイックメモが実行中（設定変更は clone を消しうるので排他する）。`DELETE /config/`・`POST /config/deploy-key/`・`POST /config/test/` も同様。
- 429: レート制限（`{"detail": "too many requests"}`、`Retry-After` に待ち秒数）。`PUT /config/`・`DELETE /config/`・`POST /config/deploy-key/`・`POST /config/test/`・`POST /sync/`・`POST /capture/`・`POST /chat/threads/{id}/messages/`・`POST /chat/threads/{id}/messages/{message_id}/speech/` に掛かる（本番のみ既定で有効。カウンタは用途ごと・利用者ごとに独立）。
- 502: 作業領域（clone・鍵）を消せず設定を変更できなかった（`{"detail": "failed to remove vault workspace"}`）。設定は変更前のまま残る。`DELETE /config/` も同様。

### `POST /api/vault/config/deploy-key/`

新しい ed25519 鍵ペアを生成して保存する（既存の鍵は置き換え）。本文なし。

```json
{"deploy_key_public": "ssh-ed25519 AAAA… vault-web (user@example.com)", "deploy_key_fingerprint": "SHA256:…"}
```

- 設定がまだ無ければ、既定値で `VaultConfig` を作ってから鍵を付ける（`repo_url` は空のまま）。

### `POST /api/vault/config/test/`

保存済みの設定と鍵で `git ls-remote` を実行して到達確認する（clone はしない）。

```json
{"ok": true, "message": "connected", "branch_found": true}
```

- 失敗時も 200 で `ok: false`、`message` に要約（鍵未登録、リポジトリなし、branch なし）。git の生出力から秘密情報が漏れないよう、`message` は定型文にする。
- `repo_url` か鍵が無ければ 400。

### `DELETE /api/vault/config/`

設定・鍵・clone・索引（`Note` / `NoteChunk` / `SyncState`）を削除する。チャット履歴は残す。→ 204

### 分離の検証（テストで必ず担保すること）

- ユーザー B のトークンで A の `notes/` `resolve/` `search/` `tree/` `chat/threads/{id}/` を呼んでも A のデータが返らない（404 または空）。
- B の `config/` は B のものだけ返り、A の鍵・URL が混ざらない。
- `search/` の結果・AI の `sources`・`backlinks` に他ユーザーのノートが出ない（`Note.user` でフィルタ）。
- clone ディレクトリとロックがユーザーごとに分かれている。
- `repo_url` / `branch` / `inbox_dir` の不正値（オプション注入・パストラバーサル）が 400 になる。

### `manage.py` コマンド

- `vault_config_import --user <email> --repo-url <url> [--branch main] [--deploy-key-file <path>] [--adopt-clone <dir>]`: 既存環境（`.env` + `secrets/` 時代）からの移行用。鍵ファイルを読んで暗号化保存し、`--adopt-clone` があれば既存 clone をそのユーザーのディレクトリへ移す。
- `reindex_vault --user <email> [--no-embed]`: そのユーザーの vault をフル再索引。

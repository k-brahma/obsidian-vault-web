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
  "voice_enabled": true,
  "github_repo_url": "https://github.com/your-name/your-vault",
  "configured": true
}
```

`speech_enabled` は読み上げ（ElevenLabs）が使えるか（`ELEVENLABS_API_KEY` の有無）。frontend はこれが `false` なら読み上げボタンを出さない。

`voice_enabled` は音声対話（§5b）が使えるか（`ELEVENLABS_API_KEY` / `ELEVENLABS_AGENT_ID` / `VOICE_TOOL_SECRET` がすべて設定済み）。frontend はこれが `false` なら `/voice` で「未設定」の案内を出し、開始ボタンを出さない。

`configured` が `false`（設定なし）のときは他の値は `null` / 0 で返す（status だけは 409 にしない）。`last_synced_at` / `last_indexed_at` / `head_commit` は一度も同期していなければ `null`。

### `POST /api/vault/sync/`

`git fetch` + `pull --ff-only`（または rebase）→ 前回の同期で記録した commit（`head_commit`）から現在の HEAD までに変更のあった `.md` / `.csv` だけ再インデックス（記録が無い・clone に無いときはフルインデックス）。あわせて、以前に embedding を作れなかったチャンクを 1 回あたり 500 件まで埋める（`embedded_chunks` に含む）。同期処理は同時に 1 本だけ（ロック中は 409）。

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

vault の `.md` を含むディレクトリツリー。除外ディレクトリ（ドット始まり、`scripts`、`tmp`、`logs`、`config`、`templates`）は含めない。ファイルは `.md` と `.csv` のみ。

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
- `github_url` の `path` 部分は URL エンコード済み。branch はその利用者の `VaultConfig.branch`。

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
- 400: path が不正（`..`、絶対パス、`.md` / `.csv` 以外、除外ディレクトリ）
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

キーワード検索（第1段階は本文・タイトルの部分一致、スペース区切りは AND）。embedding があれば意味検索と混ぜる（RRF）。 ただし並びはキーワードに一致したチャンクが先で、意味検索だけで拾ったチャンクはその後ろ（それぞれの中では RRF の得点順）。キーワードの一致が `limit` に満たないときだけ意味検索だけの結果が埋める。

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
- **結果はチャンク単位**。同じ `path` が `heading` 違いで複数回現れうる（1 チャンク 1 件）。ノートごとの上限は、`.csv` はなし（ヒットした行チャンクがすべて別の結果）、`.md` は同じノートから 2 チャンクまで。`limit` は結果（チャンク）の件数の上限。frontend は `path` だけをキーにしないこと（同じ `path` + `heading` もありうるので、並び順を含めてキーにする）。 並びは、各ノートの 1 件目をスコア順に出し、次に各ノートの 2 件目、…と進める（round-robin）。1 つの台帳 CSV が多数の行で一致しても、それだけで上位を埋めない。
- キーワード側の並びは関連度順: 本文で全語に一致したチャンクの数 → タイトルが語に一致するか → `modified_at` の新しい順 → `path`。
- **日付の表記揺れ**: 日付らしい語（`2026-10-12` / `2026/10/12` / `2026年10月12日` / `10/12` / `10月12日`、ゼロ埋めの有無も含む）は、本文がどの表記でも一致する（前後が数字の位置には一致しない。年付きの語は年なしの月日表記にも一致する）。
- 空白を含まない 12 文字超のクエリ（自然文の質問）は、日付らしい部分があればそれだけを語として使う。

**CSV の扱い**: vault の `.csv`（台帳など）も `.md` と同じ安全規則でインデックス・閲覧の対象にする。`GET /notes/?path=…` では `body` = `content` = CSV の生テキスト、`frontmatter` は `{}`、`title` は拡張子を除いたファイル名、`backlinks` は常に空。ツリーと検索結果にも出る。検索チャンクは「ヘッダ行 + 連続するデータ行」で、`heading` はヘッダを 1 行目としたレコード番号の範囲（例 `rows 2-15`、1 行なら `row 7`）。したがって AI チャットの `sources` にも `.csv` のパスが入りうる。wikilink（`/resolve/`）の解決先は `.md` だけ。

## 4. クイックメモ（Inbox に新規追加）

### `POST /api/vault/capture/`

```json
{"title": "思いついたこと", "body": "本文（Markdown）"}
```

- `body` は 100,000 文字まで（超過は 422）。`title` は任意（**100 文字まで**。超えるとスキーマ検証で 422。サービス層でも 400 `title too long` で止める）。空なら `YYYY-MM-DD-HHMM-memo` を使う。ファイル名は UTF-8 で 200 バイトに切り詰める。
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

- 処理: ファイル作成 → `git add` → `git commit`（author はその利用者の `VaultConfig.git_author_name` / `git_author_email`、message `Add inbox note: <title>`）→ `git pull --rebase` → `git push`。
- commit できたノートはその場でキーワード検索の索引に入れる（embedding は次の sync で作る）。
- push に失敗したら commit は残したまま 502 `{"detail": "the note was committed locally but could not be pushed"}` を返す（次の sync / capture で再 push を試みる）。frontend はこの detail を「サーバーには保存済み・次の同期で送信」と表示し、二重保存を防ぐため入力欄を空にする。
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

`Content-Type: text/event-stream`。SSE の形式は次のとおり（`sources` → `tool` / `delta`（交互に何度でも）→ `sources` → `done`）:

```
data: {"sources": [{"path": "...", "title": "...", "heading": "## ...", "github_url": "..."}]}

data: {"delta": "まず台帳を探します。"}

data: {"tool": {"id": "toolu_01", "name": "search_vault", "status": "start", "label": "検索: 台帳"}}

data: {"tool": {"id": "toolu_01", "name": "search_vault", "status": "done", "label": "検索: 台帳", "detail": "5件"}}

data: {"tool": {"id": "toolu_02", "name": "read_note", "status": "start", "label": "読む: 40_Knowledge/ledger.csv"}}

data: {"tool": {"id": "toolu_02", "name": "read_note", "status": "done", "label": "読む: 40_Knowledge/ledger.csv", "detail": "120字中 1-120字"}}

data: {"delta": "\n\n"}

data: {"delta": "回答の断片"}

data: {"sources": [{"path": "...", "title": "...", "heading": "## ...", "github_url": "..."}, {"path": "40_Knowledge/ledger.csv", "title": "ledger", "heading": null, "github_url": "..."}]}

data: {"done": true, "message_id": 34}
```

**回答の組み立て（読み取り専用の tool use ループ）**

1. 質問文で 1 回検索し（最大 8 チャンク）、その本文を system prompt の「根拠ノート」に入れる（warm start）。vault に `.vault-web/concierge.md` があれば、その本文（frontmatter を除き 4,000 字まで）を「この vault の案内（利用者が書いたもの）」の節として根拠ノートの前に入れる。読むのはこの固定の 1 パスだけ（ドット始まりのディレクトリは他の API・ツールからは読めないまま。symlink は拒否）。無ければ節を出さない。中身は利用者のデータとして扱い、安全境界にはしない。
2. AI は次の 3 つのツールを必要なだけ呼べる。どれも利用者本人の `VaultService` を通るので、パスの規則（`..`・絶対パス・ドット始まり・除外ディレクトリの拒否）と利用者ごとの隔離はノート閲覧 API と同じ。
   - `search_vault(query, limit=8)` … §3 と同じハイブリッド検索（チャンク単位。同じ `path` が `heading` 違いで複数回返りうる）。`path` / `title` / `heading` / `snippet` / `score` だけを返す（本文は返さない）。`limit` は最大 20。
   - `read_note(path, offset=0)` … `.md` / `.csv` の本文（frontmatter を除く）を 8,000 字ずつ返す（`total_chars` / `offset` / `text` / `truncated`）。
   - `list_dir(path="")` … ディレクトリ直下のサブディレクトリと `.md` / `.csv` の名前（最大 200 件）。
3. 不正なパス・存在しないノートは例外にせず、エラーのツール結果（`is_error`）として AI に返す。
4. 上限: ツールを使えるのは 8 ラウンドまで。ツール出力の合計が 60,000 字に達したとき、またはラウンド（モデルの生成とそのツール実行）を終えた時点で経過が 150 秒以上のときはツールを打ち切り、ツールを禁止した最終ラウンド（`tool_choice: none`）で必ず回答させる。150 秒は実行中のラウンドを中断する時間制限ではないので、応答全体は 150 秒を超えうる。

**イベント**

- `sources` は 2 回流れる。1 回目は最初の検索の根拠（最大 8 件）。2 回目は `done` の直前で、1 回目 + AI が受け取った `search_vault` の結果 + `read_note` で読んだノート（`heading` は `null`）を `path` + `heading` で重複除去したもの（先に出た順、最大 30 件）。**2 回目が `ChatMessage.sources` に保存される**。frontend は届くたびに置き換える。
- `tool` はツール 1 回ごとに `status: "start"` と `status: "done"` の 2 回流れる。
  - `id` … Anthropic の tool_use id（start と done の対応付け用）
  - `name` … `search_vault` / `read_note` / `list_dir`
  - `label` … 日本語の 1 行（`検索: <query>` / `読む: <path>` / `一覧: <path または ルート>`）。start と done で同じ
  - `detail` … done のみ。`5件` / `8000字中 1-8000字` / `不正なパス` / `見つかりません` / `出力の上限に到達` など
- `delta` は返信テキストの断片。ツールの前後で文章が分かれるときは、前のラウンドの文章と次のラウンドの文章の間に `"\n\n"` を 1 回挟む（frontend は delta をそのまま連結する）。保存される本文は delta の連結。
- 失敗時は `data: {"error": "..."}` で終わる（汎用の文言のみ。内部情報は出さない）。このとき assistant 発言は保存しない。
- 回答本文には出典を `[[ノート名#見出し]]` の形で含めるよう system prompt で指示する（CSV は `[[ファイル名]]`。拡張子なし）。frontend は `[[…]]` を `/vault/note?path=` へのリンクに変換する（`resolve` API で解決）。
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

## 5b. 音声対話（ElevenLabs Agents）

AI コンシェルジュに**声で**質問し、声で答えを聞く。音声の送受信・音声認識・発話・割り込みは ElevenLabs の Agent（Conversational AI）と公式 JavaScript SDK（`@elevenlabs/client`、WebRTC）が担う。backend の責務は次の 2 つだけ。

1. **接続トークンの発行**（§5b-1）: API キーをブラウザに出さず、短命の会話トークンを Agent から取得して渡す
2. **検索ツールの Webhook**（§5b-2）: Agent の LLM が「vault を検索する」ツールを呼んだとき、そのユーザーの vault を §5 と同じハイブリッド検索で引いて返す

回答文は Agent 側の LLM が組み立てる（backend の Anthropic は使わない）。**Agent は読み取り専用**で、vault への書き込みツールは持たせない。

### 利用者の特定（マルチテナント）

Webhook には JWT が付かないので、**どのユーザーの vault を引くか**を別に決める必要がある。

- backend はトークン発行時に、そのユーザーに紐づく使い捨ての `vault_session`（推測不能なランダム文字列、既定 30 分で失効）を作る
- frontend は SDK の `dynamicVariables: { vault_session }` でそれを Agent に渡す
- Agent のツール定義で、Webhook の body `vault_session` を dynamic variable から埋める（LLM が値を作らない）
- Webhook は共有秘密ヘッダ `X-Vault-Tool-Secret`（ElevenLabs の workspace secret に登録した `VOICE_TOOL_SECRET`）で**呼び出し元が ElevenLabs であること**を確かめ、`vault_session` で**誰の vault か**を決める

### `POST /api/vault/voice/sessions/`（§5b-1）

音声対話を 1 回始めるための接続情報を返す。body なし。JWT 必須。

```json
{
  "conversation_token": "eyJ…",
  "vault_session": "Q3fK…",
  "expires_at": "2026-09-10T12:30:00Z",
  "agent_id": "agent_…"
}
```

- `conversation_token` は ElevenLabs `GET /v1/convai/conversation/token?agent_id=…` の `token`（WebRTC 用。ElevenLabs 側の有効期限に従い、発行後すぐ接続に使うこと）
- `vault_session` は §5b-2 の Webhook がユーザーを特定するための値。`expires_at` を過ぎると 404 になる
- frontend は `Conversation.startSession({ conversationToken, connectionType: 'webrtc', dynamicVariables: { vault_session } , …callbacks })` で接続する
- 409: vault 未設定（§7）
- 502: `{"detail": "voice session failed"}`（ElevenLabs がトークンを返さなかった）
- 503: `{"detail": "voice not configured"}`（`voice_enabled` が false）
- レート制限は `THROTTLE_VAULT_VOICE_RATE`（PROD 既定 `10/m`）。Agent の会話時間は分単位の課金なので、`VOICE_MAX_DURATION_SECONDS`（既定 300）を Agent 側の会話上限とし、利用者の無音が `VOICE_SILENCE_END_CALL_SECONDS`（既定 90）続いたら Agent 側で会話を終える
- **中断は接続を切る。** frontend の「中断」は `endSession()` で会話を終え（切っている間は課金されない）、画面の発言と通話時間だけ残す。「再開」は新しい会話を始め、`overrides.agent.firstMessage` で挨拶を省き、`sendContextualUpdate` で直前の発言（最大 8 件）を Agent に渡す。そのため Agent は `platform_settings.overrides` で `first_message` の上書きを許可しておく（`setup_voice_agent` が設定する）

### `GET /api/vault/voice/credits/`（§5b-3、残クレジット）

ElevenLabs のクレジット残高を返す。JWT 必須。body なし。**会話は分単位で消費する**（2026-09-10 実測で約 730 クレジット/分）ので、利用者が試す前と後に残高を見られるようにする。

```json
{
  "tier": "starter",
  "used": 10150,
  "limit": 30000,
  "remaining": 19850,
  "resets_at": "2026-10-10T19:23:58Z"
}
```

- 値は **サーバの API キー（`ELEVENLABS_API_KEY`）の残高**。マルチテナントでも全利用者に同じ値が出る（運用者の枠を共有しているため）。個人情報ではないので全ログインユーザーに返してよい
- ElevenLabs の `GET /v1/user/subscription` をその場で読む（`character_count` = 使用量、`character_limit` = 上限、`next_character_count_reset_unix` = リセット）。キャッシュしない。利用者は会話の直後に「今ので何クレジット減ったか」を見たいので、古い値を返さない
- vault 未設定でも返す（409 にしない。読み上げ・音声対話の枠は vault と無関係）
- 502: `{"detail": "credits unavailable"}`（ElevenLabs が返さなかった）
- 503: `{"detail": "speech not configured"}`（`ELEVENLABS_API_KEY` 未設定。§5 の読み上げと同じ detail）
- レート制限は `THROTTLE_VAULT_CREDITS_RATE`（PROD 既定 `30/m`）
- frontend（`/voice`）は、ページを開いたときと**会話が終わった 3 秒後**に読み、「残り N / M（リセット M/D）」を出す。両方の値があれば「この会話で −N」も出す

### `POST /api/vault/voice/tools/search/`（§5b-2、ElevenLabs からの Webhook）

**JWT 認証なし。** ElevenLabs の Agent が呼ぶ。frontend は使わない。

リクエスト:

```
X-Vault-Tool-Secret: <VOICE_TOOL_SECRET>
Content-Type: application/json

{"query": "先週の打合せで決めたこと", "vault_session": "Q3fK…"}
```

レスポンス 200:

```json
{
  "results": [
    {"note": "2026-09-03 打合せ", "heading": "決定事項", "excerpt": "……（最大 400 文字）", "path": "00_Inbox/Meetings/2026-09-03.md"},
    …
  ],
  "count": 3
}
```

- 検索は §5 の `retrieve_sources`（ハイブリッド検索）と同じ。件数は `VOICE_TOOL_RESULT_LIMIT`（既定 5）、`excerpt` はチャンク本文を `VOICE_TOOL_EXCERPT_CHARS`（既定 400）で文末切り。読み上げ前提なので Markdown 記号は §5 の読み上げと同じ要領で落とす（`speech_text` を再利用してよい）
- `heading` は Markdown の `#` を外した見出しテキスト（無ければ `null`）
- 一致が無ければ `{"results": [], "count": 0}`（200）
- 401: `{"detail": "invalid tool secret"}`（ヘッダ無し・不一致。比較は定数時間）
- 404: `{"detail": "voice session not found"}`（未知・失効・削除済みの `vault_session`）
- 409: vault 未設定（セッション発行後に設定を消した場合）
- 422: body 不正（ninja の既定）

### Agent とツールの作成（`manage.py setup_voice_agent`）

Agent・ツール・secret は管理画面で手作りせず、コマンドで作る（再現できる形にする）。

```bash
python manage.py setup_voice_agent --tool-url https://<backend の公開 URL>/api/vault/voice/tools/search/
```

- workspace secret `vault-web-tool-secret`（値は `VOICE_TOOL_SECRET`）、webhook ツール `search_vault`、Agent `vault-web concierge` を**名前で探して無ければ作り、あれば更新**する（何度実行しても同じ状態になる）
- Agent は `platform_settings.auth.enable_auth = true`（トークン無しでは接続できない）、言語 `ja`、声 `ELEVENLABS_VOICE_ID`、TTS モデル `eleven_flash_v2_5`、LLM `VOICE_AGENT_LLM`（既定 `gemini-2.5-flash`）、会話上限 `VOICE_MAX_DURATION_SECONDS`
- system prompt は `core/ai_prompts/templates/vault/voice_agent_system.txt`。「vault に関する質問には必ず `search_vault` を呼んでから答える」「声で聞いて分かる長さ（2〜3 文）で答える」「出典のノート名を口頭で添える」「コードや URL は読まない」
- 新規作成したときは `ELEVENLABS_AGENT_ID=agent_…` を表示するので `.env` に書く（キーや secret の値は表示しない）

## 6. frontend の画面と API の対応

| 画面 | 用途 | 使う API |
|---|---|---|
| `/capture` | クイックメモ（ログイン後の初期画面） | `POST capture/` |
| `/vault` | ツリー表示。ファイルをクリックで右（モバイルは下）に本文、GitHub で開くリンク | `GET tree/`, `GET notes/` |
| `/vault/note?path=…` | ノート単体表示（検索結果・チャット出典からの遷移先） | `GET notes/`, `GET resolve/` |
| `/search` | キーワード検索 | `GET search/` |
| `/chat` と `/chat/[id]` | AI コンシェルジュ | `chat/threads/*` |
| `/voice` | 音声対話（話す / 止める、会話の文字表示） | `POST voice/sessions/` + ElevenLabs SDK（WebRTC） |
| `/settings/account` | 既存（アカウント・MFA） | 既存 |

ナビ: 保存 / ノート / 検索 / AI相談 / 音声（`nav.capture` / `nav.vault` / `nav.search` / `nav.chat` / `nav.voice`）。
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

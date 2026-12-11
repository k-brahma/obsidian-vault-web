# obsidian-vault-web Guide

Git リポジトリに置いた Obsidian vault を、PC がなくてもスマホ・iPad のブラウザから使うための Web アプリ。マルチテナントで、利用者ごとに vault の接続設定・clone・索引が分かれる（公開登録はなく、利用者はサーバ側で作る）。
ツリー閲覧 → キーワード検索 → `00_Inbox/` へのクイックメモ（commit・push）→ vault を根拠にした AI 相談（RAG、SSE ストリーミング）を提供する。

**このリポジトリのコード・ドキュメント・commit メッセージに、vault の中身（人名・案件名・ノート本文）を書かないこと。**
vault の内容はサーバ上の clone と DB のインデックスにのみ存在させる（公開リポジトリのため）。

## 設計の要点

- **Markdown の正本は GitHub リポジトリ**。サーバは `git clone` を持ち、DB には検索インデックス（パス・タイトル・frontmatter・チャンク・embedding）だけを置く。アプリをやめても vault はそのまま残る。
- **公開登録は無効**（`POST /api/auth/register` は常に 403、Google OAuth も未登録なら 403）。ユーザーは `createsuperuser` で作る。
- **マルチテナント**。vault の接続設定・clone・索引・チャットはすべてユーザー単位に分かれる（`vault.VaultConfig`）。他ユーザーのデータは存在しないものとして扱う。
- **Web からの書き込みは新規ファイル追加のみ**（`00_Inbox/YYYY-MM-DD-<title>.md`）。既存ノートは編集しない（PC 側の未 push 変更と競合させない）。既存ノートを直したいときは GitHub の該当ページへ飛ぶ。
- **AI は読み取り専用**。vault への書き込みツールは持たせない。会話履歴は DB に置き、vault には書かない。
- **MCP は後回し**。`vault/services.py` の `VaultService` を先に作り、必要になったら MCP で被せる。
- GitHub 認証は対象リポジトリ限定の **Deploy Key（write）**。鍵は画面（`/settings/vault`）で生成し、秘密鍵は `FIELD_ENCRYPTION_KEY` で暗号化して DB に置く（API からは公開鍵と fingerprint しか返さない）。開発中は専用 branch、本番は `main` を使う（`VaultConfig.branch`）。

API の取り決めは **`API_CONTRACT.md`** が正本。backend / frontend を別々に作るときはそちらを先に更新する。

## CRITICAL ENVIRONMENT RULES - 必ず守れ！

### 1. 会話開始時の義務
**必ず最初に.envファイルを確認し、以下のフォーマットで明示的に宣言すること:**

**環境確認の手順:**
1. 「.envを確認します」と明示的に発言
2. **このリポジトリの `vault-web-core/.env` を読み取る**
3. **重要**: .envファイルが見つからない場合:
   - 「.envが見つからない」と表示
   - **作業を中止し、ユーザーに報告**
   - 勝手に環境を推測しない
4. ENV値を確認して以下のように宣言（`dev/DEV` は開発、`prod/PROD` は本番として扱う）:

**本番環境の場合:**
```
.envを確認します
確認しました。値がPRODなので、ここは本番環境ですね
**ここは本番環境（ENV=PROD）だと理解しています。**
```

**開発環境の場合:**
```
.envを確認します
確認しました。値がDEV（またはdev）なので、ここは開発環境ですね
**ここは開発環境（ENV=DEV）だと理解しています。**
```

### 2. コマンド実行時の義務
**すべてのDockerコマンド実行前に環境を再確認し、以下のように明示すること:**
- 本番環境: 「本番環境なので docker compose を使用します」
- 開発環境: 「開発環境なので docker compose -f docker-compose.dev.yml を使用します」

**`docker-compose.local-ports.yml` が存在する場合は、常に `dev.yml` と重ねて使うこと。**
ポート競合の有無を自分で判断せず、local-ports がある限り必ず付与する。
- `docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml ...`

このマシンでは複数PJが同時に起動するため、local-ports なしだとポートが衝突する。
`npm run dev -- --host ... --port ...` で host 側に仮サーバを立てるのは禁止。

### 3. 環境の識別方法
1. **必ず.envファイルを確認**: `ENV` の値が `PROD/prod` か `DEV/dev` かを確認する
2. **本番環境 (ENV=PROD)**:
   - コマンド: `docker compose` (※-fフラグなし)。共有 nginx-proxy の背後で動かすときは `-f docker-compose.yml -f docker-compose.proxy.yml`
   - Email: AWS SES使用 (anymail backend)
   - Debug: False

3. **開発環境 (ENV=DEV)**:
   - コマンド: `docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml`
   - Email: コンソール出力 (console backend)
   - Debug: True

この規則は必ず守ること。

## Ports (local-ports stack)

`docker-compose.local-ports.yml`（.gitignore 対象。同じマシンで複数プロジェクトを動かすときのポート振替）の割当例は **19xxx 帯**:

| Service | Host port |
|---|---|
| frontend | 19173 |
| backend | 19800 |
| postgres | 19432 |
| redis | 19379 |

- Swagger UI: http://localhost:19800/api/docs
- Frontend: http://localhost:19173

## CRITICAL DATA PROTECTION RULE

**NEVER USE THE -v FLAG WITH docker compose down**

The -v flag permanently deletes ALL volumes including:
- PostgreSQL database (all tables, users, data)
- vault の clone（`vault_repo_dev` / `vault_repo`）
- Redis data
- Node modules

This action is IRREVERSIBLE. There is no undo.

If you encounter database errors, investigate the actual cause first.
Do NOT assume volume deletion is the solution.

## Docker Prune Rule

**本番環境では `docker system prune` に `--volumes` オプションを付けないこと。**

```bash
# 正しい（ボリュームを保持）
docker system prune -af

# 禁止（未使用ボリュームも削除される）
docker system prune -af --volumes
```

## Git Safety Rule

**ユーザーの明示的な許可がない限り、`git checkout -- ...` を実行してはいけない。**

これは未コミット変更を破壊しうる操作として扱うこと。
「自分が増やした差分を戻すつもりだった」は理由にならない。

同様に、未コミット変更を消しうる git 操作は、対象が完全に自分の変更だけだと確信していても独断で実行しないこと。
差分整理や巻き戻しが必要な場合は、先に状況を報告し、ユーザーの明示的な許可を得ること。

**`git add` / `git commit` / `git push` は、ユーザーが明示的に依頼したときだけ実行すること。**

`go ahead` や `implement` のような実装着手の指示は、コード変更と検証の許可を意味するだけであり、commit/push の許可を含まない。

**vault リポジトリへの push は、アプリの `VaultService` 経由で、その利用者の `VaultConfig.branch` にだけ行う。** 開発中に vault の `main` へ push しない。

## Nginx Restart Rule (Production)

**本番環境で `backend` または `frontend` コンテナを再起動・リビルドした場合は、必ず `nginx` も再起動すること。**
（共有 nginx-proxy 構成のときは `nginx-proxy` を再起動する。）

Nginxは起動時にupstreamのホスト名をIPアドレスに解決してキャッシュする。
backend/frontendを再起動するとコンテナのIPが変わるが、nginxは古いIPを参照し続けて502エラーになる。

```bash
docker compose restart nginx
```

## Frontend Restart Rule

**ローカル開発環境（ENV=DEV）で `frontend-sveltekit/` を更新した場合のみ、`frontend` コンテナを再起動すること。**

これは任意ではない。frontend を更新したのに再起動していない状態で、作業完了扱いにしてはいけない。

必須手順:
1. `frontend-sveltekit/` 配下を変更する
2. `frontend` コンテナを再起動する
3. 再起動が完了したことを確認してから報告する

```bash
cd vault-web-core
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml restart frontend
```

不要なケース:
- backend のみ変更したとき
- ドキュメントのみ変更したとき

## Playwright Execution Rule

Playwright を実行する前に、必ず `PLAYWRIGHT_POLICY.md` と `vault-web-core/frontend-sveltekit/PLAYWRIGHT_PROJECT.md` を読むこと。

- Playwright の標準実行場所はホストではなく `frontend` コンテナ内とする
- ホストで `npx playwright test` を直接実行してはならない
- 実行は repo ルートの `scripts/playwright.sh` を使うこと
- `docker-compose.local-ports.yml` が存在する環境では、Playwright 実行時も必ず `-f docker-compose.local-ports.yml` を付けること

```bash
./scripts/playwright.sh tests/e2e/<spec>.spec.js
./scripts/playwright.sh tests/e2e/<spec>.spec.js -g "test name"
```

## Docker Commands
This project uses `docker compose` (not `docker-compose`):

### For PRODUCTION:
```bash
docker compose up -d
docker compose down

# IMPORTANT: After code changes, you MUST rebuild the container!
# NEVER use 'restart' - it does NOT apply code changes!
docker compose build frontend && docker compose up -d frontend
docker compose build backend && docker compose up -d backend

docker compose logs -f backend
```

### For DEVELOPMENT (local environment):
```bash
# Start all services with local non-default ports（このマシンでは常にこれ）
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml up -d

# Stop
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml down

# Restart specific service
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml restart frontend

# View logs
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml logs -f backend
```

## Project Structure
```
vault-web/
├── CLAUDE.md                        # Claude Code instructions (points here)
├── AGENTS.md                        # OpenAI Codex instructions (points here)
├── PROJECT.md                       # This file - shared project guide
├── API_CONTRACT.md                  # backend / frontend の API 取り決め（正本）
├── PLAYWRIGHT_POLICY.md             # Playwright E2E 共通方針
├── scripts/playwright.sh
├── vault-web-core/
│   ├── .env / .env.example
│   ├── docker-compose{.yml,.dev.yml,.local-ports.yml,.proxy.yml}
│   ├── nginx.{dev,prod}.conf
│   ├── backend/
│   │   ├── CODING_POLICY.md         # バックエンド規約
│   │   ├── PYTEST.md                # pytest 運用ガイド
│   │   ├── accounts/                # 認証（email+検証 / Google OAuth / MFA / JWT / 削除フロー）
│   │   ├── vault/                   # vault 本体（下記 Domain Model）
│   │   └── core/                    # settings / urls / celery / ai_prompts
│   └── frontend-sveltekit/
│       ├── CODING_POLICY.md
│       ├── PLAYWRIGHT_PROJECT.md
│       └── src/routes/{login,capture,vault,search,chat,settings,...}
```

## Domain Model (vault app)

- `VaultConfig` — 1 ユーザー分の vault 接続設定（`repo_url`、`branch`、commit author、`inbox_dir`、`index_exclude_dirs`、Deploy Key）。**設定の正本はここで、`.env` ではない。** clone は `<VAULT_DATA_DIR>/<user.id>/repo`、鍵は `.../ssh/`、ロックは `<VAULT_DATA_DIR>/.locks/<user.id>.lock`。
- `VaultService`（`vault/services.py`）— `VaultConfig` を 1 つ受け取り、git 操作（clone / fetch / pull / commit / push、`GIT_SSH_COMMAND` で Deploy Key を使う）、パス検証、ノート読み出し、Inbox への新規ファイル追加を行う。**API・indexer・管理コマンドはすべてこれを経由する。**
- `Note` — インデックスされたノート 1 件。`user` FK、`path`（`(user, path)` で一意）、`title`、`frontmatter`（JSON）、`body`、`content_hash`、`size`、`modified_at`、`wikilinks`（JSON の配列）
- `NoteChunk` — 見出し単位のチャンク。`note` FK、`ordinal`、`heading`、`content`、`embedding`（pgvector、1536 次元。embedding 未生成なら NULL）
- `SyncState` — ユーザーごとに 1 行。`head_commit`、`last_synced_at`、`last_indexed_at`
- `ChatThread` / `ChatMessage` — AI 相談スレッド（ユーザー単位で複数）。`ChatMessage.sources` に根拠ノートを JSON で持つ
- `VoiceSession` — 音声対話の使い捨てトークン（`user`、`token`、`expires_at`）。API キーも JWT も持たない ElevenLabs からの Webhook を「誰の vault か」に結びつける唯一の手段

### 削除と排他の規則

- `VaultConfig` とユーザーの削除は **API（`DELETE /api/vault/config/`）かアカウント purge 経由**で行う。ORM や Django shell から直接 `delete()` すると、作業領域の退避失敗が握りつぶされて平文の Deploy Key が残りうる。
- 作業領域の破壊的削除は `<VAULT_DATA_DIR>/.trash/` へ退避してから commit 後に消す。ロールバックされた場合は `.trash` に残る（`vault_trash_sweep` が回収）。
- `ATOMIC_REQUESTS` は使わない（起動時に `ImproperlyConfigured` で拒否）。有効にすると `on_commit` の実削除がユーザーロック解放後に遅れ、排他が崩れる。

### パスの安全規則（`VaultService` で必ず検査する）

- 相対パスのみ。`..`、絶対パス、`\`、symlink を拒否
- 読み出し・インデックスは `.md` と `.csv` のみ（書き込みは `.md` の新規追加だけ）。`.git/`、ドット始まりディレクトリ、`VaultConfig.index_exclude_dirs` は対象外
- 書き込みは `VaultConfig.inbox_dir`（既定 `00_Inbox`）配下の**新規ファイルのみ**。既存ファイルの上書き・削除はしない
- 設定値そのものも検証する（`vault/validators.py`）。`repo_url` は `VAULT_ALLOWED_GIT_HOSTS` のホストへの SSH（ユーザーは `git`、IP・ポート指定不可）のみ、`branch` は `git check-ref-format --branch` に通る名前のみ、`inbox_dir` はパスの安全規則に従う相対パスのみ
- Inbox への書き込みは、途中のディレクトリが symlink でないことを 1 段ずつ確認し、`O_CREAT|O_EXCL|O_NOFOLLOW` で作る（リポジトリ側に仕込まれた symlink で他テナントの領域へ書けないようにする）
- 利用者を消すと `VaultConfig` の `pre_delete`（`vault/signals.py`）が `transaction.on_commit` で `<VAULT_DATA_DIR>/<user.id>/` を消す。volume に平文の Deploy Key を残さない（ロールバックされた削除では消さない）
- 排他ロックは `<VAULT_DATA_DIR>/.locks/<user.id>.lock`。作業領域の**外**に置くのは、設定削除で保持中のロックファイルごと消えると排他が破れるため（`flock` は inode に紐づく）
- 破壊的な削除（設定削除・アカウント削除・repo 変更時の reset）は、まず `<VAULT_DATA_DIR>/.trash/<user.id>-*` へ `os.rename` で退避し、実削除は `transaction.on_commit` で行う。DB がロールバックしたときにノートだけ失わないため。取り残しは同期のたびと `manage.py vault_trash_sweep` で回収する
- 保存済みの `repo_url` は git に渡す直前にもう一度 allowlist を確認する（設定を締めた後に古い値が使われないように）
- **今後の課題**: `known_hosts` は `StrictHostKeyChecking=accept-new`（初回接続を信頼する TOFU）。allowlist ホストの公開鍵を同梱して `StrictHostKeyChecking=yes` にするのが望ましい

### 同期とインデックス

- `POST /api/vault/sync/`: `git fetch` → `pull --ff-only` → 前回の同期で記録した `SyncState.head_commit` からの差分のうち、`content_hash` が変わった `.md` / `.csv` だけ再チャンク・再 embedding。消えたファイルは `Note` を削除。同時実行は 1 本（ロック）
- embedding が欠けたチャンク（API 障害・キー未設定・`--no-embed`）は、同期のたびに 500 件まで、フルインデックスでは全件を埋め直す
- クイックメモは commit 後すぐにキーワード検索の索引へ入れる（embedding は次の同期で作る）
- 初回のフルインデックスは管理コマンド `python manage.py reindex_vault --user <email>`（`--no-embed` で embedding をスキップ）
- embedding は OpenAI `text-embedding-3-small`。`OPENAI_API_KEY` が空なら embedding を作らず、検索はキーワードのみで動く
- 検索はキーワード（本文・タイトルの AND 部分一致、関連度順、日付は表記揺れを吸収）と意味検索（cosine）をチャンク単位の RRF で融合。結果はチャンク単位で、CSV はヒットした行チャンクをすべて、Markdown は 1 ノート 2 チャンクまで返す（API_CONTRACT §3）
- AI コンシェルジュは vault の `.vault-web/concierge.md`（任意）を system prompt に入れる（4,000 字まで。この固定パスだけを `VaultService.read_concierge_guide` で読む）

### AI 機能

| 機能 | エンドポイント | 備考 |
|---|---|---|
| AI 相談（RAG） | `POST /api/vault/chat/threads/{id}/messages/` | SSE。最初の検索結果を手がかりに、AI が読み取り専用ツール（`search_vault` / `read_note` / `list_dir`）で必要なだけ調べてから答える（ツールは 8 ラウンドまで。ツール出力が計 6 万字に達するか、ラウンドの終わりに経過が 150 秒を超えていたら、次はツールなしの最終回答にする。実行中のラウンドは途中で止めないので、応答全体は 150 秒を超えうる）。イベントは `sources` → `tool` / `delta` → `sources`（AI が見た根拠をまとめたもの。これを保存）→ `done`（API_CONTRACT §5）。読むだけ（副作用なし） |
| 読み上げ（TTS） | `POST /api/vault/chat/threads/{id}/messages/{message_id}/speech/` | ElevenLabs。発言ごとに 1 回だけ合成し `ChatMessage.audio`（非公開ストレージ）に保存、以後はそれを返す。`ELEVENLABS_API_KEY` が空なら無効 |
| 残クレジット | `GET /api/vault/voice/credits/` | ElevenLabs の `GET /v1/user/subscription` をその場で読み、`tier` / `used` / `limit` / `remaining` / `resets_at` を返す。**キャッシュしない**（会話直後に「今ので何クレジット減ったか」を見るため、古い値を返さない）。値はサーバの `ELEVENLABS_API_KEY` の枠なので全利用者に同じ。vault 未設定でも返す。レート制限は `THROTTLE_VAULT_CREDITS_RATE`（PROD 既定 `30/m`） |
| 音声対話 | `POST /api/vault/voice/sessions/` + `POST /api/vault/voice/tools/search/` | ElevenLabs Agents（Conversational AI）。音声認識・回答生成・発話は Agent 側。backend は接続トークンの発行と、Agent の検索ツールの Webhook だけを担う。3 つの設定（`ELEVENLABS_API_KEY` / `ELEVENLABS_AGENT_ID` / `VOICE_TOOL_SECRET`）がそろって有効。会話は分単位の課金なので、「中断」は接続を切り、利用者の無音が `VOICE_SILENCE_END_CALL_SECONDS` 秒続いたら Agent 側で会話を終える（API_CONTRACT §5b） |

system prompt は `core/ai_prompts/templates/vault/concierge_system.txt`。根拠ノートを `[[ノート名#見出し]]` で示すよう指示する。

音声対話（`vault/voice_service.py`）の backend の責務は 2 つだけ。(1) API キーをブラウザに出さないための会話トークン取得、(2) Agent が「vault を検索する」ツールを呼んだときの Webhook。Webhook には JWT が付かないので、共有秘密ヘッダ `X-Vault-Tool-Secret` で**呼び出し元が ElevenLabs であること**を、使い捨ての `vault_session`（`vault.VoiceSession`、既定 30 分で失効）で**誰の vault か**を決める。検索は AI 相談と同じハイブリッド検索で、結果は `speech_text` で読み上げ向けに整える。Agent・検索ツール・workspace secret は `manage.py setup_voice_agent` で作る（system prompt は `core/ai_prompts/templates/vault/voice_agent_system.txt`）。ElevenLabs の workspace 管理 API は `vault/elevenlabs_admin.py` に閉じている。

読み上げ（`vault/speech_service.py`）は Markdown を平文にしてから ElevenLabs に渡す（wikilink はノート名だけ、コードブロックは読まない、記号は除去、`ELEVENLABS_MAX_CHARS` で文末切り）。声は `ELEVENLABS_VOICE_ID`（既定は無料プランでも使える premade の "Jessica"。日本語ネイティブのライブラリ音声 "Aya" などは有料プランが要る）で、言語はモデル（`ELEVENLABS_MODEL_ID`、既定 `eleven_v3`）が担う。音声ファイルは `STORAGES['vault_audio']`（`vault/storage.py`、既定 `MEDIA_ROOT/private/`）に置き、URL では配信しない（DEBUG の media 配信からも除外、`core/urls.py`）。本番で R2 / S3 に置くときはこのエイリアスの BACKEND を差し替える。

### 画面構成

- `/capture` — クイックメモ（ログイン後の初期画面）。タイトル + 本文 → `00_Inbox/` に新規ファイルを commit・push
- `/vault` — ツリー表示。ファイルをクリックで本文を表示、「GitHub で開く」リンク（`?plain=1`）
- `/vault/note?path=…` — ノート単体表示（検索結果・AI 出典からの遷移先）
- `/search` — キーワード検索
- `/chat`, `/chat/[id]` — AI コンシェルジュ（スレッド一覧・会話）
- `/voice` — 音声対話（話す / 止める、会話の文字表示）。ElevenLabs の JavaScript SDK（WebRTC）で接続する。`status` の `voice_enabled` が `false` なら「未設定」の案内だけ出す
- `/settings/account` — アカウント・MFA（既存）
- `/settings/vault` — vault の接続設定（リポジトリ URL・branch・Deploy Key の生成と接続テスト）

## Vault Setup

vault の接続設定は `.env` ではなく **画面（`/settings/vault`）** で行う。ユーザーごとに独立している。

1. ユーザーを作る（登録画面はない）:

```bash
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml exec backend \
  python manage.py createsuperuser
```

2. ログインして `/settings/vault` を開き、「Deploy Key を生成」する
3. 表示された公開鍵を vault リポジトリ → Settings → Deploy keys に **Allow write access** で登録する
4. リポジトリ URL（SSH 形式）と branch を保存し、「接続テスト」が `connected` になることを確認する
5. 初回だけフルインデックスを作る（画面の「同期」でもよい）:

```bash
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml exec backend \
  python manage.py reindex_vault --user you@example.com
```

### `.env` + `secrets/` 時代からの移行

```bash
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml exec backend \
  python manage.py vault_config_import \
    --user you@example.com \
    --repo-url git@github.com:your-name/your-vault.git \
    --branch main \
    --deploy-key-file /run/secrets/vault_deploy_key \
    --adopt-clone /vault-data/repo
```

`--adopt-clone` が既存の作業ツリーをそのユーザーのディレクトリへ移すので、再インデックスと再 embedding は要らない。
成功したら compose から `secrets/vault_deploy_key` の mount を外して backend を作り直す。

## API Documentation
Once Django is running, access the Swagger UI at:
- http://localhost:19800/api/docs （local-ports 起動時）

## Key Features
1. **Authentication**: Email/password + MFA (TOTP)。公開登録なし。Google OAuth は設定すれば使える（未登録は 403）
2. **Vault browser**: ツリー表示・ノート閲覧・GitHub へのリンク
3. **Search**: キーワード + 意味検索（pgvector）
4. **Quick capture**: `00_Inbox/` へ新規ファイルを commit・push
5. **AI concierge**: vault を根拠にした相談チャット（Anthropic API、SSE ストリーミング）

## Development Commands
```bash
# Run Django migrations
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml exec backend python manage.py migrate

# Django shell
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml exec backend python manage.py shell
```

## Environment Variables
`vault-web-core/.env` に置く（`.env.example` 参照）。最低限:
```
ENV=DEV
ANTHROPIC_API_KEY=...         # 回答生成
OPENAI_API_KEY=...            # embedding（空ならキーワード検索のみ）
ELEVENLABS_API_KEY=...        # AI コンシェルジュの読み上げ（空なら読み上げボタンを出さない）
FIELD_ENCRYPTION_KEY=...      # Fernet key（MFA secret と Deploy Key の暗号化）
```

読み上げの任意設定: `ELEVENLABS_VOICE_ID`（既定 `cgSgspJ2msm6clMCkdW9` = premade "Jessica"。**無料プランでも使え、ElevenLabs 側で日本語が検証済み**。ほかに George / Alice も日本語対応）、`ELEVENLABS_MODEL_ID`（既定 `eleven_v3`）、`ELEVENLABS_AGENT_TTS_MODEL`（既定 `eleven_v3_conversational`）、`ELEVENLABS_MAX_CHARS`（既定 2000）。

**モデルは読み上げと音声対話で別の値が要る。** Agent が受け付けるのは turbo / flash / multilingual / `eleven_v3_conversational` で、素の `eleven_v3` は入らない。逆に読み上げ（1 回で合成する用途）では `eleven_v3` が使える。

**日本語では読み違いがモデルで決まる**（2026-09-11 実測）。同じ声・同じ原稿で書き起こしと突き合わせた一致率は、`eleven_v3` 系が 100%、`eleven_turbo_v2_5` が 99.0%、`eleven_flash_v2_5` が 98.5%、`eleven_multilingual_v2` が 95.2%（「応答」を "えいたい"、「通話」を "どうが" と読む）。検証の詳細は `D:\projects\experimentals\elevenlabs`（public: k-brahma/elevenlabs-experimental）。

### 音声対話（`/voice`）の設定

音声対話は次の 3 つがそろって初めて有効になる（1 つでも空なら `status` の `voice_enabled` が `false`）。

- `ELEVENLABS_API_KEY` — 読み上げと共通
- `ELEVENLABS_AGENT_ID` — `setup_voice_agent` が作った Agent の id（`agent_…`）
- `VOICE_TOOL_SECRET` — Webhook の共有秘密。`python -c "import secrets; print(secrets.token_urlsafe(32))"` で作る

**課金の目安（2026-09-10 実測）**: 会話は分単位でクレジットを消費し、**約 730 クレジット/分**だった（質問 1 往復で 400〜700）。無料プランは 10,000 クレジット/月なので実質 13 分ほどで尽きる。放置対策として `VOICE_MAX_DURATION_SECONDS`（会話全体の上限）と `VOICE_SILENCE_END_CALL_SECONDS`（無音での自動終了）を必ず入れておく。frontend の「中断」も接続を切る実装にしてある（切っている間は課金されない）。

任意設定: `VOICE_SESSION_TTL_MINUTES`（既定 30）、`VOICE_TOOL_RESULT_LIMIT`（既定 5）、`VOICE_TOOL_EXCERPT_CHARS`（既定 400）、`VOICE_AGENT_LLM`（既定 `gemini-2.5-flash`）、`VOICE_MAX_DURATION_SECONDS`（既定 300。会話は分単位の課金なので必ず上限を置く）、`VOICE_TURN_TIMEOUT_SECONDS`（既定 300。黙っていても Agent が呼びかけない間隔）、`VOICE_SILENCE_END_CALL_SECONDS`（既定 90。無音が続いたら会話を終える）、`VOICE_AGENT_MAX_TOKENS`（既定 1500。思考トークンもこの枠を使う）、`VOICE_AGENT_THINKING_BUDGET`（既定 0 = Gemini の思考なし。考えさせると返答が途中で切れる）、`THROTTLE_VAULT_VOICE_RATE`（PROD 既定 `10/m`）、`THROTTLE_VAULT_CREDITS_RATE`（残クレジット参照。PROD 既定 `30/m`）。

Agent・検索ツール・workspace secret はコマンドで作る（名前で探して無ければ作り、あれば更新するので何度実行してもよい）:

```bash
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml exec backend \
  python manage.py setup_voice_agent --tool-url https://<公開 URL>/api/vault/voice/tools/search/
```

**声やモデルだけを変えたいときは `--tool-url` を省略できる**（登録済みの URL をそのまま使う。トンネルが切れていても Agent の設定だけ更新できる）。新規に作るときは必須で、`--tool-url` は **ElevenLabs がインターネットから到達できる URL** でなければならない。ローカルでは別ターミナルで `cloudflared tunnel --url http://localhost:19800 --http-host-header localhost` を起動して一時 URL（`https://xxxx.trycloudflare.com`）を作り、その URL に `/api/vault/voice/tools/search/` を付けて渡す。`--http-host-header localhost` は必須（無いと backend の `ALLOWED_HOSTS` で 400 になる）。トンネルの URL は起動のたびに変わるので、起動し直したら `setup_voice_agent` も再実行してツールの URL を更新する。新規作成時は `ELEVENLABS_AGENT_ID=agent_…` が表示されるので `.env` に書いて backend を作り直す（キーや secret の値は表示されない）。

vault の接続情報（リポジトリ URL・branch・commit author・Deploy Key）は `.env` に**書かない**。
画面で設定して DB（`vault.VaultConfig`）に入る。サーバ側の vault 関連設定は次のものだけ:

- `VAULT_DATA_DIR` — clone・鍵・ロックを置く親ディレクトリ（compose が `/vault-data` を渡す）
- `VAULT_ALLOWED_GIT_HOSTS` — clone を許可する git ホスト（既定 `github.com,gitlab.com,bitbucket.org,codeberg.org`）。自前の git ホストを使うときだけ足す
- `VAULT_ALLOW_LOCAL_REPOS` — ローカルパスの clone 元を許すか（既定 `False`）。テスト専用の逃げ道で、**本番では有効化しない**
- `THROTTLE_VAULT_CONFIG_RATE` / `THROTTLE_VAULT_SYNC_RATE` / `THROTTLE_VAULT_CAPTURE_RATE` / `THROTTLE_VAULT_CHAT_RATE` / `THROTTLE_VAULT_SPEECH_RATE` / `THROTTLE_VAULT_VOICE_RATE` / `THROTTLE_VAULT_CREDITS_RATE` — 鍵生成・接続テスト / 同期 / クイックメモ / チャット送信 / 読み上げ / 音声対話の開始 / 残クレジット参照のレート制限（PROD 既定 `10/m` / `6/m` / `10/m` / `20/m` / `20/m` / `10/m` / `30/m`、それ以外は無効）

## Frontend Coding Rules
- frontend を変更する前に `vault-web-core/frontend-sveltekit/CODING_POLICY.md` を確認すること。
- API 呼び出し、認証 Cookie、CSRF、OAuth の実装詳細を route / component に散らさず、`CODING_POLICY.md` の責務分離ルールに従うこと。

## Backend Coding Rules
- backend を変更する前に `vault-web-core/backend/CODING_POLICY.md` を確認すること。
- import は module level に置くことを原則とし、関数内 import は明確な技術的理由がある場合に限る。
- backend を変更したら、少なくとも `ruff check .` と `python manage.py check` を通すこと。
- backend の機能追加や分岐変更を行った場合は、関連する pytest も実行すること。

### Pytest Reference Order
pytest / backend テストを触る場合は、作業前に以下を確認すること:
1. `PROJECT.md` の Testing
2. `vault-web-core/backend/CODING_POLICY.md`
3. `vault-web-core/backend/PYTEST.md`
4. `vault-web-core/backend/pytest.ini`
5. 対象アプリ配下の既存テストファイル

### Playwright Reference Order
Playwright / E2E を触る場合は、作業前に以下をこの順で確認すること:
1. ルートの `PLAYWRIGHT_POLICY.md`
2. `vault-web-core/frontend-sveltekit/PLAYWRIGHT_PROJECT.md`
3. `vault-web-core/frontend-sveltekit/tests/TESTING_GUIDE.md` （存在する場合）

### Test File Placement
テストファイルは対応するソースファイルのパス構造に合わせて配置する:
- `vault/tests/test_api.py` — 既存ファイルにテストを追加
- `vault/tests/test_api/test_chat.py` — ファイルが大きくなったらサブディレクトリに分割

トップレベルに独立したアドホックなテストファイルを作らないこと。

### Backend Unit Tests

```bash
# Run all backend tests
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml exec backend python -m pytest

# Run specific module tests
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml exec backend python -m pytest vault/tests/ -v
docker compose -f docker-compose.dev.yml -f docker-compose.local-ports.yml exec backend python -m pytest accounts/tests/ -v
```

git 操作のテストは、`tmp_path` に bare リポジトリを作って `VaultConfig.repo_url` に ORM 直接で指定する（GitHub には出ない）。Anthropic / OpenAI はモックする。
マルチテナントの分離（他ユーザーのノート・設定・鍵が見えないこと）は `vault/tests/test_multitenancy.py` で担保する。

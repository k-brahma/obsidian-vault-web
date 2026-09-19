# obsidian-vault-web 本番デプロイガイド

例として `vault.example.com` を、共有 `nginx-proxy` コンテナの背後に相乗りさせる構成で書く（自前 nginx で動かす場合は `docker-compose.yml` の `nginx` サービスをそのまま使う）。

## 前提条件
1. DNS: `vault.example.com` がサーバを向いていること
2. サーバ上の共有 `nginx-proxy` コンテナが 80/443 を持ち、Let's Encrypt の証明書を発行できること
3. vault リポジトリの Deploy Key は、起動後に各ユーザーが `/settings/vault` で生成して自分で登録する（サーバに鍵ファイルは置かない）
4. メール送信用に AWS SES が利用可能であること（パスワードリセット・MFA 通知など。個人利用なら console backend のままでも動く）

## 配置

```
/home/webapp/obsidian-vault-web/
└── vault-web-core/
    ├── .env                        # 本番値
    ├── docker-compose.yml
    └── docker-compose.proxy.yml
```

## `.env`（本番）
`.env.example` を元に、少なくとも以下を本番値にする。

- `ENV=PROD`, `DEBUG=False`, `SECRET_KEY`（長いランダム文字列）
- `ALLOWED_HOSTS=vault.example.com`, `CORS_ALLOWED_ORIGINS=https://vault.example.com`, `FRONTEND_URL=https://vault.example.com`, `VITE_API_BASE_URL=/api`
- `DB_NAME` / `DB_USER` / `DB_PASSWORD`（生成した値）
- `FIELD_ENCRYPTION_KEY`（本番用 Fernet キー）
- `ANTHROPIC_API_KEY`（必要なら `ANTHROPIC_WORKSPACE_ID`）、`OPENAI_API_KEY`
- `ELEVENLABS_API_KEY`（読み上げを使う場合）
- `ELEVENLABS_AGENT_ID`, `VOICE_TOOL_SECRET`（音声対話 `/voice` を使う場合。`manage.py setup_voice_agent` で Agent を作り、出力された ID を写す）
- 読み上げ音声の保存先として Cloudflare R2 を使うため、`USE_R2_MEDIA=True`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_MEDIA_BUCKET_NAME`
- vault の接続情報は `.env` には無い（ユーザーごとに DB。`/settings/vault` で設定）
- `EMAIL_SERVICE_PROVIDER=amazon_ses` と SES の認証情報（使う場合）
- `JWT_ACCESS_TOKEN_LIFETIME_MINUTES`, `JWT_REFRESH_TOKEN_LIFETIME_DAYS`, `MAX_UPLOAD_SIZE`

Google OAuth は第1段階では未設定でよい（email/password + MFA でログインする）。

### Cloudflare R2
読み上げ音声は vault の内容から生成されるため、公開 URL では配信しない。Django の
`vault_audio` storage alias だけを R2 に向け、API が認可後に storage から読み出して返す。

`.env` には以下を設定する。

```bash
USE_R2_MEDIA=True
R2_ACCOUNT_ID=<Cloudflare account id>
R2_ACCESS_KEY_ID=<R2 API token access key id>
R2_SECRET_ACCESS_KEY=<R2 API token secret>
R2_MEDIA_BUCKET_NAME=<bucket name>
R2_REGION_NAME=auto
R2_ADDRESSING_STYLE=path
R2_VAULT_AUDIO_LOCATION=private/audio
```

Cloudflare 側では R2 の S3 API token を作成し、権限は Object Read & Write、
対象 bucket は `R2_MEDIA_BUCKET_NAME` の bucket に限定する。

## デプロイ手順
1. リポジトリを配置する
2. ビルドして起動する（共有 proxy 構成）
   ```bash
   cd /home/webapp/obsidian-vault-web/vault-web-core
   docker compose -f docker-compose.yml -f docker-compose.proxy.yml up -d --build
   ```
   `docker-compose.proxy.yml` では backend 起動時に `python manage.py migrate --noinput`
   も実行される。手動で確認する場合は次を実行する。
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.proxy.yml exec backend python manage.py showmigrations vault
   ```
3. nginx-proxy 側に `conf.d/vault-web.conf`（`server_name vault.example.com`、`/api/` → `vault-web-backend:8000`、それ以外 → `vault-web-frontend:3000`）を追加し、ネットワークを接続する
   ```bash
   docker network connect vault-web_frontend-network nginx-proxy
   docker network connect vault-web_backend-network nginx-proxy
   docker compose restart nginx-proxy   # proxy 側の compose で
   ```
4. ユーザーを作る（登録画面はない。1 人だけ）
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.proxy.yml exec backend python manage.py createsuperuser
   ```
5. ブラウザでログイン → `/settings/vault` で Deploy Key を生成 → vault リポジトリに write 権限で登録 → リポジトリ URL とブランチを保存 → 接続テスト
6. 「同期」を押して clone と初回インデックスを作る（数分。embedding 込み。コマンドで行うなら `python manage.py reindex_vault --user <email>`）→ `/vault` にツリーが出ることを確認する
7. ログイン後に `/settings/account` で MFA（TOTP）を有効にする

## 運用
- backend は非 root（`appuser`）で動く。`/vault-data` ボリューム（ユーザーごとに `<user.id>/repo`、`<user.id>/ssh` と、別階層の `.locks/<user.id>.lock`）は Dockerfile で `appuser` 所有にしてあるが、古いイメージで作られたボリュームが root 所有のままなら `docker compose exec -u root backend chown -R appuser:appuser /vault-data` で直す
- **migration `vault.0002_multitenant` は実質ロールバック不可**（`VaultConfig` テーブルと `Note.user` / `SyncState.user` を作り、旧来の `path` 単独一意制約を張り替える）。適用前に必ず `pg_dump -Fc` を取り、**利用者がちょうど 1 人であることを確認してから流す**。既存の索引が残っているのに利用者が 1 人でない場合、migration は例外（`AmbiguousVaultOwnerError`）で止まる（embedding 済みの索引を黙って捨てないため）。止まったら利用者を 1 人にするか、索引を捨ててよいなら `vault_note` / `vault_syncstate` を空にしてから再実行する
- `.env` + `secrets/vault_deploy_key` 方式からの移行は `python manage.py vault_config_import --user <email> --repo-url <url> --branch main --deploy-key-file /run/secrets/vault_deploy_key --adopt-clone /vault-data/repo`（mount を外す前に実行）
- `repo_url` は `VAULT_ALLOWED_GIT_HOSTS`（既定 `github.com,gitlab.com,bitbucket.org,codeberg.org`）のホストへの SSH のみ受け付ける。自前の git ホストを使う場合はここに足す
- 利用者を削除すると `VaultConfig` の `pre_delete` が commit 後に `<VAULT_DATA_DIR>/<user.id>/`（clone と Deploy Key の秘密鍵）も消す。volume に平文の鍵を残さないための仕組みなので、消えていることを削除後に確認する。定期 purge（`delete_due_accounts`）は作業領域を消せなかった場合や同期の実行中はそのユーザーを `purge_failed` として残し、次回に再試行する
- 排他ロックは `<VAULT_DATA_DIR>/.locks/<user.id>.lock`。作業領域を手で消すときも、このディレクトリは残すこと
- 設定削除・アカウント削除では、作業領域をいったん `<VAULT_DATA_DIR>/.trash/<user.id>__<name>__<時刻>__<乱数>` へ移してから commit 後に消す。**DB がロールバックされた場合は `.trash` に残る**ので、未 push のローカル commit があれば `.trash` から元の場所（`<VAULT_DATA_DIR>/<user.id>/repo`）へ `mv` で戻して復旧できる。取り残しは同期のたび（自分の分）と `python manage.py vault_trash_sweep`（既定 24 時間より古い分。持ち主のロックが取れたものだけ）で回収されるが、`.trash` には平文の Deploy Key が入るので **cron に `vault_trash_sweep` を入れておくこと**
- **デプロイ前に `.trash` が空であることを確認する**（`docker compose exec backend ls -la /vault-data/.trash`）。名前が `<user.id>__<name>__<時刻>__<乱数>` の形式でない古い退避物は退避時刻を読めないため自動では消えない。中身を確認したうえで手で削除する
- `VAULT_ALLOW_LOCAL_REPOS` は**本番で有効にしない**（有効にすると git 経由でサーバ内のリポジトリを読めてしまう。既定は無効）
- **backend / frontend を再ビルド・再起動したら nginx-proxy も再起動する**（upstream の IP キャッシュ）
- vault の clone は volume `vault_repo`（`/vault-data`）にある。`docker compose down -v` は絶対に使わない
- PC 側で main に push したあと、Web で「同期」を押せば差分だけ再インデックスされる（Webhook は第5段階で追加予定）
- DB バックアップは `backup_cron.sh` / `backend/scripts/backup_db.sh`
- `ATOMIC_REQUESTS` を settings に入れない（起動時に拒否される）。`VaultConfig` やユーザーを Django shell から直接 `delete()` しない（API か purge を使う）
- アカウント削除の定期 purge（`delete_due_accounts`）は単一ユーザー利用では不要

## ヘルスチェック
- Backend: `https://vault.example.com/api/health`（proxy 経由）またはコンテナ内 `http://localhost:8000/health/`

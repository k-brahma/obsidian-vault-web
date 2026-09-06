# obsidian-vault-web 本番デプロイガイド

例として `vault.example.com` を、共有 `nginx-proxy` コンテナの背後に相乗りさせる構成で書く（自前 nginx で動かす場合は `docker-compose.yml` の `nginx` サービスをそのまま使う）。

## 前提条件
1. DNS: `vault.example.com` がサーバを向いていること
2. サーバ上の共有 `nginx-proxy` コンテナが 80/443 を持ち、Let's Encrypt の証明書を発行できること
3. vault リポジトリに、このサーバ用の Deploy Key（**Allow write access**）が登録済みであること
4. メール送信用に AWS SES が利用可能であること（パスワードリセット・MFA 通知など。個人利用なら console backend のままでも動く）

## 配置

```
/home/webapp/obsidian-vault-web/
└── vault-web-core/
    ├── .env                        # 本番値
    ├── secrets/vault_deploy_key    # 600。repo には含めない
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
- `VAULT_REPO_URL`（vault の SSH URL）、`VAULT_BRANCH=main`（本番は main に push する）
- `EMAIL_SERVICE_PROVIDER=amazon_ses` と SES の認証情報（使う場合）
- `JWT_ACCESS_TOKEN_LIFETIME_MINUTES`, `JWT_REFRESH_TOKEN_LIFETIME_DAYS`, `MAX_UPLOAD_SIZE`

Google OAuth は第1段階では未設定でよい（email/password + MFA でログインする）。

## デプロイ手順
1. リポジトリを配置し、`secrets/vault_deploy_key` を置いて `chmod 600` する
2. ビルドして起動する（共有 proxy 構成）
   ```bash
   cd /home/webapp/obsidian-vault-web/vault-web-core
   docker compose -f docker-compose.yml -f docker-compose.proxy.yml up -d --build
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
5. vault を clone して初回インデックスを作る（数分。embedding 込み）
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.proxy.yml exec backend python manage.py reindex_vault
   ```
6. ブラウザでログイン → 「同期」 → `/vault` にツリーが出ることを確認する
7. ログイン後に `/settings/account` で MFA（TOTP）を有効にする

## 運用
- backend は非 root（`appuser`）で動く。`/vault-data` ボリュームは Dockerfile で `appuser` 所有にしてあるが、古いイメージで作られたボリュームが root 所有のままなら `docker compose exec -u root backend chown -R appuser:appuser /vault-data` で直す
- **backend / frontend を再ビルド・再起動したら nginx-proxy も再起動する**（upstream の IP キャッシュ）
- vault の clone は volume `vault_repo`（`/vault-data`）にある。`docker compose down -v` は絶対に使わない
- PC 側で main に push したあと、Web で「同期」を押せば差分だけ再インデックスされる（Webhook は第5段階で追加予定）
- DB バックアップは `backup_cron.sh` / `backend/scripts/backup_db.sh`
- アカウント削除の定期 purge（`delete_due_accounts`）は単一ユーザー利用では不要

## ヘルスチェック
- Backend: `https://vault.example.com/api/health`（proxy 経由）またはコンテナ内 `http://localhost:8000/health/`

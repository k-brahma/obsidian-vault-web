# VaultWeb E2E テストガイド

VaultWeb（obsidian-vault-web）の SvelteKit frontend を Playwright で検証するためのプロジェクト固有ガイドです。

## 必須確認事項

1. repo ルートの `PLAYWRIGHT_POLICY.md` と `frontend-sveltekit/PLAYWRIGHT_PROJECT.md` を先に読む。
2. API の正本は repo ルートの `API_CONTRACT.md`。モックの URL・method・JSON・status を一致させる。
3. 認証モックは `tests/e2e/helpers/auth.js` に集約し、別の helper を作らない。
4. layout が発行する認証 API も含め、`page.route('**/api/**', ...)` で明示的に応答する。
5. SSE は `contentType: 'text/event-stream'` とし、`data: {...}\n\n` 区切りの本文を返す。

## 標準実行

ホストで `npx playwright test` を直接実行しない。repo ルートから必ず次を使う。

```bash
./scripts/playwright.sh tests/e2e/<spec>.spec.js
```

このスクリプトは `docker-compose.dev.yml` と `docker-compose.local-ports.yml` を使い、`frontend` コンテナ内で Playwright を実行する。

## テストデータ

vault の実データ、人名、案件名は使わない。`架空ノート`、`架空プロジェクト` など、明らかなダミーデータを用いる。

## セレクタと待機

- `getByRole`、`getByLabel`、安定した属性の順に選ぶ。
- URL、role、visible、API 呼び出し回数など、到達条件を待つ。
- 固定時間の `waitForTimeout` は使わない。
- API モックは複数回呼ばれても同じ結果を返せるようにする。

## 現在の主要 spec

- `capture.spec.js`: Inbox への保存
- `vault-tree.spec.js`: ツリー、ノート表示、URL 復元、wikilink
- `search.spec.js`: 検索とノート遷移
- `chat.spec.js`: SSE、根拠リンク、スレッド削除
- `navigation.spec.js`: desktop/mobile ナビと同期
- `jwt-refresh.spec.js`: JWT の事前更新と 401 retry

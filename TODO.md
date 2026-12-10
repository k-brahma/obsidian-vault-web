# TODO

今後の課題。優先度順。設計の前提は `PROJECT.md`、API は `API_CONTRACT.md`。

## セキュリティ

- [ ] **known_hosts の厳格化**: 許可ホスト（`VAULT_ALLOWED_GIT_HOSTS`、既定は github.com / gitlab.com / bitbucket.org / codeberg.org）の公開ホスト鍵を同梱し、`GIT_SSH_COMMAND` を `StrictHostKeyChecking=accept-new` から `yes` + `UserKnownHostsFile=<同梱ファイル>` に変える。ホスト鍵の更新手順（GitHub は 2023 年に RSA 鍵を更新した）を `PRODUCTION_DEPLOYMENT.md` に書く。目安 30 分
- [ ] `PUT /config/` の `reset_data` 後に `config.save()` 以外で失敗した場合も `restore_staged` で戻す（現状は save 失敗のみ復元）
- [ ] `_iter_trash_entries` の `chmod` 失敗を握りつぶす代わりに、`.trash` の所有者不一致を起動時チェックで検出する

## 機能（構想メモの第 2 段階以降）

- [ ] GitHub Webhook（`X-Hub-Signature-256` 検証）で push 時に自動同期。取りこぼし対策に定期 reconciliation
- [ ] 既存ノートの AI 提案編集: AI が diff 案を出し、画面で確認・承認してから commit。大量整理は `ai/YYYYMMDD-…` branch に出して画面で merge
- [ ] `VaultService` の MCP 化（Claude Code / Codex から同じ vault 操作を使う）
- [ ] 検索の AND をチャンク単位からノート単位へ切り替える選択肢（現状は同じノートの別見出しに分かれた語はヒットしない）
- [ ] wikilink の解決を `resolve` API に統一し、同名ノートの曖昧さを UI で選ばせる

## 音声対話（ElevenLabs）の次の一手

2026-09-10 に `/voice`（Agents Platform + WebRTC + 検索ツールの Webhook）を実装した。ここから先の候補。

- [ ] **日本語ネイティブの声に切り替える**: 有料プラン（Starter 以上）ならライブラリ音声が API から使える。`.env` の `ELEVENLABS_VOICE_ID` を差し替えて `setup_voice_agent` を再実行するだけ（例: "Aya" `MXKtCrra8fvlDUbfKUT1`）。同じ値が `/chat` の読み上げにも効く
- [ ] **自分の声のクローン**: Instant Voice Cloning（Starter 以上）でコンシェルジュを自分の声にする。
- [ ] **遅延を数字で出す**: 会話ログ `GET /v1/convai/conversations/{id}` の `conversation_turn_metrics` に `convai_tts_service_ttfb` / `convai_ttf_audio_since_silence` が入っている。「質問を言い終えてから最初の音が出るまで」を実測する。ツール呼び出し（Webhook）がどれだけ効いているかも同時に見える
- [ ] **自前構成での再実装（比較用）**: Scribe（STT）+ 既存の RAG + ストリーミング TTS を WebSocket で自分で組み、Agents Platform 版と遅延・実装量・制御しやすさを比べる
- [ ] **会話の内容を vault に残す**: 今は画面を閉じると消える。音声のやりとりを `00_Inbox/` にノート化する（既存の capture API を使う）。声で拾ったメモがそのまま vault に入る形にしたい

## 運用

- [ ] README にスクリーンショットを足す
- [ ] Google OAuth を使うなら GCP 側に本番ドメインのクライアントを作り `.env` に設定する

## テスト・CI

- [ ] 全体実行でまれに出る teardown 時の DB デッドロック（`transaction=True` のテストの後始末）を再現・解消する
- [ ] GitHub Actions で pytest（pgvector 付き Postgres）と Playwright を回す

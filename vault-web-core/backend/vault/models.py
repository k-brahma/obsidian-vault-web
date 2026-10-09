"""vault の接続設定・検索インデックス・AI 相談履歴のモデル。

Markdown の正本は GitHub リポジトリ側にあり、ここに置くのは検索・表示のための
派生データ（パス・タイトル・チャンク・embedding）と、vault には書かない
チャット履歴だけ。DB を落としても ``manage.py reindex_vault`` で再構築できる。

**すべての行はユーザーに紐づく**（マルチテナント）。vault の接続設定は
``.env`` ではなく :class:`VaultConfig` に持ち、clone・鍵・ロック・索引も
ユーザーごとに分ける。
"""

from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from pgvector.django import VectorField

from accounts.crypto import decrypt_secret, encrypt_secret

from .storage import vault_audio_storage
from .validators import (
    DEFAULT_GIT_AUTHOR_EMAIL,
    DEFAULT_GIT_AUTHOR_NAME,
    VaultConfigError,
    default_github_blob_url,
    default_index_exclude_dirs,
    validate_branch,
    validate_exclude_dirs,
    validate_git_author_email,
    validate_git_author_name,
    validate_github_blob_url,
    validate_inbox_dir,
    validate_repo_url,
)

#: ロックファイルを置くディレクトリ名（``VAULT_DATA_DIR`` 直下）。
#: 利用者ごとの作業領域とは別階層にして、削除の巻き添えを避ける。
LOCK_DIR_NAME = '.locks'


class VaultConfig(models.Model):
    """1 ユーザー分の vault 接続設定（clone 元・Deploy Key・索引の除外規則）。

    ここが「サーバの ``.env`` を読む代わりに参照される唯一の設定源」。
    :class:`~vault.services.VaultService` はこの行だけを見て動き、ユーザーを
    またいだディレクトリ・ロック・索引の共有は起こらない。

    Deploy Key の秘密鍵は MFA secret と同じ Fernet で暗号化して保存し、
    API には決して出さない（返すのは公開鍵と fingerprint だけ）。
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='vault_config'
    )
    repo_url = models.CharField(max_length=500, blank=True, default='')
    branch = models.CharField(max_length=200, default='main')
    git_author_name = models.CharField(max_length=200, default=DEFAULT_GIT_AUTHOR_NAME)
    git_author_email = models.CharField(max_length=254, default=DEFAULT_GIT_AUTHOR_EMAIL)
    inbox_dir = models.CharField(max_length=200, default='00_Inbox')
    index_exclude_dirs = models.JSONField(default=default_index_exclude_dirs, blank=True)
    github_blob_url = models.CharField(max_length=500, blank=True, default='')
    deploy_key_private_encrypted = models.TextField(blank=True, default='')
    deploy_key_public = models.TextField(blank=True, default='')
    deploy_key_fingerprint = models.CharField(max_length=200, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'VaultConfig({self.user_id})'

    # ------------------------------------------------------------------
    # ユーザー専用の作業領域
    # ------------------------------------------------------------------
    @property
    def data_dir(self) -> Path:
        """このユーザーの clone と鍵を置く親ディレクトリ。

        設定を消すときはここごと削除する。**ロックファイルはここに置かない**
        （:attr:`lock_path` 参照）。
        """
        return Path(settings.VAULT_DATA_DIR) / str(self.user_id)

    @property
    def clone_dir(self) -> Path:
        """git の作業ツリー。"""
        return self.data_dir / 'repo'

    @property
    def ssh_dir(self) -> Path:
        """Deploy Key と known_hosts を置くディレクトリ。"""
        return self.data_dir / 'ssh'

    @property
    def lock_path(self) -> Path:
        """sync / capture / 設定変更を直列化するロックファイル。

        **``data_dir`` の外**（``<VAULT_DATA_DIR>/.locks/<user.id>.lock``）に置く。
        ``flock`` は inode に紐づくので、設定削除で ``data_dir`` ごと消すと保持中の
        ロックファイルまで消え、別リクエストが同じパスに新しい inode を作って
        同時にロックを取れてしまう。削除対象外の場所に固定してそれを防ぐ。
        """
        return Path(settings.VAULT_DATA_DIR) / LOCK_DIR_NAME / f'{self.user_id}.lock'

    @property
    def effective_github_blob_url(self) -> str:
        """ノートを GitHub で開く URL テンプレート。

        明示設定が無ければ ``repo_url`` から導出する。GitHub 以外のホストでは
        空文字になり、その場合はリンクを出さない。
        """
        return self.github_blob_url or default_github_blob_url(self.repo_url)

    @property
    def has_deploy_key(self) -> bool:
        """Deploy Key が保存されているか（秘密鍵の有無で判定する）。"""
        return bool(self.deploy_key_private_encrypted)

    # ------------------------------------------------------------------
    # Deploy Key
    # ------------------------------------------------------------------
    def set_deploy_key(self, private_pem: str, public_line: str, fingerprint: str) -> None:
        """鍵ペアを保存する（秘密鍵は暗号化）。保存は呼び出し側で行う。"""
        self.deploy_key_private_encrypted = encrypt_secret(private_pem)
        self.deploy_key_public = public_line
        self.deploy_key_fingerprint = fingerprint

    def get_deploy_key_private(self) -> str | None:
        """秘密鍵を復号して返す。

        **API のレスポンスに載せてはいけない。** 使ってよいのは
        :class:`~vault.services.VaultService` が ``GIT_SSH_COMMAND`` 用に
        鍵ファイルを書き出すときだけ。
        """
        if not self.deploy_key_private_encrypted:
            return None
        return decrypt_secret(self.deploy_key_private_encrypted)

    def clear_deploy_key(self) -> None:
        """保存済みの鍵を捨てる（保存は呼び出し側で行う）。"""
        self.deploy_key_private_encrypted = ''
        self.deploy_key_public = ''
        self.deploy_key_fingerprint = ''

    # ------------------------------------------------------------------
    # 検証
    # ------------------------------------------------------------------
    def clean(self):
        """admin / 管理コマンドからの保存でも API と同じ規則を適用する。

        テストのローカル bare リポジトリは ORM から直接入れるため、``clean()``
        を通らない経路が残ることを前提にしている（検証は API と管理コマンド側の
        責務）。
        """
        try:
            if self.repo_url:
                self.repo_url = validate_repo_url(self.repo_url)
            self.branch = validate_branch(self.branch)
            self.git_author_name = validate_git_author_name(self.git_author_name)
            self.git_author_email = validate_git_author_email(self.git_author_email)
            self.inbox_dir = validate_inbox_dir(self.inbox_dir)
            self.index_exclude_dirs = validate_exclude_dirs(self.index_exclude_dirs)
            self.github_blob_url = validate_github_blob_url(self.github_blob_url)
        except VaultConfigError as exc:
            raise ValidationError(str(exc)) from exc


class Note(models.Model):
    """インデックス済みノート 1 件（vault の ``.md`` / ``.csv`` ファイルに 1:1 対応）。

    ``(user, path)`` で一意。``content_hash`` は再インデックス要否の判定に使い、
    変化がなければチャンク再生成と embedding をスキップする。
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notes',
        db_index=True,
    )
    path = models.CharField(max_length=500)
    title = models.CharField(max_length=500)
    frontmatter = models.JSONField(default=dict, blank=True)
    body = models.TextField(blank=True)
    content_hash = models.CharField(max_length=64)
    size = models.PositiveIntegerField(default=0)
    modified_at = models.DateTimeField(null=True, blank=True)
    wikilinks = models.JSONField(default=list, blank=True)
    indexed_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['path']
        indexes = [
            models.Index(fields=['title']),
        ]
        constraints = [
            models.UniqueConstraint(fields=['user', 'path'], name='vault_note_user_path')
        ]

    def __str__(self):
        return self.path


class NoteChunk(models.Model):
    """見出し単位に分割したノート本文の断片。検索と RAG の最小単位。

    所有者は ``note.user``。チャンク単体にユーザーを持たせず、検索側は必ず
    ``note__user`` で絞る（二重管理でずれるのを避けるため）。

    ``embedding`` は OpenAI の埋め込み。``OPENAI_API_KEY`` 未設定や API 失敗時は
    ``None`` のままで、その場合はキーワード検索だけが機能する。
    """

    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name='chunks')
    ordinal = models.PositiveIntegerField()
    heading = models.CharField(max_length=500, null=True, blank=True)
    content = models.TextField()
    embedding = VectorField(dimensions=settings.OPENAI_EMBEDDING_DIMENSIONS, null=True, blank=True)

    class Meta:
        ordering = ['note_id', 'ordinal']
        constraints = [
            models.UniqueConstraint(fields=['note', 'ordinal'], name='vault_notechunk_note_ordinal')
        ]

    def __str__(self):
        return f'{self.note_id}#{self.ordinal}'


class SyncState(models.Model):
    """ユーザー 1 人分の同期状態。

    最後に取り込んだ commit と時刻を持ち、``GET /api/vault/status/`` の応答と
    差分インデックスの起点になる。
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='vault_sync_state'
    )
    head_commit = models.CharField(max_length=64, null=True, blank=True)
    head_committed_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_indexed_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def load(cls, user):
        """そのユーザーの行を取得する（無ければ作る）。"""
        obj, _ = cls.objects.get_or_create(user=user)
        return obj

    def __str__(self):
        return f'SyncState({self.user_id}:{self.head_commit})'


class ChatThread(models.Model):
    """AI コンシェルジュの会話スレッド。ユーザー単位で複数持てる。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='vault_chat_threads'
    )
    title = models.CharField(max_length=200, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return self.title or f'thread {self.pk}'


def chat_audio_upload_path(instance, filename: str) -> str:
    """読み上げ音声の保存パス。テナント → スレッド → 発言で分ける。

    ファイル名は発言 id から決めるので、呼び出し側の ``filename`` は拡張子
    以外使わない。
    """
    suffix = Path(filename).suffix or '.mp3'
    return f'chat_audio/{instance.thread.user_id}/{instance.thread_id}/{instance.pk}{suffix}'


class ChatMessage(models.Model):
    """スレッド内の 1 発言。assistant 側は根拠ノートを ``sources`` に持つ。"""

    ROLE_USER = 'user'
    ROLE_ASSISTANT = 'assistant'
    ROLE_CHOICES = [
        (ROLE_USER, 'user'),
        (ROLE_ASSISTANT, 'assistant'),
    ]

    thread = models.ForeignKey(ChatThread, on_delete=models.CASCADE, related_name='messages')
    role = models.CharField(max_length=16, choices=ROLE_CHOICES)
    content = models.TextField()
    sources = models.JSONField(default=list, blank=True)
    # 読み上げ音声（ElevenLabs で 1 回だけ合成し、以後はこれを返す）。assistant
    # 発言だけが持つ。行を消すと django-cleanup がファイルも消す。
    audio = models.FileField(
        upload_to=chat_audio_upload_path, storage=vault_audio_storage, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']

    def __str__(self):
        return f'{self.role}:{self.pk}'

    @property
    def has_audio(self) -> bool:
        """読み上げ音声を保存済みか（API の ``has_audio``）。"""
        return bool(self.audio)


class VoiceSession(models.Model):
    """Webhook がユーザーを特定するための使い捨てセッション。

    API キーも JWT も持たない ElevenLabs からの呼び出しを、このトークンで
    「誰の vault か」に結びつける。``POST /api/vault/voice/sessions/`` が 1 回の
    会話につき 1 本発行し、frontend が SDK の dynamic variable として Agent に
    渡す。Agent の検索ツールはその値を Webhook の body に載せて返してくる。

    - 推測されると他人の vault を引かれるので、値は ``secrets.token_urlsafe``
    - 会話 1 回分より少し長い ``VOICE_SESSION_TTL_MINUTES`` で失効させる
    - 失効した行は次の発行のついでに掃除する（行数を無限に増やさない）
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='vault_voice_sessions'
    )
    token = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'VoiceSession({self.user_id})'

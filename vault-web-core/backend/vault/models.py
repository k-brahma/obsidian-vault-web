"""vault の検索インデックスと AI 相談履歴のモデル。

Markdown の正本は GitHub リポジトリ側にあり、ここに置くのは検索・表示のための
派生データ（パス・タイトル・チャンク・embedding）と、vault には書かない
チャット履歴だけ。DB を落としても ``manage.py reindex_vault`` で再構築できる。
"""

from django.conf import settings
from django.db import models
from pgvector.django import VectorField


class Note(models.Model):
    """インデックス済みノート 1 件（vault の ``.md`` ファイルに 1:1 対応）。

    ``path`` が vault ルートからの相対パスで一意。``content_hash`` は再インデックス
    要否の判定に使い、変化がなければチャンク再生成と embedding をスキップする。
    """

    path = models.CharField(max_length=500, unique=True)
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

    def __str__(self):
        return self.path


class NoteChunk(models.Model):
    """見出し単位に分割したノート本文の断片。検索と RAG の最小単位。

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
    """同期状態を保持する singleton（``pk=1`` のみ）。

    最後に取り込んだ commit と時刻を持ち、``GET /api/vault/status/`` の応答と
    差分インデックスの起点になる。
    """

    head_commit = models.CharField(max_length=64, null=True, blank=True)
    head_committed_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_indexed_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def load(cls):
        """singleton 行を取得する（無ければ作る）。"""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def __str__(self):
        return f'SyncState({self.head_commit})'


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
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']

    def __str__(self):
        return f'{self.role}:{self.pk}'

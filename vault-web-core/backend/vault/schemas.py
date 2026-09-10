"""``/api/vault/` の入出力スキーマ（API_CONTRACT.md が正本）。"""

from datetime import datetime

from ninja import Field, Schema

#: capture のタイトル上限（``vault.services.MAX_CAPTURE_TITLE_CHARS`` と揃える）。
MAX_CAPTURE_TITLE_CHARS = 100

#: capture の本文上限。1 ノートが際限なく大きくなるのを防ぐ。
MAX_CAPTURE_BODY_CHARS = 100_000


class ErrorSchema(Schema):
    """既存 accounts と同じエラー形式。"""

    detail: str


class StatusSchema(Schema):
    """``configured`` が ``False`` のときは他の値を ``null`` / 0 で返す。

    設定が無いユーザーでもナビゲーションを描けるよう、status だけは 409 に
    しない（API_CONTRACT §1）。
    """

    branch: str | None = None
    head_commit: str | None = None
    head_committed_at: datetime | None = None
    last_synced_at: datetime | None = None
    last_indexed_at: datetime | None = None
    note_count: int = 0
    chunk_count: int = 0
    embedding_enabled: bool = False
    speech_enabled: bool = False
    github_repo_url: str | None = None
    configured: bool


class SyncResultSchema(Schema):
    pulled: bool
    head_commit: str | None = None
    changed: int
    indexed: int
    removed: int
    embedded_chunks: int
    duration_ms: int


class TreeNodeSchema(Schema):
    """ツリーの 1 ノード。``type`` が ``dir`` なら ``children`` を持つ。"""

    name: str
    path: str
    type: str
    title: str | None = None
    size: int | None = None
    modified_at: datetime | None = None
    github_url: str | None = None
    children: list['TreeNodeSchema'] | None = None


class TreeSchema(Schema):
    root: TreeNodeSchema


class BacklinkSchema(Schema):
    path: str
    title: str


class NoteDetailSchema(Schema):
    path: str
    title: str
    content: str
    frontmatter: dict
    body: str
    size: int
    modified_at: datetime | None = None
    github_url: str
    backlinks: list[BacklinkSchema] = []


class ResolveSchema(Schema):
    path: str
    title: str


class SearchResultSchema(Schema):
    path: str
    title: str
    heading: str | None = None
    snippet: str
    score: float
    modified_at: datetime | None = None
    github_url: str


class SearchResponseSchema(Schema):
    query: str
    results: list[SearchResultSchema]


class CaptureInSchema(Schema):
    """クイックメモの入力。

    ``title`` はそのままファイル名になるため上限を設ける。サービス層でも
    ``title too long``（400）として二重に止める。``body`` にも上限を置く
    （1 ノートが際限なく大きいと commit・インデックス・embedding が詰まる）。
    """

    title: str = Field('', max_length=MAX_CAPTURE_TITLE_CHARS)
    body: str = Field('', max_length=MAX_CAPTURE_BODY_CHARS)


class CaptureResultSchema(Schema):
    path: str
    title: str
    commit: str
    pushed: bool
    github_url: str


class ThreadSummarySchema(Schema):
    id: int
    title: str
    created_at: datetime
    updated_at: datetime
    message_count: int


class ThreadCreateSchema(Schema):
    title: str = ''


class SourceSchema(Schema):
    path: str
    title: str
    heading: str | None = None
    github_url: str | None = None


class MessageSchema(Schema):
    id: int
    role: str
    content: str
    created_at: datetime
    sources: list[SourceSchema] = []
    has_audio: bool = False


class ThreadDetailSchema(Schema):
    id: int
    title: str
    created_at: datetime
    updated_at: datetime
    messages: list[MessageSchema]


class ChatSendSchema(Schema):
    message: str


# ---------------------------------------------------------------------------
# ユーザーごとの vault 設定（API_CONTRACT §7）
# ---------------------------------------------------------------------------
class VaultConfigSchema(Schema):
    """``GET /config/`` の応答。

    **秘密鍵は絶対に含めない。** 出すのは公開鍵と fingerprint だけで、
    ``deploy_key_private_encrypted`` はこのスキーマに存在しない。
    """

    configured: bool
    repo_url: str
    branch: str
    git_author_name: str
    git_author_email: str
    inbox_dir: str
    index_exclude_dirs: list[str]
    github_blob_url: str
    deploy_key_public: str
    deploy_key_fingerprint: str
    has_deploy_key: bool
    clone_present: bool
    updated_at: datetime | None = None


class VaultConfigSaveResultSchema(VaultConfigSchema):
    """``PUT /config/`` の応答。``reset`` は索引と clone を捨てたかどうか。"""

    reset: bool


class VaultConfigInSchema(Schema):
    """``PUT /config/`` の入力。

    値の検証は :mod:`vault.validators` が行う（ここでは型だけを見る）。
    """

    repo_url: str
    branch: str = 'main'
    # author 項目は「省略されたら既存値を維持する」ため None を既定にする
    # （既定値を送られたのか省略されたのかを区別する必要がある）。
    git_author_name: str | None = None
    git_author_email: str | None = None
    inbox_dir: str = '00_Inbox'
    index_exclude_dirs: list[str] | None = None
    github_blob_url: str = ''


class DeployKeySchema(Schema):
    """``POST /config/deploy-key/`` の応答（公開情報のみ）。"""

    deploy_key_public: str
    deploy_key_fingerprint: str


class ConnectionTestSchema(Schema):
    """``POST /config/test/`` の応答。``message`` は定型文のみ。"""

    ok: bool
    message: str
    branch_found: bool

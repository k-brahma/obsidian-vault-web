"""``/api/vault/` の入出力スキーマ（API_CONTRACT.md が正本）。"""

from datetime import datetime

from ninja import Schema


class ErrorSchema(Schema):
    """既存 accounts と同じエラー形式。"""

    detail: str


class StatusSchema(Schema):
    branch: str
    head_commit: str | None = None
    head_committed_at: datetime | None = None
    last_synced_at: datetime | None = None
    last_indexed_at: datetime | None = None
    note_count: int
    chunk_count: int
    embedding_enabled: bool
    github_repo_url: str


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
    title: str = ''
    body: str = ''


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


class ThreadDetailSchema(Schema):
    id: int
    title: str
    created_at: datetime
    updated_at: datetime
    messages: list[MessageSchema]


class ChatSendSchema(Schema):
    message: str

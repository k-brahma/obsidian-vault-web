"""``/api/vault/`` のエンドポイント（API_CONTRACT.md が正本）。

すべて JWT 認証。git とファイルシステムには必ず ``VaultService`` 経由で触る。
チャットの SSE は姉妹プロジェクトの ``send_chat_message`` と同じ流儀で、
``sources`` → ``delta``（複数）→ ``done`` の順にイベントを流す。
"""

import json
import logging

from django.db.models import Count, Q
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from ninja import Router, Status
from ninja.errors import HttpError

from accounts.auth import AuthBearer

from .ai_service import (
    AI_ERROR_MESSAGE,
    build_concierge_system_prompt,
    build_history_messages,
    public_sources,
    retrieve_sources,
    stream_concierge_reply,
)
from .embeddings import embedding_enabled
from .indexer import sync_and_index
from .models import ChatMessage, ChatThread, Note, NoteChunk, SyncState
from .schemas import (
    CaptureInSchema,
    CaptureResultSchema,
    ChatSendSchema,
    ErrorSchema,
    NoteDetailSchema,
    ResolveSchema,
    SearchResponseSchema,
    StatusSchema,
    SyncResultSchema,
    ThreadCreateSchema,
    ThreadDetailSchema,
    ThreadSummarySchema,
    TreeSchema,
)
from .search import hybrid_search
from .services import (
    VaultBusyError,
    VaultGitError,
    VaultPathError,
    VaultPushError,
    get_vault_service,
)

logger = logging.getLogger('vault')

router = Router(auth=AuthBearer(), tags=['vault'])

#: スレッドタイトルを最初のユーザー発言から自動生成するときの長さ。
TITLE_FROM_MESSAGE_CHARS = 40

#: 検索結果のデフォルト件数と上限。
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 50


# ---------------------------------------------------------------------------
# 状態
# ---------------------------------------------------------------------------
@router.get('/status/', response=StatusSchema)
def get_status(request):
    """同期状態とインデックス件数を返す。"""
    service = get_vault_service()
    state = SyncState.load()
    return {
        'branch': service.branch,
        'head_commit': state.head_commit or None,
        'head_committed_at': state.head_committed_at,
        'last_synced_at': state.last_synced_at,
        'last_indexed_at': state.last_indexed_at,
        'note_count': Note.objects.count(),
        'chunk_count': NoteChunk.objects.count(),
        'embedding_enabled': embedding_enabled(),
        'github_repo_url': github_repo_url(),
    }


def github_repo_url() -> str:
    """ノート URL テンプレートからリポジトリのトップ URL を導く。

    設定を二重に持たないため ``VAULT_GITHUB_BLOB_URL`` から機械的に切り出す。
    """
    blob_url = get_vault_service().github_url('')
    return blob_url.split('/blob/')[0]


@router.post('/sync/', response={200: SyncResultSchema, 409: ErrorSchema, 502: ErrorSchema})
def sync_vault(request):
    """リモートの変更を取り込み、差分だけ再インデックスする。"""
    try:
        return Status(200, sync_and_index())
    except VaultBusyError:
        raise HttpError(409, 'sync already running') from None
    except VaultGitError as exc:
        logger.warning('sync failed: %s', exc)
        raise HttpError(502, 'failed to synchronize with the remote repository') from None


# ---------------------------------------------------------------------------
# ツリーと閲覧
# ---------------------------------------------------------------------------
@router.get('/tree/', response=TreeSchema)
def get_tree(request):
    """vault の ``.md`` を含むディレクトリツリーを返す。"""
    return get_vault_service().list_tree()


@router.get('/notes/', response={200: NoteDetailSchema, 400: ErrorSchema, 404: ErrorSchema})
def get_note(request, path: str):
    """ノート 1 件の本文と被リンクを返す。"""
    service = get_vault_service()
    try:
        data = service.read_note(path)
    except VaultPathError as exc:
        raise HttpError(400, str(exc)) from None
    except FileNotFoundError:
        raise HttpError(404, 'note not found') from None

    data['backlinks'] = find_backlinks(data['path'], data['title'])
    return Status(200, data)


def find_backlinks(path: str, title: str) -> list[dict]:
    """このノートを ``[[…]]`` で参照しているノートを探す。

    Obsidian の wikilink はノート名（frontmatter の title か、``.md`` を除いた
    ファイル名）で書かれるため、その両方を候補に照合する。

    :return: ``{'path': …, 'title': …}`` のリスト（自分自身は除く）。
    """
    filename = path.rsplit('/', 1)[-1]
    stem = filename[: -len('.md')] if filename.endswith('.md') else filename
    candidates = {name for name in (title, stem) if name}
    if not candidates:
        return []

    condition = Q()
    for name in candidates:
        condition |= Q(wikilinks__contains=[name])

    return list(
        Note.objects.filter(condition).exclude(path=path).order_by('path').values('path', 'title')
    )


@router.get('/resolve/', response={200: ResolveSchema, 400: ErrorSchema, 404: ErrorSchema})
def resolve_wikilink(request, name: str):
    """``[[ノート名]]`` を実際のパスへ解決する。"""
    cleaned = (name or '').split('|', 1)[0].split('#', 1)[0].strip()
    if not cleaned:
        raise HttpError(400, 'name is required')

    note = resolve_note(cleaned)
    if note is None:
        raise HttpError(404, 'note not found')
    return Status(200, {'path': note.path, 'title': note.title})


def resolve_note(name: str) -> Note | None:
    """タイトル完全一致 → ファイル名一致の順で 1 件に絞る。

    同名が複数あるときは Obsidian と同じく最も浅いパスを選ぶ。大文字小文字は
    区別しない。

    :return: 見つかった :class:`~vault.models.Note`。無ければ ``None``。
    """
    by_title = list(Note.objects.filter(title__iexact=name))
    if by_title:
        return min(by_title, key=lambda n: (n.path.count('/'), n.path))

    lowered = f'{name.lower()}.md'
    by_filename = [
        note
        for note in Note.objects.filter(path__iendswith=f'{name}.md')
        if note.path.rsplit('/', 1)[-1].lower() == lowered
    ]
    if by_filename:
        return min(by_filename, key=lambda n: (n.path.count('/'), n.path))
    return None


# ---------------------------------------------------------------------------
# 検索
# ---------------------------------------------------------------------------
@router.get('/search/', response={200: SearchResponseSchema, 400: ErrorSchema})
def search_notes(request, q: str, limit: int = DEFAULT_SEARCH_LIMIT):
    """キーワード + 意味検索（RRF 融合）の結果を返す。"""
    if not q or not q.strip():
        raise HttpError(400, 'q is required')

    limit = max(1, min(limit, MAX_SEARCH_LIMIT))
    results = hybrid_search(q, limit=limit)
    # content はプロンプト用の内部フィールドなので API には出さない
    for item in results:
        item.pop('content', None)
    return Status(200, {'query': q, 'results': results})


# ---------------------------------------------------------------------------
# クイックメモ
# ---------------------------------------------------------------------------
@router.post(
    '/capture/',
    response={201: CaptureResultSchema, 409: ErrorSchema, 502: ErrorSchema},
)
def capture_note(request, payload: CaptureInSchema):
    """``00_Inbox/`` に新規ノートを作り、commit・push する。"""
    service = get_vault_service()
    try:
        with service.lock():
            service.ensure_repo()
            try:
                service.pull()
            except VaultGitError as exc:
                # pull できなくてもローカル commit は作れる。push 時に再度試みる。
                logger.warning('pull before capture failed: %s', exc)
            result = service.create_inbox_note(payload.title, payload.body)
    except VaultBusyError:
        raise HttpError(409, 'sync already running') from None
    except VaultPushError:
        raise HttpError(502, 'the note was committed locally but could not be pushed') from None
    except VaultGitError as exc:
        logger.warning('capture failed: %s', exc)
        raise HttpError(502, 'failed to write the note to the repository') from None

    return Status(201, result)


# ---------------------------------------------------------------------------
# AI コンシェルジュ
# ---------------------------------------------------------------------------
@router.get('/chat/threads/', response=list[ThreadSummarySchema])
def list_threads(request):
    """ログイン中ユーザーのスレッド一覧（更新の新しい順）。"""
    return (
        ChatThread.objects.filter(user=request.auth)
        .annotate(message_count=Count('messages'))
        .order_by('-updated_at')
    )


@router.post('/chat/threads/', response={201: ThreadSummarySchema})
def create_thread(request, payload: ThreadCreateSchema):
    """空のスレッドを作る。"""
    thread = ChatThread.objects.create(user=request.auth, title=(payload.title or '')[:200])
    return Status(201, {
        'id': thread.id,
        'title': thread.title,
        'created_at': thread.created_at,
        'updated_at': thread.updated_at,
        'message_count': 0,
    })


@router.get('/chat/threads/{int:thread_id}/', response={200: ThreadDetailSchema, 404: ErrorSchema})
def get_thread(request, thread_id: int):
    """スレッド 1 件を発言込みで返す。"""
    thread = get_object_or_404(ChatThread, id=thread_id, user=request.auth)
    return Status(200, {
        'id': thread.id,
        'title': thread.title,
        'created_at': thread.created_at,
        'updated_at': thread.updated_at,
        'messages': list(thread.messages.order_by('created_at', 'id')),
    })


@router.delete('/chat/threads/{int:thread_id}/', response={204: None, 404: ErrorSchema})
def delete_thread(request, thread_id: int):
    """スレッドを削除する（発言も cascade で消える）。"""
    thread = get_object_or_404(ChatThread, id=thread_id, user=request.auth)
    thread.delete()
    return Status(204, None)


@router.post('/chat/threads/{int:thread_id}/messages/')
def send_chat_message(request, thread_id: int, payload: ChatSendSchema):
    """質問を送り、vault を根拠にした返信を SSE でストリーミングする。

    イベント形式:

    - ``data: {"sources": [...]}`` … 検索で使った根拠ノート（最初に 1 回）
    - ``data: {"delta": "..."}`` … 返信テキストの断片
    - ``data: {"done": true, "message_id": N}`` … 完了（保存済み assistant の id）
    - ``data: {"error": "..."}`` … 失敗
    """
    thread = get_object_or_404(ChatThread, id=thread_id, user=request.auth)

    question = payload.message
    ChatMessage.objects.create(thread=thread, role=ChatMessage.ROLE_USER, content=question)

    if not thread.title:
        thread.title = question.strip()[:TITLE_FROM_MESSAGE_CHARS]
        thread.save(update_fields=['title', 'updated_at'])

    history = build_history_messages(thread)

    def event_stream():
        try:
            sources = retrieve_sources(question)
        except Exception:
            logger.exception('source retrieval failed (thread=%s)', thread.id)
            sources = []

        visible = public_sources(sources)
        yield f'data: {json.dumps({"sources": visible}, ensure_ascii=False)}\n\n'

        chunks: list[str] = []
        try:
            system = build_concierge_system_prompt(sources)
            for chunk in stream_concierge_reply(system, history):
                chunks.append(chunk)
                yield f'data: {json.dumps({"delta": chunk}, ensure_ascii=False)}\n\n'
        except Exception:
            logger.exception('AI chat streaming failed (thread=%s)', thread.id)
            error = json.dumps({'error': AI_ERROR_MESSAGE}, ensure_ascii=False)
            yield f'data: {error}\n\n'
            return

        message = ChatMessage.objects.create(
            thread=thread,
            role=ChatMessage.ROLE_ASSISTANT,
            content=''.join(chunks),
            sources=visible,
        )
        thread.save(update_fields=['updated_at'])
        yield f'data: {json.dumps({"done": True, "message_id": message.id})}\n\n'

    response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'  # nginx でのバッファリングを無効化
    return response

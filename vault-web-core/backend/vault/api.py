"""``/api/vault/`` のエンドポイント（API_CONTRACT.md が正本）。

すべて JWT 認証。git とファイルシステムには必ず ``VaultService`` 経由で触る。

**マルチテナント**: すべての読み書きは ``request.auth`` に紐づく。設定が無い
ユーザーは ``status/`` と ``config/`` 系以外で 409 ``vault not configured`` を
受け取り、frontend は ``/settings/vault`` へ誘導する。

チャットの SSE は ``sources`` → ``tool`` / ``delta``（複数）→ ``sources`` → ``done``
の順にイベントを流す（API_CONTRACT §5）。

**唯一の例外が音声対話の Webhook**（``voice/tools/search/``）で、ElevenLabs から
呼ばれるため JWT を持たない。共有秘密ヘッダで呼び出し元を、``vault_session`` で
利用者を決める（API_CONTRACT §5b）。
"""

import json
import logging

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from ninja import Router, Status
from ninja.errors import HttpError

from accounts.auth import AuthBearer

from .ai_service import AI_ERROR_MESSAGE, retrieve_sources, run_concierge
from .embeddings import embedding_enabled
from .indexer import index_paths, sync_and_index
from .models import ChatMessage, ChatThread, Note, NoteChunk, SyncState, VaultConfig
from .schemas import (
    CaptureInSchema,
    CaptureResultSchema,
    ChatSendSchema,
    ConnectionTestSchema,
    DeployKeySchema,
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
    VaultConfigInSchema,
    VaultConfigSaveResultSchema,
    VaultConfigSchema,
    VoiceCreditsSchema,
    VoiceSessionSchema,
    VoiceToolResponseSchema,
    VoiceToolSearchSchema,
)
from .search import hybrid_search
from .services import (
    INDEXABLE_SUFFIXES,
    VaultBusyError,
    VaultError,
    VaultGitError,
    VaultNotConfiguredError,
    VaultPathError,
    VaultPushError,
    VaultService,
    generate_deploy_key,
    get_vault_config,
    get_vault_service,
    reset_data,
    restore_staged,
    user_lock,
)
from .speech_service import (
    AUDIO_CONTENT_TYPE,
    AUDIO_SUFFIX,
    SpeechNotConfiguredError,
    SpeechSynthesisError,
    speech_enabled,
    speech_text,
    synthesize_speech,
)
from .throttling import SettingsRateThrottle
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
from .voice_service import (
    CreditsError,
    VoiceNotConfiguredError,
    VoiceSessionError,
    fetch_conversation_token,
    fetch_credits,
    issue_session,
    resolve_session,
    tool_results,
    verify_tool_secret,
    voice_enabled,
)

logger = logging.getLogger('vault')

router = Router(auth=AuthBearer(), tags=['vault'])

#: スレッドタイトルを最初のユーザー発言から自動生成するときの長さ。
TITLE_FROM_MESSAGE_CHARS = 40

#: 検索結果のデフォルト件数と上限。
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 50

#: 設定が無いユーザーへ返す定型メッセージ（frontend が 409 で分岐する）。
NOT_CONFIGURED_DETAIL = 'vault not configured'

#: ロック競合時の定型メッセージ（sync / capture / 設定変更で共通）。
BUSY_DETAIL = 'sync already running'

#: 作業領域を退避できず設定を消せなかったときの定型メッセージ。
WORKSPACE_REMOVAL_FAILED_DETAIL = 'failed to remove vault workspace'

# レート制限。いずれもユーザー単位で数え、設定が空文字なら無効（PROD 以外の既定）。
# scope を分けているのは、既定の AuthRateThrottle が用途に関わらず同じカウンタを
# 共有してしまうため。
vault_config_throttle = [SettingsRateThrottle('THROTTLE_VAULT_CONFIG_RATE', 'vault_config')]
vault_sync_throttle = [SettingsRateThrottle('THROTTLE_VAULT_SYNC_RATE', 'vault_sync')]
vault_capture_throttle = [SettingsRateThrottle('THROTTLE_VAULT_CAPTURE_RATE', 'vault_capture')]
vault_chat_throttle = [SettingsRateThrottle('THROTTLE_VAULT_CHAT_RATE', 'vault_chat')]
vault_speech_throttle = [SettingsRateThrottle('THROTTLE_VAULT_SPEECH_RATE', 'vault_speech')]
vault_voice_throttle = [SettingsRateThrottle('THROTTLE_VAULT_VOICE_RATE', 'vault_voice')]
vault_credits_throttle = [SettingsRateThrottle('THROTTLE_VAULT_CREDITS_RATE', 'vault_credits')]

#: 読み上げ機能（ElevenLabs）が未設定のときの定型メッセージ。
SPEECH_NOT_CONFIGURED_DETAIL = 'speech not configured'

#: ElevenLabs が音声を返さなかったときの定型メッセージ。
SPEECH_FAILED_DETAIL = 'speech synthesis failed'

#: 読み上げる本文が（記号だけなどで）空だったときの定型メッセージ。
SPEECH_EMPTY_DETAIL = 'nothing to read aloud'

#: 音声対話（ElevenLabs Agents）が未設定のときの定型メッセージ。
VOICE_NOT_CONFIGURED_DETAIL = 'voice not configured'

#: ElevenLabs が会話トークンを返さなかったときの定型メッセージ。
VOICE_SESSION_FAILED_DETAIL = 'voice session failed'

#: Webhook の共有秘密が一致しなかったときの定型メッセージ。
VOICE_INVALID_SECRET_DETAIL = 'invalid tool secret'

#: ``vault_session`` が未知 / 失効だったときの定型メッセージ。
VOICE_SESSION_NOT_FOUND_DETAIL = 'voice session not found'

#: ElevenLabs が残クレジットを返さなかったときの定型メッセージ。
CREDITS_UNAVAILABLE_DETAIL = 'credits unavailable'

#: Webhook の共有秘密を載せるヘッダ名（Agent のツール定義と対にする）。
VOICE_TOOL_SECRET_HEADER = 'X-Vault-Tool-Secret'


def resolve_author_field(sent, existing, default, validator):
    """PUT の author 項目を決める（送られた値 → 既存値 → 既定値の順）。

    項目を省略した更新で既存値を壊さないための解決順。既存値が現在の検証を
    通らない場合（古い既定 ``vault-web@localhost`` が残っているなど）は、保存を
    400 で止めずに既定値へ置き換える。

    :raises VaultConfigError: **送られた**値が不正な場合（そこは黙って直さない）。
    """
    if sent is not None:
        return validator(sent)
    if existing:
        try:
            return validator(existing)
        except VaultConfigError:
            logger.info('replacing an invalid stored author field with the default')
    return validator(default)


def require_service(request) -> VaultService:
    """ログイン中ユーザーの :class:`VaultService` を返す。無ければ 409。

    §1〜§5 の入口をここ 1 本に集約し、設定の有無の判定を各エンドポイントに
    散らさないための helper。チャットも §5 なので同じ扱いにする（設定の無い
    ユーザーはスレッドの作成・閲覧・削除もできない）。
    """
    try:
        return get_vault_service(request.auth)
    except VaultNotConfiguredError:
        raise HttpError(409, NOT_CONFIGURED_DETAIL) from None
    except VaultConfigError as exc:
        # 保存済みの repo_url が今の allowlist を通らない（設定を締めた後など）
        raise HttpError(400, str(exc)) from None


# ---------------------------------------------------------------------------
# 状態
# ---------------------------------------------------------------------------
@router.get('/status/', response=StatusSchema)
def get_status(request):
    """同期状態とインデックス件数を返す。

    設定が無くても 409 にはせず ``configured: false`` で返す（契約 §1）。
    """
    config = get_vault_config(request.auth)
    if config is None or not config.repo_url:
        return {'configured': False}

    service = VaultService(config)
    state = SyncState.objects.filter(user=request.auth).first()
    return {
        'branch': service.branch,
        'head_commit': (state.head_commit or None) if state else None,
        'head_committed_at': state.head_committed_at if state else None,
        'last_synced_at': state.last_synced_at if state else None,
        'last_indexed_at': state.last_indexed_at if state else None,
        'note_count': Note.objects.filter(user=request.auth).count(),
        'chunk_count': NoteChunk.objects.filter(note__user=request.auth).count(),
        'embedding_enabled': embedding_enabled(),
        'speech_enabled': speech_enabled(),
        'voice_enabled': voice_enabled(),
        'github_repo_url': github_repo_url(service),
        'configured': True,
    }


def github_repo_url(service: VaultService) -> str:
    """ノート URL テンプレートからリポジトリのトップ URL を導く。

    設定を二重に持たないため blob URL から機械的に切り出す。GitHub 以外
    （テンプレートが空）なら空文字。
    """
    return service.github_url('').split('/blob/')[0]


@router.post(
    '/sync/',
    response={200: SyncResultSchema, 400: ErrorSchema, 409: ErrorSchema, 502: ErrorSchema},
    throttle=vault_sync_throttle,
)
def sync_vault(request):
    """リモートの変更を取り込み、差分だけ再インデックスする。"""
    service = require_service(request)
    try:
        return Status(200, sync_and_index(service))
    except VaultBusyError:
        raise HttpError(409, BUSY_DETAIL) from None
    except VaultNotConfiguredError:
        # ロック取得までの間に設定が消えた（アカウント削除など）
        raise HttpError(409, NOT_CONFIGURED_DETAIL) from None
    except VaultConfigError as exc:
        raise HttpError(400, str(exc)) from None
    except VaultGitError as exc:
        logger.warning('sync failed: %s', exc)
        raise HttpError(502, 'failed to synchronize with the remote repository') from None
    except VaultError as exc:
        # .trash が symlink など、作業領域そのものの異常
        logger.error('sync failed on the vault workspace: %s', exc)
        raise HttpError(502, 'failed to synchronize with the remote repository') from None


# ---------------------------------------------------------------------------
# ツリーと閲覧
# ---------------------------------------------------------------------------
@router.get('/tree/', response={200: TreeSchema, 409: ErrorSchema})
def get_tree(request):
    """vault の ``.md`` / ``.csv`` を含むディレクトリツリーを返す。"""
    return Status(200, require_service(request).list_tree())


@router.get(
    '/notes/',
    response={200: NoteDetailSchema, 400: ErrorSchema, 404: ErrorSchema, 409: ErrorSchema},
)
def get_note(request, path: str):
    """ノート 1 件の本文と被リンクを返す。"""
    service = require_service(request)
    try:
        data = service.read_note(path)
    except VaultPathError as exc:
        raise HttpError(400, str(exc)) from None
    except FileNotFoundError:
        raise HttpError(404, 'note not found') from None

    data['backlinks'] = find_backlinks(request.auth, data['path'], data['title'])
    return Status(200, data)


def find_backlinks(user, path: str, title: str) -> list[dict]:
    """このノートを ``[[…]]`` で参照しているノートを探す。

    Obsidian の wikilink はノート名（frontmatter の title か、``.md`` を除いた
    ファイル名）で書かれるため、その両方を候補に照合する。検索範囲は ``user``
    のノートに限る。wikilink の解決先は ``.md`` だけなので、``.csv`` には
    backlink を返さない。

    :return: ``{'path': …, 'title': …}`` のリスト（自分自身は除く）。
    """
    if not path.endswith('.md'):
        return []
    filename = path.rsplit('/', 1)[-1]
    stem = filename[: -len('.md')] if filename.endswith('.md') else filename
    candidates = {name for name in (title, stem) if name}
    if not candidates:
        return []

    condition = Q()
    for name in candidates:
        condition |= Q(wikilinks__contains=[name])

    return list(
        Note.objects.filter(user=user)
        .filter(condition)
        .exclude(path=path)
        .order_by('path')
        .values('path', 'title')
    )


@router.get(
    '/resolve/', response={200: ResolveSchema, 400: ErrorSchema, 404: ErrorSchema, 409: ErrorSchema}
)
def resolve_wikilink(request, name: str):
    """``[[ノート名]]`` を実際のパスへ解決する。"""
    require_service(request)
    cleaned = (name or '').split('|', 1)[0].split('#', 1)[0].strip()
    if not cleaned:
        raise HttpError(400, 'name is required')

    note = resolve_note(request.auth, cleaned)
    if note is None:
        raise HttpError(404, 'note not found')
    return Status(200, {'path': note.path, 'title': note.title})


def resolve_note(user, name: str) -> Note | None:
    """タイトル完全一致 → ファイル名一致の順で 1 件に絞る。

    同名が複数あるときは Obsidian と同じく最も浅いパスを選ぶ。大文字小文字は
    区別しない。まず ``user`` の ``.md`` だけで探し、見つからないときに限って
    ``.csv`` へ落ちる（AI が台帳 CSV を ``[[ファイル名]]`` で引用するため。
    同名の ``.md`` があるときに CSV が勝つことはない）。

    ``[[エントリー先候補.csv]]`` のように拡張子付きで書かれた名前は、その拡張子の
    ファイルとして解決する（拡張子を二重に足して外さない）。

    :return: 見つかった :class:`~vault.models.Note`。無ければ ``None``。
    """
    for suffix in INDEXABLE_SUFFIXES:
        if name.lower().endswith(suffix):
            return _resolve_note_with_suffix(user, name[: -len(suffix)], suffix)
    for suffix in INDEXABLE_SUFFIXES:
        note = _resolve_note_with_suffix(user, name, suffix)
        if note is not None:
            return note
    return None


def _resolve_note_with_suffix(user, name: str, suffix: str) -> Note | None:
    owned = Note.objects.filter(user=user, path__endswith=suffix)
    by_title = list(owned.filter(title__iexact=name))
    if by_title:
        return min(by_title, key=lambda n: (n.path.count('/'), n.path))

    # ``[[40_Knowledge/AI/skills]]`` のようにフォルダ付きで書かれた link は、
    # vault root からのパス、またはフォルダ境界で切れた末尾パスとして照合する
    # （``Knowledge/skills`` のようにフォルダ名の途中からは一致させない）。
    lowered = f'{name.lower()}{suffix}'
    by_path = [
        note
        for note in owned.filter(path__iendswith=f'{name}{suffix}')
        if note.path.lower() == lowered or note.path.lower().endswith(f'/{lowered}')
    ]
    if by_path:
        return min(by_path, key=lambda n: (n.path.count('/'), n.path))
    return None


# ---------------------------------------------------------------------------
# 検索
# ---------------------------------------------------------------------------
@router.get('/search/', response={200: SearchResponseSchema, 400: ErrorSchema, 409: ErrorSchema})
def search_notes(request, q: str, limit: int = DEFAULT_SEARCH_LIMIT):
    """キーワード + 意味検索（RRF 融合）の結果を返す。"""
    service = require_service(request)
    if not q or not q.strip():
        raise HttpError(400, 'q is required')

    limit = max(1, min(limit, MAX_SEARCH_LIMIT))
    results = hybrid_search(service, q, limit=limit)
    # content はプロンプト用の内部フィールドなので API には出さない
    for item in results:
        item.pop('content', None)
    return Status(200, {'query': q, 'results': results})


# ---------------------------------------------------------------------------
# クイックメモ
# ---------------------------------------------------------------------------
@router.post(
    '/capture/',
    response={201: CaptureResultSchema, 400: ErrorSchema, 409: ErrorSchema, 502: ErrorSchema},
    throttle=vault_capture_throttle,
)
def capture_note(request, payload: CaptureInSchema):
    """Inbox に新規ノートを作り、commit・push する。"""
    service = require_service(request)
    try:
        with service.lock():
            # ロックを取るまでに設定が消えている / 変わっている可能性がある
            # （ロックファイルは消さない方針なので「取れた＝設定がある」ではない）
            service.reload_config()
            service.ensure_repo()
            try:
                service.pull()
            except VaultGitError as exc:
                # pull できなくてもローカル commit は作れる。push 時に再度試みる。
                logger.warning('pull before capture failed: %s', exc)
            result = service.create_inbox_note(payload.title, payload.body)
            _index_captured_note(service, result['path'])
    except VaultBusyError:
        raise HttpError(409, BUSY_DETAIL) from None
    except VaultNotConfiguredError:
        # ロック取得までの間に設定が消えた（アカウント削除など）
        raise HttpError(409, NOT_CONFIGURED_DETAIL) from None
    except VaultConfigError as exc:
        raise HttpError(400, str(exc)) from None
    except VaultPathError as exc:
        raise HttpError(400, str(exc)) from None
    except VaultPushError:
        raise HttpError(502, 'the note was committed locally but could not be pushed') from None
    except VaultGitError as exc:
        logger.warning('capture failed: %s', exc)
        raise HttpError(502, 'failed to write the note to the repository') from None
    except VaultError as exc:
        # .trash が symlink など、作業領域そのものの異常
        logger.error('capture failed on the vault workspace: %s', exc)
        raise HttpError(502, 'failed to write the note to the repository') from None

    return Status(201, result)


def _index_captured_note(service, path: str) -> None:
    """保存したメモを同期を待たずにキーワード検索へ出す。

    embedding は作らない（保存を OpenAI の応答待ちにしない）。次の sync の差分に
    このパスが乗り、欠けている embedding はそこで埋まる。索引に失敗しても
    メモ自体は commit 済みなので、保存は成功として返す。
    """
    try:
        index_paths(service, [path], embed=False)
    except Exception:
        logger.warning('failed to index the captured note; the next sync will retry')


# ---------------------------------------------------------------------------
# AI コンシェルジュ
# ---------------------------------------------------------------------------
@router.get('/chat/threads/', response={200: list[ThreadSummarySchema], 409: ErrorSchema})
def list_threads(request):
    """ログイン中ユーザーのスレッド一覧（更新の新しい順）。"""
    require_service(request)
    return Status(200, list(
        ChatThread.objects.filter(user=request.auth)
        .annotate(message_count=Count('messages'))
        .order_by('-updated_at')
    ))


@router.post('/chat/threads/', response={201: ThreadSummarySchema, 409: ErrorSchema})
def create_thread(request, payload: ThreadCreateSchema):
    """空のスレッドを作る。"""
    require_service(request)
    thread = ChatThread.objects.create(user=request.auth, title=(payload.title or '')[:200])
    return Status(201, {
        'id': thread.id,
        'title': thread.title,
        'created_at': thread.created_at,
        'updated_at': thread.updated_at,
        'message_count': 0,
    })


@router.get(
    '/chat/threads/{int:thread_id}/',
    response={200: ThreadDetailSchema, 404: ErrorSchema, 409: ErrorSchema},
)
def get_thread(request, thread_id: int):
    """スレッド 1 件を発言込みで返す。"""
    require_service(request)
    thread = get_object_or_404(ChatThread, id=thread_id, user=request.auth)
    return Status(200, {
        'id': thread.id,
        'title': thread.title,
        'created_at': thread.created_at,
        'updated_at': thread.updated_at,
        'messages': list(thread.messages.order_by('created_at', 'id')),
    })


@router.delete(
    '/chat/threads/{int:thread_id}/',
    response={204: None, 404: ErrorSchema, 409: ErrorSchema},
)
def delete_thread(request, thread_id: int):
    """スレッドを削除する（発言も cascade で消える）。"""
    require_service(request)
    thread = get_object_or_404(ChatThread, id=thread_id, user=request.auth)
    thread.delete()
    return Status(204, None)


@router.post('/chat/threads/{int:thread_id}/messages/', throttle=vault_chat_throttle)
def send_chat_message(request, thread_id: int, payload: ChatSendSchema):
    """質問を送り、vault を根拠にした返信を SSE でストリーミングする。

    回答の組み立て（検索・ツールのループ・Anthropic 呼び出し）は
    :func:`vault.ai_service.run_concierge` が持ち、ここはそのイベントを SSE に
    写して、完了後に assistant 発言を保存するだけにする。

    イベント形式:

    - ``data: {"sources": [...]}`` … 最初の検索の根拠（最初に 1 回）と、AI が
      実際に受け取った根拠をまとめたもの（``done`` の直前にもう 1 回）
    - ``data: {"tool": {...}}`` … ツール呼び出しの開始 / 完了（``id`` / ``name`` /
      ``status`` / ``label`` / ``detail``）
    - ``data: {"delta": "..."}`` … 返信テキストの断片
    - ``data: {"done": true, "message_id": N}`` … 完了（保存済み assistant の id）
    - ``data: {"error": "..."}`` … 失敗（内部情報は出さない）

    保存する ``ChatMessage.sources`` は最後の ``sources`` イベントと同じもの。
    """
    service = require_service(request)
    thread = get_object_or_404(ChatThread, id=thread_id, user=request.auth)

    question = payload.message
    ChatMessage.objects.create(thread=thread, role=ChatMessage.ROLE_USER, content=question)

    if not thread.title:
        thread.title = question.strip()[:TITLE_FROM_MESSAGE_CHARS]
        thread.save(update_fields=['title', 'updated_at'])

    def _sse(data: dict) -> str:
        return f'data: {json.dumps(data, ensure_ascii=False)}\n\n'

    def event_stream():
        chunks: list[str] = []
        sources: list[dict] = []
        try:
            for kind, data in run_concierge(service, thread, question):
                if kind == 'delta':
                    chunks.append(data)
                elif kind == 'sources':
                    sources = data
                yield _sse({kind: data})
        except Exception:
            logger.exception('AI chat streaming failed (thread=%s)', thread.id)
            yield _sse({'error': AI_ERROR_MESSAGE})
            return

        message = ChatMessage.objects.create(
            thread=thread,
            role=ChatMessage.ROLE_ASSISTANT,
            content=''.join(chunks),
            sources=sources,
        )
        thread.save(update_fields=['updated_at'])
        yield _sse({'done': True, 'message_id': message.id})

    response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'  # nginx でのバッファリングを無効化
    return response


@router.post(
    '/chat/threads/{int:thread_id}/messages/{int:message_id}/speech/',
    throttle=vault_speech_throttle,
)
def speak_chat_message(request, thread_id: int, message_id: int):
    """assistant 発言の読み上げ音声を返す（``audio/mpeg``）。

    音声は発言ごとに 1 回だけ ElevenLabs で合成し、``ChatMessage.audio`` に
    保存する。2 回目以降（および API キーを外した後）は保存済みの音声を返す。
    保存先は非公開ストレージで、URL では配信しない（この API が認可の境界）。

    - 404: 他人のスレッド、または assistant 以外の発言
    - 409: vault 未設定
    - 422: 記号だけなどで読み上げる本文が無い
    - 502: ElevenLabs が音声を返さなかった
    - 503: ``ELEVENLABS_API_KEY`` 未設定（保存済みの音声があれば返す）
    """
    require_service(request)
    message = get_object_or_404(
        ChatMessage,
        id=message_id,
        thread_id=thread_id,
        thread__user=request.auth,
        role=ChatMessage.ROLE_ASSISTANT,
    )

    if message.audio:
        try:
            return _audio_response(message.audio.open('rb'), cached=True)
        except FileNotFoundError:
            # DB には残っているがファイルが消えている（volume の入れ替えなど）。合成し直す
            logger.warning('chat audio missing on storage (message=%s)', message.id)

    if not speech_enabled():
        raise HttpError(503, SPEECH_NOT_CONFIGURED_DETAIL)

    text = speech_text(message.content)
    if not text:
        raise HttpError(422, SPEECH_EMPTY_DETAIL)

    try:
        audio = synthesize_speech(text)
    except SpeechNotConfiguredError:
        raise HttpError(503, SPEECH_NOT_CONFIGURED_DETAIL) from None
    except SpeechSynthesisError:
        raise HttpError(502, SPEECH_FAILED_DETAIL) from None

    # upload_to が発言 id からパスを決めるので、ここでの名前は拡張子だけ使われる
    try:
        message.audio.save(f'speech{AUDIO_SUFFIX}', ContentFile(audio), save=True)
    except OSError:
        logger.exception('Failed to save chat audio (message=%s)', message.id)
        raise HttpError(502, SPEECH_FAILED_DETAIL) from None
    return _audio_response(audio, cached=False)


def _audio_response(audio, *, cached: bool):
    """読み上げ音声の応答。``audio`` は bytes かファイルオブジェクト。

    ``X-Speech-Cached`` は保存済みを返したか（frontend は使わない。動作確認用）。
    """
    if isinstance(audio, bytes):
        response = HttpResponse(audio, content_type=AUDIO_CONTENT_TYPE)
    else:
        response = FileResponse(audio, content_type=AUDIO_CONTENT_TYPE)
    response['Cache-Control'] = 'private, no-store'
    response['X-Speech-Cached'] = 'true' if cached else 'false'
    return response


# ---------------------------------------------------------------------------
# 音声対話（ElevenLabs Agents。API_CONTRACT §5b）
# ---------------------------------------------------------------------------
@router.post(
    '/voice/sessions/',
    response={200: VoiceSessionSchema, 409: ErrorSchema, 502: ErrorSchema, 503: ErrorSchema},
    throttle=vault_voice_throttle,
)
def create_voice_session(request):
    """音声対話を 1 回始めるための接続情報を返す。

    ElevenLabs の会話トークンを**先に**取り、取れてから ``VoiceSession`` を
    発行する。順序を逆にすると、トークン取得に失敗するたびに使われない
    セッションが残る。

    - 409: vault 未設定
    - 502: ElevenLabs が会話トークンを返さなかった
    - 503: ``voice_enabled`` が false（3 つの設定のどれかが空）
    """
    require_service(request)
    if not voice_enabled():
        raise HttpError(503, VOICE_NOT_CONFIGURED_DETAIL)

    try:
        conversation_token = fetch_conversation_token()
    except VoiceNotConfiguredError:
        raise HttpError(503, VOICE_NOT_CONFIGURED_DETAIL) from None
    except VoiceSessionError:
        raise HttpError(502, VOICE_SESSION_FAILED_DETAIL) from None

    session = issue_session(request.auth)
    return Status(200, {
        'conversation_token': conversation_token,
        'vault_session': session.token,
        'expires_at': session.expires_at,
        'agent_id': settings.ELEVENLABS_AGENT_ID,
    })


@router.get(
    '/voice/credits/',
    response={200: VoiceCreditsSchema, 502: ErrorSchema, 503: ErrorSchema},
    throttle=vault_credits_throttle,
)
def get_voice_credits(request):
    """ElevenLabs の残クレジットを返す（API_CONTRACT §5b-3）。

    **``require_service`` を呼ばない**（契約）。読み上げ・音声対話の枠は
    サーバの API キーに紐づくもので vault とは無関係なので、vault 未設定の
    ユーザーにも返す。キャッシュもしない（会話直後の減り方を見るため）。

    - 502: ElevenLabs が残高を返さなかった
    - 503: ``ELEVENLABS_API_KEY`` 未設定（読み上げと同じ detail）
    """
    try:
        credits = fetch_credits()
    except SpeechNotConfiguredError:
        raise HttpError(503, SPEECH_NOT_CONFIGURED_DETAIL) from None
    except CreditsError:
        raise HttpError(502, CREDITS_UNAVAILABLE_DETAIL) from None
    return Status(200, credits)


@router.post(
    '/voice/tools/search/',
    auth=None,
    response={
        200: VoiceToolResponseSchema,
        400: ErrorSchema,
        401: ErrorSchema,
        404: ErrorSchema,
        409: ErrorSchema,
    },
)
def voice_tool_search(request, payload: VoiceToolSearchSchema):
    """Agent の検索ツールの Webhook（**JWT 認証なし**）。

    JWT が付かない代わりに、2 つの値で入口を絞る。

    - ``X-Vault-Tool-Secret`` … 呼び出し元が ElevenLabs であること
    - ``vault_session`` … どの利用者の vault を引くか

    検索は §5 のチャットと同じハイブリッド検索で、対象はセッションの持ち主の
    ノートだけ。他人のセッションから自分のノートは出ない。

    - 401: 共有秘密が無い / 一致しない
    - 404: ``vault_session`` が未知・失効・削除済み
    - 409: セッション発行後に vault 設定が消された
    """
    if not verify_tool_secret(request.headers.get(VOICE_TOOL_SECRET_HEADER)):
        raise HttpError(401, VOICE_INVALID_SECRET_DETAIL)

    session = resolve_session(payload.vault_session)
    if session is None:
        raise HttpError(404, VOICE_SESSION_NOT_FOUND_DETAIL)

    try:
        service = get_vault_service(session.user)
    except VaultNotConfiguredError:
        raise HttpError(409, NOT_CONFIGURED_DETAIL) from None
    except VaultConfigError as exc:
        raise HttpError(400, str(exc)) from None

    sources = retrieve_sources(service, payload.query, limit=settings.VOICE_TOOL_RESULT_LIMIT)
    results = tool_results(sources)
    return Status(200, {'results': results, 'count': len(results)})


# ---------------------------------------------------------------------------
# ユーザーごとの vault 設定（API_CONTRACT §7）
# ---------------------------------------------------------------------------
def serialize_config(config: VaultConfig | None) -> dict:
    """``VaultConfig`` を API_CONTRACT §7 の形にする。

    **秘密鍵は含めない。** 出すのは公開鍵と fingerprint、および clone の有無
    だけ。設定が無いユーザーには既定値を返す（frontend が初期表示に使う）。
    """
    if config is None:
        return {
            'configured': False,
            'repo_url': '',
            'branch': 'main',
            'git_author_name': DEFAULT_GIT_AUTHOR_NAME,
            'git_author_email': DEFAULT_GIT_AUTHOR_EMAIL,
            'inbox_dir': '00_Inbox',
            'index_exclude_dirs': default_index_exclude_dirs(),
            'github_blob_url': '',
            'deploy_key_public': '',
            'deploy_key_fingerprint': '',
            'has_deploy_key': False,
            'clone_present': False,
            'updated_at': None,
        }

    return {
        'configured': bool(config.repo_url),
        'repo_url': config.repo_url,
        'branch': config.branch,
        'git_author_name': config.git_author_name,
        'git_author_email': config.git_author_email,
        'inbox_dir': config.inbox_dir,
        'index_exclude_dirs': list(config.index_exclude_dirs or []),
        'github_blob_url': config.effective_github_blob_url,
        'deploy_key_public': config.deploy_key_public,
        'deploy_key_fingerprint': config.deploy_key_fingerprint,
        'has_deploy_key': config.has_deploy_key,
        'clone_present': (config.clone_dir / '.git').exists(),
        'updated_at': config.updated_at,
    }


@router.get('/config/', response=VaultConfigSchema)
def get_config(request):
    """ログイン中ユーザーの vault 設定を返す（秘密鍵は含まない）。"""
    return serialize_config(get_vault_config(request.auth))


@router.put(
    '/config/',
    response={
        200: VaultConfigSaveResultSchema,
        400: ErrorSchema,
        409: ErrorSchema,
        502: ErrorSchema,
    },
    throttle=vault_config_throttle,
)
def put_config(request, payload: VaultConfigInSchema):
    """設定を作成 / 更新する。

    ``repo_url`` か ``branch`` が変わったら、索引は旧リポジトリのものになるため
    clone と ``Note`` / ``NoteChunk`` / ``SyncState`` を捨てる（``reset: true``）。
    チャット履歴は残す。

    **ユーザーのロックを取ってから行う。** sync / capture と並走すると、実行中の
    作業ツリーを消してしまう。ロック中は 409。
    """
    try:
        repo_url = validate_repo_url(payload.repo_url)
        branch = validate_branch(payload.branch)
        inbox_dir = validate_inbox_dir(payload.inbox_dir)
        exclude_dirs = validate_exclude_dirs(payload.index_exclude_dirs)
        blob_url = validate_github_blob_url(payload.github_blob_url)
    except VaultConfigError as exc:
        raise HttpError(400, str(exc)) from None

    try:
        # ロックは atomic の外側。commit と on_commit の実削除までロックを
        # 保持する必要がある。**ATOMIC_REQUESTS は使っていない前提**で、
        # 有効化するとこの atomic が入れ子になり、実削除がロック解放後の
        # 外側の commit まで遅れて排他が破れる。
        with user_lock(request.auth), transaction.atomic():
            config = _locked_config(request.auth)
            blob_url = _drop_echoed_blob_url(blob_url, repo_url, config)
            try:
                author_name = resolve_author_field(
                    payload.git_author_name,
                    config.git_author_name if config else None,
                    DEFAULT_GIT_AUTHOR_NAME,
                    validate_git_author_name,
                )
                author_email = resolve_author_field(
                    payload.git_author_email,
                    config.git_author_email if config else None,
                    DEFAULT_GIT_AUTHOR_EMAIL,
                    validate_git_author_email,
                )
            except VaultConfigError as exc:
                raise HttpError(400, str(exc)) from None

            if config is None:
                config = VaultConfig(user=request.auth)
                needs_reset = False
            else:
                needs_reset = bool(config.repo_url) and (
                    config.repo_url != repo_url or config.branch != branch
                )

            moved = []
            if needs_reset:
                # 502 に落とすのは reset の失敗だけ。ここを広く囲むと、
                # 他の VaultError まで「作業領域を消せなかった」に化ける。
                try:
                    moved = reset_data(config)['moved']
                except VaultError as exc:
                    logger.error('failed to remove the vault workspace on reset: %s', exc)
                    raise HttpError(502, WORKSPACE_REMOVAL_FAILED_DETAIL) from None

            config.repo_url = repo_url
            config.branch = branch
            config.git_author_name = author_name
            config.git_author_email = author_email
            config.inbox_dir = inbox_dir
            config.index_exclude_dirs = exclude_dirs
            config.github_blob_url = blob_url
            try:
                config.save()
            except Exception:
                # DB がロールバックされるので、退避済みの clone / 鍵も元の場所へ戻す
                restore_staged(moved)
                raise
            body = {**serialize_config(config), 'reset': needs_reset}
    except VaultBusyError:
        raise HttpError(409, BUSY_DETAIL) from None

    return Status(200, body)


def _drop_echoed_blob_url(blob_url: str, repo_url: str, config: VaultConfig | None) -> str:
    """``GET`` が返した導出値の送り返しを「明示指定なし」に戻す。

    frontend は ``GET /config/`` の値をフォームに入れてそのまま ``PUT`` する。
    導出値をそのまま保存してしまうと、**あとで ``repo_url`` を変えても旧リポジトリ
    へのリンクが固定される**。新旧どちらの ``repo_url`` からの導出値とも一致
    しない場合だけ、利用者が意図して入れたテンプレートとして扱う。
    """
    if not blob_url:
        return ''

    derived = {default_github_blob_url(repo_url)}
    if config is not None and config.repo_url:
        derived.add(default_github_blob_url(config.repo_url))
    return '' if blob_url in derived else blob_url


def _locked_config(user) -> VaultConfig | None:
    """設定行を ``SELECT ... FOR UPDATE`` で取る（``transaction.atomic`` 内で使う）。

    ファイルロックはプロセス間の直列化にしか効かないので、複数の worker / ホストが
    同じ行を同時に書き換えないよう DB 側でも押さえる。
    """
    return VaultConfig.objects.select_for_update().filter(user=user).first()


@router.delete(
    '/config/',
    response={204: None, 409: ErrorSchema, 502: ErrorSchema},
    throttle=vault_config_throttle,
)
def delete_config(request):
    """設定・鍵・clone・索引を削除する（チャット履歴は残す）。

    ``PUT`` と同じくユーザーのロックの内側で行う。ロック中は 409。

    作業領域を退避できなかったときは **502 を返して設定行を残す**
    （トランザクションごとロールバックする）。設定だけ消してしまうと、
    ``<VAULT_DATA_DIR>/<user.id>/`` の平文 Deploy Key が持ち主不明のまま残る。
    削除後に作業領域が残っていた場合（signal 側の失敗を含む）も同じ扱いにする。
    """
    try:
        # ロックは atomic の外側。commit と on_commit の実削除までロックを
        # 保持する必要がある。**ATOMIC_REQUESTS は使っていない前提**で、
        # 有効化するとこの atomic が入れ子になり、実削除がロック解放後の
        # 外側の commit まで遅れて排他が破れる。
        with user_lock(request.auth), transaction.atomic():
            config = _locked_config(request.auth)
            if config is not None:
                # 502 に落とすのは退避の失敗だけに絞る
                try:
                    moved = reset_data(config)['moved']
                except VaultError as exc:
                    logger.error('failed to remove the vault workspace on delete: %s', exc)
                    raise HttpError(502, WORKSPACE_REMOVAL_FAILED_DETAIL) from None

                data_dir = config.data_dir
                config.delete()
                # signal 側は cascade を止めないために失敗を握りつぶす。ここで
                # 実際に消えたかを確かめ、残っていればロールバックする。
                if data_dir.exists():
                    logger.error('the vault workspace is still present after delete')
                    # DB を戻すので、退避済みの分も元の場所へ戻す（戻さないと
                    # 「行は残っているのに clone だけ .trash にある」になる）
                    restore_staged(moved)
                    raise HttpError(502, WORKSPACE_REMOVAL_FAILED_DETAIL)
    except VaultBusyError:
        raise HttpError(409, BUSY_DETAIL) from None

    return Status(204, None)


@router.post(
    '/config/deploy-key/',
    response={200: DeployKeySchema, 409: ErrorSchema},
    throttle=vault_config_throttle,
)
def create_deploy_key(request):
    """新しい ed25519 の Deploy Key を生成して保存する（既存の鍵は置き換え）。

    設定がまだ無ければ既定値の ``VaultConfig`` を作ってから鍵を付ける
    （``repo_url`` は空のまま）。応答に秘密鍵は含めない。

    鍵を差し替えると ``ssh/id_key`` も書き換わるため、git 操作と並走しないよう
    ユーザーのロックの内側で行う。ロック中は 409。
    """
    try:
        # ロックは atomic の外側。commit と on_commit の実削除までロックを
        # 保持する必要がある。**ATOMIC_REQUESTS は使っていない前提**で、
        # 有効化するとこの atomic が入れ子になり、実削除がロック解放後の
        # 外側の commit まで遅れて排他が破れる。
        with user_lock(request.auth), transaction.atomic():
            config = _locked_config(request.auth)
            if config is None:
                config = VaultConfig.objects.create(user=request.auth)

            result = generate_deploy_key(config)
            config.save(
                update_fields=[
                    'deploy_key_private_encrypted',
                    'deploy_key_public',
                    'deploy_key_fingerprint',
                    'updated_at',
                ]
            )
    except VaultBusyError:
        raise HttpError(409, BUSY_DETAIL) from None

    return Status(200, result)


@router.post(
    '/config/test/',
    response={200: ConnectionTestSchema, 400: ErrorSchema, 409: ErrorSchema},
    throttle=vault_config_throttle,
)
def test_config(request):
    """保存済みの設定と鍵で ``git ls-remote`` を実行して到達確認する。

    失敗しても 200 で ``ok: false`` を返す（``message`` は定型文のみ）。
    ``repo_url`` か鍵が無い場合だけ 400。鍵ファイルを書き出すのでユーザーの
    ロックの内側で行う（同期中は 409）。

    **ロック取得後に設定を読み直す。** ロック待ちの間に ``DELETE /config/`` が
    通っていると、古い config のまま作業領域を作り直して、消したはずの平文
    Deploy Key を ``.trash`` の外へ復活させてしまう。
    """
    config = get_vault_config(request.auth)
    if config is None or not config.repo_url:
        raise HttpError(400, 'repo_url is not configured')
    if not config.has_deploy_key:
        raise HttpError(400, 'deploy key is not configured')

    service = VaultService(config)
    try:
        with user_lock(request.auth):
            service.reload_config()
            if not service.config.has_deploy_key:
                raise HttpError(400, 'deploy key is not configured')
            return Status(200, service.test_connection())
    except VaultBusyError:
        raise HttpError(409, BUSY_DETAIL) from None
    except VaultNotConfiguredError:
        # ロック待ちの間に設定が消えた
        raise HttpError(409, NOT_CONFIGURED_DETAIL) from None
    except VaultConfigError as exc:
        raise HttpError(400, str(exc)) from None

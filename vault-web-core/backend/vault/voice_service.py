"""音声対話（ElevenLabs Agents）のセッションと検索結果整形（API_CONTRACT §5b）。

音声の送受信・音声認識・発話・回答生成は ElevenLabs の Agent が担うので、
このモジュールが持つのは次の 4 つだけ。

- **有効判定** … 3 つの設定（API キー・Agent ID・共有秘密）がそろっているか
- **セッションの発行と解決** … JWT を持たない Webhook を利用者に結びつける
- **接続トークンの取得** … API キーをブラウザに出さないための代理取得
- **検索結果の整形** … ハイブリッド検索の結果を読み上げ向けの形に落とす
- **残クレジットの取得** … 会話が分単位で減らす残高を、その場で読んで返す

HTTP の詳細（URL・ヘッダ・ステータス）はここで閉じ、API 層には例外
（:class:`VoiceNotConfiguredError` / :class:`VoiceSessionError` /
:class:`CreditsError`）だけを見せる。
Agent・ツール・secret の作成は運用時にしか使わないので
:mod:`vault.elevenlabs_admin` に分けてある。
"""

import hmac
import logging
import secrets
from datetime import UTC, datetime, timedelta

import httpx
from django.conf import settings
from django.utils import timezone

from .models import VoiceSession
from .speech_service import (
    ELEVENLABS_BASE_URL,
    SpeechNotConfiguredError,
    speech_enabled,
    speech_text,
)

logger = logging.getLogger('vault')

#: 接続 / 読み出しのタイムアウト（秒）。トークン取得は小さな JSON のやり取りなので
#: 読み上げ（合成の完了を待つ）より短くてよい。
REQUEST_TIMEOUT = httpx.Timeout(10.0, read=30.0)

#: ``secrets.token_urlsafe`` に渡すバイト数（結果は 43 文字前後）。
SESSION_TOKEN_BYTES = 32

#: 失効から何日たった行を掃除するか。失効直後に消さないのは、期限切れを
#: 「見つからない」ではなく「切れた」として扱える余地を残すため。
SESSION_SWEEP_DAYS = 1


class VoiceNotConfiguredError(RuntimeError):
    """音声対話の設定（API キー / Agent ID / 共有秘密）がそろっていない。"""


class VoiceSessionError(RuntimeError):
    """ElevenLabs が会話トークンを返さなかった（HTTP エラー・接続失敗・空の応答）。"""


class CreditsError(RuntimeError):
    """ElevenLabs が残高を返さなかった（HTTP エラー・接続失敗・項目の欠け）。"""


def voice_enabled() -> bool:
    """音声対話が使えるか（3 つの設定がすべて非空か）。

    どれか 1 つでも欠けると会話は成立しない（キーが無ければトークンを取れず、
    Agent ID が無ければ繋ぐ先が無く、共有秘密が無ければ Webhook を信用できない）
    ので、まとめて 1 つの真偽値にする。
    """
    return bool(
        settings.ELEVENLABS_API_KEY and settings.ELEVENLABS_AGENT_ID and settings.VOICE_TOOL_SECRET
    )


def issue_session(user) -> VoiceSession:
    """会話 1 回分の使い捨てセッションを発行する。

    ついでに十分に古い失効済みセッションを削除する（発行のたびに行が増える
    だけのテーブルにしないため）。掃除の失敗で発行を止めたくないので、
    削除は同じ呼び出しの中で軽く済ませる。

    :param user: セッションの持ち主。
    :return: 保存済みの :class:`~vault.models.VoiceSession`。
    """
    now = timezone.now()
    VoiceSession.objects.filter(expires_at__lt=now - timedelta(days=SESSION_SWEEP_DAYS)).delete()
    return VoiceSession.objects.create(
        user=user,
        token=secrets.token_urlsafe(SESSION_TOKEN_BYTES),
        expires_at=now + timedelta(minutes=settings.VOICE_SESSION_TTL_MINUTES),
    )


def resolve_session(token: str) -> VoiceSession | None:
    """``vault_session`` から持ち主のセッションを引く。

    未知・失効・削除済みはすべて ``None``（API 層は区別せず 404 にする。
    どれなのかを返すと、総当たりで有効なトークンを探す手掛かりになる）。

    :param token: Webhook の body で送られてきた値。
    :return: 有効な :class:`~vault.models.VoiceSession`。無ければ ``None``。
    """
    if not token:
        return None
    return (
        VoiceSession.objects.select_related('user')
        .filter(token=token, expires_at__gt=timezone.now())
        .first()
    )


def verify_tool_secret(header_value: str | None) -> bool:
    """``X-Vault-Tool-Secret`` が設定値と一致するか（定数時間比較）。

    Webhook には JWT が付かないので、これが「呼び出し元は ElevenLabs か」を
    確かめる唯一の材料になる。**設定が空なら常に False**（未設定のまま
    Webhook を開けてしまわないよう、素通しにはしない）。
    """
    expected = settings.VOICE_TOOL_SECRET
    if not expected or not header_value:
        return False
    return hmac.compare_digest(header_value, expected)


def fetch_conversation_token() -> str:
    """Agent の WebRTC 会話トークンを ElevenLabs から取得する。

    ブラウザに API キーを渡さないための代理取得。取れたトークンは短命で、
    frontend は受け取ったらすぐ接続に使う。

    :return: ``token`` の文字列。
    :raises VoiceNotConfiguredError: API キーか Agent ID が未設定。
    :raises VoiceSessionError: ElevenLabs が 2xx 以外を返した、接続に失敗した、
        または ``token`` の無い応答を返した。
    """
    if not settings.ELEVENLABS_API_KEY or not settings.ELEVENLABS_AGENT_ID:
        raise VoiceNotConfiguredError('ELEVENLABS_API_KEY / ELEVENLABS_AGENT_ID are not set')

    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
            response = client.get(
                f'{ELEVENLABS_BASE_URL}/convai/conversation/token',
                params={'agent_id': settings.ELEVENLABS_AGENT_ID},
                headers={'xi-api-key': settings.ELEVENLABS_API_KEY},
            )
    except httpx.HTTPError as exc:
        logger.exception('elevenlabs conversation token request failed')
        raise VoiceSessionError('could not reach ElevenLabs') from exc

    if response.status_code >= 400:
        logger.error(
            'elevenlabs conversation token returned %s: %s',
            response.status_code,
            response.text[:500],
        )
        raise VoiceSessionError(f'ElevenLabs returned HTTP {response.status_code}')

    try:
        token = (response.json() or {}).get('token')
    except ValueError as exc:
        logger.error('elevenlabs conversation token returned a non-JSON body')
        raise VoiceSessionError('ElevenLabs returned an unreadable body') from exc

    if not token:
        logger.error('elevenlabs conversation token response has no token')
        raise VoiceSessionError('ElevenLabs returned no conversation token')
    return token


#: 残高の応答から必ず読む項目。1 つでも欠けたら :class:`CreditsError` にする
#: （欠けたまま 0 を返すと「使い切った」と見分けが付かない）。
CREDITS_FIELDS = ('tier', 'character_count', 'character_limit', 'next_character_count_reset_unix')


def fetch_credits() -> dict:
    """ElevenLabs のクレジット残高を読む（API_CONTRACT §5b-3）。

    キーは読み上げ（``vault.speech_service``）と同じものなので、**有効判定も
    speech のものを使う**（:func:`~vault.speech_service.speech_enabled`）。
    Agent ID も共有秘密も要らないため、音声対話が未設定でも残高は読める。

    値は ``ELEVENLABS_API_KEY`` の枠（= 運用者の枠）の残高で、利用者ごとには
    分かれない。**キャッシュしない**のは、会話の直後に「今ので何クレジット
    減ったか」を見るための API だから（古い値を返すと用を成さない）。

    **責務境界**: ここが返すのは**残高だけ**。会話 1 回ごとの費用は会話の詳細
    API（``/v1/convai/conversations/{id}``）の ``metadata.cost`` にあり、この
    モジュールでは扱わない。

    :return: ``tier`` / ``used`` / ``limit`` / ``remaining`` / ``resets_at``
        （``resets_at`` は UTC の aware ``datetime``）。
    :raises SpeechNotConfiguredError: ``ELEVENLABS_API_KEY`` が未設定。
    :raises CreditsError: ElevenLabs が 2xx 以外を返した、接続に失敗した、
        または残高の項目が欠けた応答を返した。
    """
    if not speech_enabled():
        raise SpeechNotConfiguredError('ELEVENLABS_API_KEY is not set')

    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
            response = client.get(
                f'{ELEVENLABS_BASE_URL}/user/subscription',
                headers={'xi-api-key': settings.ELEVENLABS_API_KEY},
            )
    except httpx.HTTPError as exc:
        logger.exception('elevenlabs subscription request failed')
        raise CreditsError('could not reach ElevenLabs') from exc

    if response.status_code >= 400:
        logger.error(
            'elevenlabs subscription returned %s: %s', response.status_code, response.text[:500]
        )
        raise CreditsError(f'ElevenLabs returned HTTP {response.status_code}')

    try:
        payload = response.json()
    except ValueError as exc:
        logger.error('elevenlabs subscription returned a non-JSON body')
        raise CreditsError('ElevenLabs returned an unreadable body') from exc

    if not isinstance(payload, dict):
        logger.error('elevenlabs subscription returned an unexpected body')
        raise CreditsError('ElevenLabs returned an unexpected body')

    missing = [field for field in CREDITS_FIELDS if payload.get(field) is None]
    if missing:
        logger.error('elevenlabs subscription response is missing %s', ', '.join(missing))
        raise CreditsError('ElevenLabs returned no credit balance')

    try:
        used = int(payload['character_count'])
        limit = int(payload['character_limit'])
        resets_at = datetime.fromtimestamp(int(payload['next_character_count_reset_unix']), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        logger.error('elevenlabs subscription response has unreadable values')
        raise CreditsError('ElevenLabs returned unreadable credit values') from exc

    return {
        'tier': str(payload['tier']),
        'used': used,
        'limit': limit,
        # 使い切った直後は used > limit の応答が返りうるので、残りは負にしない
        'remaining': max(limit - used, 0),
        'resets_at': resets_at,
    }


def tool_results(sources: list[dict]) -> list[dict]:
    """ハイブリッド検索の結果を Agent の検索ツールが返す形にする。

    Agent はこの内容を**声で**読み上げるので、Markdown の記号は
    :func:`~vault.speech_service.speech_text` で落とし、``VOICE_TOOL_EXCERPT_CHARS``
    を超える分は文末で切る。``heading`` は wikilink と同じ理由で ``#`` を外した
    見出しテキストにする（読み上げに記号を混ぜない）。

    :param sources: :func:`~vault.ai_service.retrieve_sources` の結果。
    :return: ``note`` / ``heading`` / ``excerpt`` / ``path`` を持つ dict のリスト。
    """
    results = []
    for source in sources:
        heading = (source.get('heading') or '').lstrip('#').strip()
        results.append(
            {
                'note': source['title'],
                'heading': heading or None,
                'excerpt': speech_text(
                    source.get('content') or '', max_chars=settings.VOICE_TOOL_EXCERPT_CHARS
                ),
                'path': source['path'],
            }
        )
    return results

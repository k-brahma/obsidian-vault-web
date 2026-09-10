"""音声対話（ElevenLabs Agents）のセッションと検索結果整形を検証する。

ElevenLabs には接続しない（``httpx.MockTransport`` で応答を差し替える）。
"""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from django.utils import timezone

from vault import voice_service
from vault.models import VoiceSession
from vault.speech_service import SpeechNotConfiguredError
from vault.voice_service import (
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


@pytest.fixture
def voice_settings(settings):
    """音声対話が有効になる 3 つの設定を入れる（conftest は空にしている）。"""
    settings.ELEVENLABS_API_KEY = 'xi-test'
    settings.ELEVENLABS_AGENT_ID = 'agent-test'
    settings.VOICE_TOOL_SECRET = 'tool-secret'
    return settings


@pytest.fixture
def elevenlabs(voice_settings, monkeypatch):
    """会話トークン取得の HTTP を捕まえて、指定した応答を返す。

    ``calls`` に送られたリクエストが溜まり、``respond`` を差し替えると応答を
    変えられる（``test_speech_service`` と同じ形）。
    """

    class Recorder:
        calls: list[httpx.Request] = []

        @staticmethod
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'token': 'tok-1', 'conversation_id': 'conv-1'})

    def handler(request: httpx.Request) -> httpx.Response:
        Recorder.calls.append(request)
        return Recorder.respond(request)

    original = httpx.Client

    def client_factory(**kwargs):
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(voice_service.httpx, 'Client', client_factory)
    return Recorder


#: ElevenLabs ``GET /v1/user/subscription`` の応答（架空の値）。
SUBSCRIPTION = {
    'tier': 'starter',
    'character_count': 10150,
    'character_limit': 30000,
    'next_character_count_reset_unix': 1791660238,
}


@pytest.fixture
def elevenlabs_credits(voice_settings, monkeypatch):
    """残高取得の HTTP を捕まえて、指定した応答を返す（``elevenlabs`` と同じ形）。"""

    class Recorder:
        calls: list[httpx.Request] = []

        @staticmethod
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=dict(SUBSCRIPTION))

    def handler(request: httpx.Request) -> httpx.Response:
        Recorder.calls.append(request)
        return Recorder.respond(request)

    original = httpx.Client

    def client_factory(**kwargs):
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(voice_service.httpx, 'Client', client_factory)
    return Recorder


class TestVoiceServiceVoiceEnabled:
    @pytest.mark.parametrize(
        'api_key,agent_id,tool_secret',
        [
            ('', 'agent-test', 'tool-secret'),
            ('xi-test', '', 'tool-secret'),
            ('xi-test', 'agent-test', ''),
            ('', '', ''),
        ],
    )
    def test_is_false_when_any_setting_is_missing(self, settings, api_key, agent_id, tool_secret):
        """3 つのうち 1 つでも欠ければ無効になることを確認する。"""
        settings.ELEVENLABS_API_KEY = api_key
        settings.ELEVENLABS_AGENT_ID = agent_id
        settings.VOICE_TOOL_SECRET = tool_secret

        assert voice_enabled() is False

    def test_is_true_when_all_three_are_set(self, voice_settings):
        """3 つそろえば有効になることを確認する。"""
        assert voice_enabled() is True


class TestVoiceServiceIssueSession:
    def test_creates_a_session_for_the_user(self, user, voice_settings):
        """呼び出したユーザーに紐づくセッションを保存することを確認する。"""
        session = issue_session(user)

        assert VoiceSession.objects.get(pk=session.pk).user_id == user.id

    def test_token_is_long_and_unique(self, user, voice_settings):
        """トークンが十分に長く、毎回違う値になることを確認する。"""
        tokens = {issue_session(user).token for _ in range(3)}

        assert len(tokens) == 3
        assert all(len(token) >= 32 for token in tokens)

    def test_expires_after_the_configured_ttl(self, user, voice_settings):
        """失効時刻が VOICE_SESSION_TTL_MINUTES 後になることを確認する。"""
        voice_settings.VOICE_SESSION_TTL_MINUTES = 30
        before = timezone.now()

        session = issue_session(user)

        assert session.expires_at - before >= timedelta(minutes=29, seconds=59)
        assert session.expires_at - before <= timedelta(minutes=30, seconds=1)

    def test_sweeps_long_expired_sessions(self, user, voice_settings):
        """失効から 1 日以上たった行を掃除することを確認する。"""
        stale = VoiceSession.objects.create(
            user=user, token='stale', expires_at=timezone.now() - timedelta(days=2)
        )

        issue_session(user)

        assert not VoiceSession.objects.filter(pk=stale.pk).exists()

    def test_keeps_recently_expired_sessions(self, user, voice_settings):
        """失効直後の行は掃除の対象にしないことを確認する。"""
        recent = VoiceSession.objects.create(
            user=user, token='recent', expires_at=timezone.now() - timedelta(minutes=5)
        )

        issue_session(user)

        assert VoiceSession.objects.filter(pk=recent.pk).exists()


class TestVoiceServiceResolveSession:
    def test_returns_the_session_and_its_user(self, user, voice_settings):
        """有効なトークンから持ち主つきのセッションを引けることを確認する。"""
        issued = issue_session(user)

        resolved = resolve_session(issued.token)

        assert resolved is not None
        assert resolved.user == user

    def test_returns_none_for_an_expired_token(self, user, voice_settings):
        """失効したトークンは None になることを確認する。"""
        VoiceSession.objects.create(
            user=user, token='expired', expires_at=timezone.now() - timedelta(minutes=1)
        )

        assert resolve_session('expired') is None

    def test_returns_none_for_an_unknown_token(self, db):
        """未知のトークンは None になることを確認する。"""
        assert resolve_session('nope') is None

    def test_returns_none_for_an_empty_token(self, db):
        """空文字は DB を引かずに None になることを確認する。"""
        assert resolve_session('') is None


class TestVoiceServiceVerifyToolSecret:
    def test_accepts_the_configured_secret(self, voice_settings):
        """設定値と一致するヘッダを受け入れることを確認する。"""
        assert verify_tool_secret('tool-secret') is True

    def test_rejects_a_different_secret(self, voice_settings):
        """値が違えば拒否することを確認する。"""
        assert verify_tool_secret('tool-secre') is False

    def test_rejects_a_missing_header(self, voice_settings):
        """ヘッダが無ければ拒否することを確認する。"""
        assert verify_tool_secret(None) is False

    def test_rejects_everything_when_not_configured(self, settings):
        """設定が空なら（空ヘッダでも）常に拒否することを確認する。"""
        settings.VOICE_TOOL_SECRET = ''

        assert verify_tool_secret('') is False
        assert verify_tool_secret('anything') is False


class TestVoiceServiceFetchConversationToken:
    def test_raises_when_not_configured(self, settings):
        """キーか Agent ID が無ければ HTTP を送らずに例外にすることを確認する。"""
        settings.ELEVENLABS_API_KEY = ''
        settings.ELEVENLABS_AGENT_ID = ''

        with pytest.raises(VoiceNotConfiguredError):
            fetch_conversation_token()

    def test_requests_the_token_for_the_configured_agent(self, elevenlabs):
        """agent_id と API キーを付けてトークンを取りに行くことを確認する。"""
        token = fetch_conversation_token()

        assert token == 'tok-1'
        request = elevenlabs.calls[-1]
        assert request.method == 'GET'
        assert request.url.path == '/v1/convai/conversation/token'
        assert request.url.params['agent_id'] == 'agent-test'
        assert request.headers['xi-api-key'] == 'xi-test'

    def test_raises_on_http_error(self, elevenlabs):
        """ElevenLabs が 4xx を返したら例外にすることを確認する。"""
        elevenlabs.respond = staticmethod(
            lambda request: httpx.Response(401, json={'detail': 'invalid api key'})
        )

        with pytest.raises(VoiceSessionError):
            fetch_conversation_token()

    def test_raises_on_connection_error(self, elevenlabs):
        """接続できなければ例外にすることを確認する。"""

        def _fail(request):
            raise httpx.ConnectError('boom', request=request)

        elevenlabs.respond = staticmethod(_fail)

        with pytest.raises(VoiceSessionError):
            fetch_conversation_token()

    def test_raises_when_the_token_is_missing(self, elevenlabs):
        """200 でも token が無ければ例外にすることを確認する。"""
        elevenlabs.respond = staticmethod(lambda request: httpx.Response(200, json={}))

        with pytest.raises(VoiceSessionError):
            fetch_conversation_token()

    def test_raises_on_a_non_json_body(self, elevenlabs):
        """JSON でない本文が返ったら例外にすることを確認する。"""
        elevenlabs.respond = staticmethod(lambda request: httpx.Response(200, content=b'<html>'))

        with pytest.raises(VoiceSessionError):
            fetch_conversation_token()


class TestVoiceServiceFetchCredits:
    def test_raises_when_the_api_key_is_missing(self, settings):
        """キーが無ければ HTTP を送らず SpeechNotConfiguredError にすることを確認する。"""
        settings.ELEVENLABS_API_KEY = ''

        with pytest.raises(SpeechNotConfiguredError):
            fetch_credits()

    def test_reads_the_subscription_endpoint_with_the_api_key(self, elevenlabs_credits):
        """xi-api-key を付けて /v1/user/subscription を GET することを確認する。"""
        fetch_credits()

        request = elevenlabs_credits.calls[-1]
        assert request.method == 'GET'
        assert request.url.path == '/v1/user/subscription'
        assert request.headers['xi-api-key'] == 'xi-test'

    def test_returns_the_contract_shape(self, elevenlabs_credits):
        """契約どおりの 5 項目を返すことを確認する。"""
        credits = fetch_credits()

        assert set(credits) == {'tier', 'used', 'limit', 'remaining', 'resets_at'}
        assert credits['tier'] == 'starter'
        assert credits['used'] == 10150
        assert credits['limit'] == 30000
        assert credits['remaining'] == 19850

    def test_converts_the_reset_to_an_aware_utc_datetime(self, elevenlabs_credits):
        """next_character_count_reset_unix を UTC の aware datetime にすることを確認する。"""
        resets_at = fetch_credits()['resets_at']

        assert resets_at == datetime(2026, 10, 10, 19, 23, 58, tzinfo=UTC)
        assert resets_at.tzinfo is not None
        assert resets_at.utcoffset() == timedelta(0)

    def test_remaining_is_never_negative(self, elevenlabs_credits):
        """使用量が上限を超えていても remaining が負にならないことを確認する。"""
        elevenlabs_credits.respond = staticmethod(
            lambda request: httpx.Response(
                200, json={**SUBSCRIPTION, 'character_count': 30500, 'character_limit': 30000}
            )
        )

        assert fetch_credits()['remaining'] == 0

    def test_reports_a_zero_balance_without_confusing_it_with_a_missing_field(
        self, elevenlabs_credits
    ):
        """使用量 0 は「項目が無い」と混同せずそのまま返すことを確認する。"""
        elevenlabs_credits.respond = staticmethod(
            lambda request: httpx.Response(200, json={**SUBSCRIPTION, 'character_count': 0})
        )

        credits = fetch_credits()

        assert credits['used'] == 0
        assert credits['remaining'] == 30000

    def test_raises_on_http_error(self, elevenlabs_credits):
        """ElevenLabs が 4xx を返したら CreditsError にすることを確認する。"""
        elevenlabs_credits.respond = staticmethod(
            lambda request: httpx.Response(401, json={'detail': 'invalid api key'})
        )

        with pytest.raises(CreditsError):
            fetch_credits()

    def test_raises_on_connection_error(self, elevenlabs_credits):
        """接続できなければ CreditsError にすることを確認する。"""

        def _fail(request):
            raise httpx.ConnectError('boom', request=request)

        elevenlabs_credits.respond = staticmethod(_fail)

        with pytest.raises(CreditsError):
            fetch_credits()

    @pytest.mark.parametrize(
        'field', ['tier', 'character_count', 'character_limit', 'next_character_count_reset_unix']
    )
    def test_raises_when_a_field_is_missing(self, elevenlabs_credits, field):
        """200 でも必要な項目が欠けていれば CreditsError にすることを確認する。"""
        payload = {key: value for key, value in SUBSCRIPTION.items() if key != field}
        elevenlabs_credits.respond = staticmethod(lambda request: httpx.Response(200, json=payload))

        with pytest.raises(CreditsError):
            fetch_credits()

    def test_raises_on_an_unreadable_number(self, elevenlabs_credits):
        """数値として読めない値が来たら CreditsError にすることを確認する。"""
        elevenlabs_credits.respond = staticmethod(
            lambda request: httpx.Response(200, json={**SUBSCRIPTION, 'character_limit': 'many'})
        )

        with pytest.raises(CreditsError):
            fetch_credits()

    def test_raises_on_a_non_json_body(self, elevenlabs_credits):
        """JSON でない本文が返ったら CreditsError にすることを確認する。"""
        elevenlabs_credits.respond = staticmethod(
            lambda request: httpx.Response(200, content=b'<html>')
        )

        with pytest.raises(CreditsError):
            fetch_credits()

    def test_raises_on_a_json_body_that_is_not_an_object(self, elevenlabs_credits):
        """object でない JSON（配列など）でも CreditsError にすることを確認する。"""
        elevenlabs_credits.respond = staticmethod(lambda request: httpx.Response(200, json=[]))

        with pytest.raises(CreditsError):
            fetch_credits()


class TestVoiceServiceToolResults:
    def _source(self, **overrides):
        source = {
            'path': '40_Knowledge/sample.md',
            'title': 'サンプル知識',
            'heading': '## 使い方',
            'content': 'beta の説明。',
        }
        source.update(overrides)
        return source

    def test_returns_the_contract_shape(self, voice_settings):
        """契約どおり note / heading / excerpt / path だけを返すことを確認する。"""
        result = tool_results([self._source()])[0]

        assert set(result) == {'note', 'heading', 'excerpt', 'path'}
        assert result['note'] == 'サンプル知識'
        assert result['path'] == '40_Knowledge/sample.md'

    def test_strips_markdown_hashes_from_the_heading(self, voice_settings):
        """見出しの # を落として読み上げ向けにすることを確認する。"""
        assert tool_results([self._source()])[0]['heading'] == '使い方'

    def test_heading_is_none_when_absent(self, voice_settings):
        """見出しが無ければ None を返すことを確認する。"""
        assert tool_results([self._source(heading=None)])[0]['heading'] is None

    def test_excerpt_drops_markdown_decorations(self, voice_settings):
        """抜粋から Markdown の記号を落とすことを確認する。"""
        source = self._source(content='## 要点\n\n- **重要** な点。')

        assert tool_results([source])[0]['excerpt'] == '要点\n重要 な点。'

    def test_excerpt_is_truncated_at_a_sentence_boundary(self, voice_settings):
        """VOICE_TOOL_EXCERPT_CHARS を超える抜粋は文末で切ることを確認する。"""
        voice_settings.VOICE_TOOL_EXCERPT_CHARS = 13
        source = self._source(content='一文目です。二文目です。三文目です。')

        assert tool_results([source])[0]['excerpt'] == '一文目です。二文目です。'

    def test_returns_an_empty_list_for_no_sources(self, voice_settings):
        """検索結果が無ければ空リストを返すことを確認する。"""
        assert tool_results([]) == []

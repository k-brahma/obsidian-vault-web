"""``manage.py setup_voice_agent`` の作成 / 更新の分岐を検証する。

ElevenLabs には接続しない（``httpx.MockTransport`` で workspace の中身を
模擬し、送られたリクエストを記録する）。**キーや共有秘密の値が stdout に
出ないこと**もここで確認する。
"""

import json
from io import StringIO

import httpx
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from vault import elevenlabs_admin
from vault.management.commands.setup_voice_agent import build_agent_body, build_tool_config

TOOL_URL = 'https://example.test/api/vault/voice/tools/search/'


@pytest.fixture
def voice_settings(settings):
    """コマンドが要求する設定をそろえる（Agent ID は既定で未設定＝新規作成）。"""
    settings.ELEVENLABS_API_KEY = 'xi-test'
    settings.ELEVENLABS_AGENT_ID = ''
    settings.VOICE_TOOL_SECRET = 'shared-value'
    settings.ELEVENLABS_VOICE_ID = 'voice-1'
    settings.ELEVENLABS_MODEL_ID = 'model-1'
    settings.VOICE_AGENT_LLM = 'gemini-2.5-flash'
    settings.VOICE_MAX_DURATION_SECONDS = 300
    return settings


@pytest.fixture
def workspace(voice_settings, monkeypatch):
    """ElevenLabs workspace を模擬する。

    ``existing`` を書き換えると「すでに登録済み」の状態を作れる。送られた
    リクエストは ``calls`` に (method, path, body) で溜まる。
    """

    class Workspace:
        existing = {'secrets': [], 'tools': [], 'agents': []}
        calls: list[tuple[str, str, dict]] = []

        @classmethod
        def paths(cls):
            return [path for _, path, _ in cls.calls]

        @classmethod
        def body_for(cls, method, path):
            return next(b for m, p, b in cls.calls if m == method and p == path)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        Workspace.calls.append((request.method, path, body))

        if request.method == 'GET' and path == '/v1/convai/secrets':
            return httpx.Response(200, json={'secrets': Workspace.existing['secrets']})
        if request.method == 'GET' and path == '/v1/convai/tools':
            return httpx.Response(200, json={'tools': Workspace.existing['tools']})
        if request.method == 'GET' and path == '/v1/convai/agents':
            return httpx.Response(200, json={'agents': Workspace.existing['agents']})
        if path.startswith('/v1/convai/secrets'):
            created = request.method == 'POST'
            return httpx.Response(
                200, json={'secret_id': 'sec-new' if created else path.rsplit('/', 1)[-1]}
            )
        if path.startswith('/v1/convai/tools'):
            created = request.method == 'POST'
            return httpx.Response(
                200, json={'id': 'tool-new' if created else path.rsplit('/', 1)[-1]}
            )
        if path == '/v1/convai/agents/create':
            return httpx.Response(200, json={'agent_id': 'agent-new'})
        if path.startswith('/v1/convai/agents/'):
            return httpx.Response(200, json={'agent_id': path.rsplit('/', 1)[-1]})
        return httpx.Response(404, json={'detail': 'unexpected'})

    original = httpx.Client

    def client_factory(**kwargs):
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(elevenlabs_admin.httpx, 'Client', client_factory)
    return Workspace


def run(**options) -> str:
    """コマンドを実行して stdout を返す。"""
    out = StringIO()
    call_command('setup_voice_agent', '--tool-url', TOOL_URL, stdout=out, **options)
    return out.getvalue()


class TestSetupVoiceAgentCommandCreate:
    def test_creates_secret_tool_and_agent(self, workspace):
        """workspace が空なら 3 つとも新規作成することを確認する。"""
        output = run()

        assert '/v1/convai/agents/create' in workspace.paths()
        assert 'secret created: sec-new' in output
        assert 'tool created: tool-new' in output
        assert 'agent created: agent-new' in output

    def test_prints_the_new_agent_id_for_the_env_file(self, workspace):
        """新規作成時は .env に書く行を表示することを確認する。"""
        assert 'ELEVENLABS_AGENT_ID=agent-new' in run()

    def test_never_prints_secrets(self, workspace):
        """API キーや共有秘密の値は表示しないことを確認する。"""
        output = run()

        assert 'shared-value' not in output
        assert 'xi-test' not in output

    def test_sends_the_secret_value_only_to_elevenlabs(self, workspace):
        """共有秘密は secret 作成のリクエストだけに載ることを確認する。"""
        run()

        assert workspace.body_for('POST', '/v1/convai/secrets') == {
            'type': 'new',
            'name': 'vault-web-tool-secret',
            'value': 'shared-value',
        }

    def test_tool_references_the_secret_by_id(self, workspace):
        """ツールのヘッダが値ではなく secret_id を参照することを確認する。"""
        run()

        schema = workspace.body_for('POST', '/v1/convai/tools')['tool_config']['api_schema']
        assert schema['request_headers'] == {'X-Vault-Tool-Secret': {'secret_id': 'sec-new'}}
        assert schema['url'] == TOOL_URL
        assert schema['method'] == 'POST'

    def test_agent_uses_the_created_tool(self, workspace):
        """Agent の prompt が作成したツールの id を参照することを確認する。"""
        run()

        body = workspace.body_for('POST', '/v1/convai/agents/create')
        assert body['conversation_config']['agent']['prompt']['tool_ids'] == ['tool-new']

    def test_options_override_the_settings_defaults(self, workspace):
        """--llm と --voice-id が settings の既定を上書きすることを確認する。"""
        run(llm='gpt-4o-mini', voice_id='voice-9')

        config = workspace.body_for('POST', '/v1/convai/agents/create')['conversation_config']
        assert config['agent']['prompt']['llm'] == 'gpt-4o-mini'
        assert config['tts']['voice_id'] == 'voice-9'


class TestSetupVoiceAgentCommandUpdate:
    @pytest.fixture
    def populated(self, workspace, voice_settings):
        """secret・ツール・Agent がすでに登録済みの workspace。"""
        workspace.existing = {
            'secrets': [{'secret_id': 'sec-1', 'name': 'vault-web-tool-secret'}],
            'tools': [{'id': 'tool-1', 'tool_config': {'name': 'search_vault'}}],
            'agents': [{'agent_id': 'agent-1', 'name': 'vault-web concierge'}],
        }
        voice_settings.ELEVENLABS_AGENT_ID = 'agent-1'
        return workspace

    def test_updates_all_three_in_place(self, populated):
        """すでにあるものは作り直さず更新することを確認する。"""
        output = run()

        assert 'secret updated: sec-1' in output
        assert 'tool updated: tool-1' in output
        assert 'agent updated: agent-1' in output
        assert '/v1/convai/agents/create' not in populated.paths()

    def test_patches_the_existing_resources(self, populated):
        """PATCH の宛先が既存の id になることを確認する。"""
        run()

        patched = [path for method, path, _ in populated.calls if method == 'PATCH']
        assert patched == [
            '/v1/convai/secrets/sec-1',
            '/v1/convai/tools/tool-1',
            '/v1/convai/agents/agent-1',
        ]

    def test_refreshes_the_secret_value(self, populated):
        """既存 secret の値を現在の VOICE_TOOL_SECRET に更新することを確認する。"""
        run()

        assert populated.body_for('PATCH', '/v1/convai/secrets/sec-1') == {
            'type': 'update',
            'name': 'vault-web-tool-secret',
            'value': 'shared-value',
        }

    def test_does_not_print_the_env_line_on_update(self, populated):
        """更新時は .env に書く行を出さないことを確認する。"""
        assert 'ELEVENLABS_AGENT_ID=' not in run()

    def test_finds_the_agent_by_name_without_the_setting(self, populated, voice_settings):
        """ELEVENLABS_AGENT_ID 未設定でも名前で既存 Agent を見つけることを確認する。"""
        voice_settings.ELEVENLABS_AGENT_ID = ''

        output = run()

        assert 'agent updated: agent-1' in output
        assert '/v1/convai/agents/create' not in populated.paths()


class TestSetupVoiceAgentCommandValidation:
    def test_requires_the_api_key(self, voice_settings):
        """ELEVENLABS_API_KEY が無ければ CommandError にすることを確認する。"""
        voice_settings.ELEVENLABS_API_KEY = ''

        with pytest.raises(CommandError, match='ELEVENLABS_API_KEY'):
            run()

    def test_requires_the_tool_secret(self, voice_settings):
        """VOICE_TOOL_SECRET が無ければ CommandError にすることを確認する。"""
        voice_settings.VOICE_TOOL_SECRET = ''

        with pytest.raises(CommandError, match='VOICE_TOOL_SECRET'):
            run()

    def test_reports_elevenlabs_failures_as_command_errors(self, workspace, monkeypatch):
        """ElevenLabs が失敗したら CommandError に変換することを確認する。"""

        def _boom(*args, **kwargs):
            raise elevenlabs_admin.ElevenLabsAdminError('ElevenLabs returned HTTP 401')

        monkeypatch.setattr(elevenlabs_admin, 'list_secrets', _boom)

        with pytest.raises(CommandError, match='HTTP 401'):
            run()


class TestElevenLabsAdminRequest:
    """管理 API の薄いクライアントが、失敗をすべて 1 つの例外に畳むことを確認する。"""

    @pytest.fixture
    def respond(self, voice_settings, monkeypatch):
        """任意の応答を返す ``httpx.Client`` を差し込む helper を返す。"""

        def _install(handler):
            original = httpx.Client
            monkeypatch.setattr(
                elevenlabs_admin.httpx,
                'Client',
                lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs),
            )

        return _install

    def test_raises_without_the_api_key(self, voice_settings):
        """API キーが無ければ HTTP を送らずに例外にすることを確認する。"""
        voice_settings.ELEVENLABS_API_KEY = ''

        with pytest.raises(elevenlabs_admin.ElevenLabsAdminError, match='ELEVENLABS_API_KEY'):
            elevenlabs_admin.request('GET', '/convai/tools')

    def test_raises_on_http_error(self, respond):
        """2xx 以外は例外にすることを確認する。"""
        respond(lambda request: httpx.Response(403, json={'detail': 'nope'}))

        with pytest.raises(elevenlabs_admin.ElevenLabsAdminError, match='HTTP 403'):
            elevenlabs_admin.request('GET', '/convai/tools')

    def test_raises_on_connection_error(self, respond):
        """接続できなければ例外にすることを確認する。"""

        def _fail(request):
            raise httpx.ConnectError('boom', request=request)

        respond(_fail)

        with pytest.raises(elevenlabs_admin.ElevenLabsAdminError, match='could not reach'):
            elevenlabs_admin.request('GET', '/convai/tools')

    def test_raises_on_a_non_json_body(self, respond):
        """200 でも JSON でない本文は例外にすることを確認する。"""
        respond(lambda request: httpx.Response(200, content=b'<html>'))

        with pytest.raises(elevenlabs_admin.ElevenLabsAdminError, match='unreadable'):
            elevenlabs_admin.request('GET', '/convai/tools')

    def test_returns_an_empty_dict_for_an_empty_body(self, respond):
        """本文なしの応答（DELETE など）は空 dict になることを確認する。"""
        respond(lambda request: httpx.Response(200, content=b''))

        assert elevenlabs_admin.request('DELETE', '/convai/tools/tool-1') == {}


class TestSetupVoiceAgentBuildToolConfig:
    def test_lets_the_llm_fill_only_the_query(self, voice_settings):
        """query は LLM が作り、vault_session は dynamic variable から埋めることを確認する。"""
        properties = build_tool_config(TOOL_URL, 'sec-1')['api_schema']['request_body_schema'][
            'properties'
        ]

        assert properties['query']['description']
        assert 'dynamic_variable' not in properties['query']
        assert properties['vault_session']['dynamic_variable'] == 'vault_session'
        assert 'description' not in properties['vault_session']

    def test_requires_both_body_fields(self, voice_settings):
        """query と vault_session の両方を必須にすることを確認する。"""
        schema = build_tool_config(TOOL_URL, 'sec-1')['api_schema']['request_body_schema']

        assert schema['required'] == ['query', 'vault_session']
        assert schema['type'] == 'object'

    def test_uses_the_webhook_tool_name(self, voice_settings):
        """ツール名が Agent の prompt と一致する search_vault であることを確認する。"""
        config = build_tool_config(TOOL_URL, 'sec-1')

        assert config['type'] == 'webhook'
        assert config['name'] == 'search_vault'


class TestSetupVoiceAgentBuildAgentBody:
    def test_requires_a_signed_token_to_connect(self, voice_settings):
        """トークン無しでは接続できない設定にすることを確認する。"""
        body = build_agent_body('tool-1', 'gemini-2.5-flash', 'voice-1')

        assert body['platform_settings']['auth']['enable_auth'] is True

    def test_declares_the_vault_session_placeholder(self, voice_settings):
        """frontend が渡す vault_session の受け口を宣言することを確認する。"""
        agent = build_agent_body('tool-1', 'gemini-2.5-flash', 'voice-1')['conversation_config'][
            'agent'
        ]

        assert agent['dynamic_variables']['dynamic_variable_placeholders'] == {'vault_session': ''}
        assert agent['language'] == 'ja'

    def test_carries_the_voice_and_duration_settings(self, voice_settings):
        """声・TTS モデル・会話上限を settings から渡すことを確認する。"""
        config = build_agent_body('tool-1', 'gemini-2.5-flash', 'voice-1')['conversation_config']

        assert config['tts'] == {
            'voice_id': 'voice-1',
            # 読み上げ（ELEVENLABS_MODEL_ID = 'model-1'）ではなく、会話用の別設定を使う
            'model_id': 'eleven_v3_conversational',
            # 日本語で漢数字になるのを避けるため、整形は ElevenLabs 側に任せる
            'text_normalisation_type': 'elevenlabs',
        }
        assert config['conversation']['max_duration_seconds'] == 300

    def test_disables_interruptions_and_re_engagement(self, voice_settings, settings):
        """割り込みを無効にし、無音の呼びかけ間隔を settings から渡すことを確認する。"""
        settings.VOICE_TURN_TIMEOUT_SECONDS = 42

        config = build_agent_body('tool-1', 'gemini-2.5-flash', 'voice-1')['conversation_config']

        assert 'interruption' not in config['conversation']['client_events']
        assert 'agent_response' in config['conversation']['client_events']
        assert config['turn']['turn_timeout'] == 42
        assert config['turn']['turn_eagerness'] == 'patient'
        assert config['vad'] == {'background_voice_detection': True}

    def test_ends_idle_calls_and_allows_first_message_override(self, voice_settings, settings):
        """無音の自動終了を settings から渡し、first_message の上書きを許すことを確認する。"""
        settings.VOICE_SILENCE_END_CALL_SECONDS = 77

        body = build_agent_body('tool-1', 'gemini-2.5-flash', 'voice-1')

        assert body['conversation_config']['turn']['silence_end_call_timeout'] == 77
        overrides = body['platform_settings']['overrides']['conversation_config_override']
        assert overrides['agent']['first_message'] is True

    def test_caps_the_reply_length(self, voice_settings, settings):
        """返答のトークン上限を settings から Agent に渡すことを確認する。"""
        settings.VOICE_AGENT_MAX_TOKENS = 123

        prompt = build_agent_body('tool-1', 'gemini-2.5-flash', 'voice-1')['conversation_config'][
            'agent'
        ]['prompt']

        assert prompt['max_tokens'] == 123

    def test_waits_long_enough_for_a_slow_search(self, voice_settings):
        """検索 Webhook の応答を 45 秒待つ設定でツールを作ることを確認する。"""
        config = build_tool_config('https://example.com/hook/', 'secret-1')

        assert config['response_timeout_secs'] == 45

    def test_passes_the_thinking_budget(self, voice_settings, settings):
        """LLM の思考トークン数を settings から Agent に渡すことを確認する。"""
        settings.VOICE_AGENT_THINKING_BUDGET = 0

        prompt = build_agent_body('tool-1', 'gemini-2.5-flash', 'voice-1')['conversation_config'][
            'agent'
        ]['prompt']

        assert prompt['thinking_budget'] == 0

    def test_prompt_instructs_the_agent_to_search_first(self, voice_settings):
        """system prompt が search_vault を先に呼ぶよう指示していることを確認する。"""
        prompt = build_agent_body('tool-1', 'gemini-2.5-flash', 'voice-1')['conversation_config'][
            'agent'
        ]['prompt']['prompt']

        assert 'search_vault' in prompt

"""音声対話の ElevenLabs 側（secret・検索ツール・Agent）を作る管理コマンド。

管理画面で手作りすると再現できないので、コマンド 1 本にまとめる。
**名前で探して無ければ作り、あれば更新する**ので、何度実行しても同じ状態に
なる（``vault-web-tool-secret`` / ``search_vault`` / ``vault-web concierge``）。

Webhook の URL はインターネットから ElevenLabs が到達できる必要がある。
ローカルで試すときは ``cloudflared tunnel --url http://localhost:19800`` などで
一時 URL を作り、``--tool-url`` に ``<その URL>/api/vault/voice/tools/search/``
を渡す。

出力するのは id と作成 / 更新の別だけで、**API キーと共有秘密の値は出さない**。
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core.ai_prompts import load_prompt_template
from vault import elevenlabs_admin
from vault.elevenlabs_admin import (
    AGENT_NAME,
    TOOL_NAME,
    TOOL_SECRET_NAME,
    ElevenLabsAdminError,
)

#: 検索ツールの説明（Agent の LLM が「いつ呼ぶか」を判断する材料。英語でよい）。
TOOL_DESCRIPTION = (
    "Search the user's personal notes (Obsidian vault). Call this before answering "
    "any question about the user's notes, meetings, decisions, projects, or past work."
)

#: ``query`` の説明（LLM がここから値を作る）。
QUERY_DESCRIPTION = "Search query in the user's language. Use the key nouns from the question."

#: Webhook の応答を待つ時間（秒）。本番（2 コア・2GB の共有サーバ）では普段でも
#: 11 秒ほどかかり、同じサーバで build が走ると 30 秒を超えて既定の 20 秒では 504 に
#: なった（2026-10-09）。待つ間も Agent は「調べてみますね」と先に話している。
TOOL_RESPONSE_TIMEOUT_SECS = 45

#: Agent の返答の揺れを抑える（ノートの内容を作り話にしないため低め）。
AGENT_TEMPERATURE = 0.3


class Command(BaseCommand):
    help = '音声対話用の ElevenLabs secret / 検索ツール / Agent を作成または更新する'

    def add_arguments(self, parser):
        parser.add_argument(
            '--tool-url',
            default=None,
            help='ElevenLabs から到達できる Webhook の URL'
            '（<公開 URL>/api/vault/voice/tools/search/）。'
            '**省略すると登録済みの URL をそのまま使う**（声やモデルだけ変えたいとき）',
        )
        parser.add_argument(
            '--llm',
            default=None,
            help=f'Agent が使う LLM（既定は VOICE_AGENT_LLM = {settings.VOICE_AGENT_LLM}）',
        )
        parser.add_argument(
            '--voice-id',
            default=None,
            help='Agent の声（既定は ELEVENLABS_VOICE_ID）',
        )

    def handle(self, *args, **options):
        if not settings.ELEVENLABS_API_KEY:
            raise CommandError('ELEVENLABS_API_KEY is not set')
        if not settings.VOICE_TOOL_SECRET:
            raise CommandError('VOICE_TOOL_SECRET is not set')

        llm = options['llm'] or settings.VOICE_AGENT_LLM
        voice_id = options['voice_id'] or settings.ELEVENLABS_VOICE_ID

        try:
            secret_id, secret_action = self._sync_secret()
            tool_id, tool_action = self._sync_tool(options['tool_url'], secret_id)
            agent_id, agent_action = self._sync_agent(tool_id, llm, voice_id)
        except ElevenLabsAdminError as exc:
            raise CommandError(str(exc)) from None

        self.stdout.write(f'secret {secret_action}: {secret_id} ({TOOL_SECRET_NAME})')
        self.stdout.write(f'tool {tool_action}: {tool_id} ({TOOL_NAME})')
        self.stdout.write(f'agent {agent_action}: {agent_id} ({AGENT_NAME})')
        if agent_action == 'created':
            self.stdout.write(self.style.SUCCESS(f'ELEVENLABS_AGENT_ID={agent_id}'))
            self.stdout.write('上の行を .env に書いて backend を作り直すこと。')
        else:
            self.stdout.write(self.style.SUCCESS('done'))

    # ------------------------------------------------------------------
    # workspace secret
    # ------------------------------------------------------------------
    def _sync_secret(self) -> tuple[str, str]:
        """共有秘密を workspace secret として登録 / 更新し、``secret_id`` を返す。

        ツールのヘッダは値ではなく ``secret_id`` を参照するので、ここで得た id が
        ツール定義に必要になる。
        """
        existing = elevenlabs_admin.find_by_name(
            elevenlabs_admin.list_secrets(), TOOL_SECRET_NAME, elevenlabs_admin.secret_name
        )
        if existing is None:
            secret_id = elevenlabs_admin.create_secret(TOOL_SECRET_NAME, settings.VOICE_TOOL_SECRET)
            return secret_id, 'created'

        secret_id = elevenlabs_admin.update_secret(
            existing['secret_id'], TOOL_SECRET_NAME, settings.VOICE_TOOL_SECRET
        )
        return secret_id, 'updated'

    # ------------------------------------------------------------------
    # 検索ツール
    # ------------------------------------------------------------------
    def _sync_tool(self, tool_url: str | None, secret_id: str) -> tuple[str, str]:
        """Webhook ツール ``search_vault`` を作成 / 更新し、``tool_id`` を返す。

        ``tool_url`` が ``None`` のときは**既存のツールをそのまま使う**（声やモデルだけを
        変えたいときに、生きている Webhook の URL を壊さないため）。ツールがまだ無い
        状態で URL を省くと、作りようがないので止める。
        """
        existing = elevenlabs_admin.find_by_name(
            elevenlabs_admin.list_tools(), TOOL_NAME, elevenlabs_admin.tool_name
        )
        if tool_url is None:
            if existing is None:
                raise CommandError(
                    f'ツール {TOOL_NAME} がまだ無いので --tool-url を省略できません'
                )
            return existing['id'], 'kept'

        config = build_tool_config(tool_url, secret_id)
        if existing is None:
            return elevenlabs_admin.create_tool(config), 'created'
        return elevenlabs_admin.update_tool(existing['id'], config), 'updated'

    # ------------------------------------------------------------------
    # Agent
    # ------------------------------------------------------------------
    def _sync_agent(self, tool_id: str, llm: str, voice_id: str) -> tuple[str, str]:
        """Agent を作成 / 更新し、``agent_id`` を返す。

        更新先は ``ELEVENLABS_AGENT_ID``。未設定なら名前で探し、それでも
        見つからなければ新規作成する（``.env`` を書き忘れても Agent が
        増え続けないようにするため）。
        """
        body = build_agent_body(tool_id, llm, voice_id)
        agent_id = settings.ELEVENLABS_AGENT_ID
        if not agent_id:
            existing = elevenlabs_admin.find_by_name(
                elevenlabs_admin.list_agents(), AGENT_NAME, elevenlabs_admin.agent_name
            )
            agent_id = existing['agent_id'] if existing else ''

        if not agent_id:
            return elevenlabs_admin.create_agent(body), 'created'
        return elevenlabs_admin.update_agent(agent_id, body), 'updated'


def build_tool_config(tool_url: str, secret_id: str) -> dict:
    """``search_vault`` の ``tool_config``（``WebhookToolConfig``）を組み立てる。

    ``query`` は LLM が ``description`` を読んで値を作り、``vault_session`` は
    dynamic variable から埋まる（**LLM に作らせない**。作らせると他人の
    セッションを推測させる余地が生まれる）。共有秘密はヘッダに値そのものでは
    なく ``secret_id`` で参照させる。
    """
    return {
        'type': 'webhook',
        'name': TOOL_NAME,
        'description': TOOL_DESCRIPTION,
        'response_timeout_secs': TOOL_RESPONSE_TIMEOUT_SECS,
        'api_schema': {
            'url': tool_url,
            'method': 'POST',
            'request_headers': {'X-Vault-Tool-Secret': {'secret_id': secret_id}},
            'request_body_schema': {
                'type': 'object',
                'required': ['query', 'vault_session'],
                'properties': {
                    'query': {'type': 'string', 'description': QUERY_DESCRIPTION},
                    'vault_session': {'type': 'string', 'dynamic_variable': 'vault_session'},
                },
            },
        },
    }


#: frontend へ送るイベント。ElevenLabs の既定から ``interruption`` を**外している**。
#: 入っていると利用者側の音（周囲の会話、スピーカーの回り込み）で Agent の発話が
#: 途中で切られる。ノートの読み上げは最後まで届く方を優先し、割り込みは許さない。
CLIENT_EVENTS = [
    'audio',
    'agent_response',
    'user_transcript',
    'agent_response_correction',
    'agent_tool_response',
]


def build_agent_body(tool_id: str, llm: str, voice_id: str) -> dict:
    """Agent の作成 / 更新 body を組み立てる。

    ``platform_settings.auth.enable_auth`` を立てるのは、トークン無しで誰でも
    会話を始められないようにするため（会話は分単位の課金になる）。
    ``dynamic_variable_placeholders`` に ``vault_session`` を置くのは、
    frontend が渡す値の受け口を Agent 側に宣言しておくため。

    会話の流れ（``turn`` / ``vad`` / ``client_events``）は「一人で使う、周囲に
    ほかの会話がある、答えは最後まで聞きたい」前提に寄せている:

    - 割り込み無効（:data:`CLIENT_EVENTS`）。話している最中の音は捨てる
    - ``turn_eagerness: patient`` … 長い質問の途中で答え始めない
    - ``background_voice_detection`` … 背景の別の声を利用者の発話とみなさない
    - ``turn_timeout`` … 黙っていても Agent から呼びかけない（``VOICE_TURN_TIMEOUT_SECONDS``）
    - ``silence_end_call_timeout`` … 無音が続いたら会話を終える
      （``VOICE_SILENCE_END_CALL_SECONDS``）。放置したタブが分数を消費し続けないための保険
    - ``platform_settings.overrides`` で ``first_message`` の上書きを許す。frontend が
      「中断」からの再開時に挨拶をやり直さないため
    """
    return {
        'name': AGENT_NAME,
        'conversation_config': {
            'agent': {
                'first_message': 'こんにちは。ノートについて何でも聞いてください。',
                'language': 'ja',
                'dynamic_variables': {'dynamic_variable_placeholders': {'vault_session': ''}},
                'prompt': {
                    'prompt': load_prompt_template('vault/voice_agent_system.txt'),
                    'llm': llm,
                    'temperature': AGENT_TEMPERATURE,
                    'max_tokens': settings.VOICE_AGENT_MAX_TOKENS,
                    # 思考トークンは max_tokens の枠を食い、返答が途中で切れる
                    # （VOICE_AGENT_THINKING_BUDGET の説明）
                    'thinking_budget': settings.VOICE_AGENT_THINKING_BUDGET,
                    'tool_ids': [tool_id],
                },
            },
            'tts': {
                'voice_id': voice_id,
                # 読み上げ（ELEVENLABS_MODEL_ID）とは別の値。Agent は素の eleven_v3 を
                # 受け付けない（会話用は *_conversational）
                'model_id': settings.ELEVENLABS_AGENT_TTS_MODEL,
                # 数字の読み上げ変換。既定の system_prompt は LLM に「数字を語で書け」と
                # 指示するので日本語では漢数字（五月十二日）になり、TTS の読みが崩れる
                # （2026-09-11 に実測）。elevenlabs にすると LLM は算用数字のまま書き、
                # ElevenLabs 側が TTS 直前に整形する（わずかに遅延が増える）。
                'text_normalisation_type': 'elevenlabs',
            },
            'turn': {
                'turn_timeout': settings.VOICE_TURN_TIMEOUT_SECONDS,
                'silence_end_call_timeout': settings.VOICE_SILENCE_END_CALL_SECONDS,
                'turn_eagerness': 'patient',
                'transcribe_on_disabled_interruptions': False,
            },
            'vad': {'background_voice_detection': True},
            'conversation': {
                'max_duration_seconds': settings.VOICE_MAX_DURATION_SECONDS,
                'client_events': CLIENT_EVENTS,
            },
        },
        'platform_settings': {
            'auth': {'enable_auth': True},
            'overrides': {'conversation_config_override': {'agent': {'first_message': True}}},
        },
    }

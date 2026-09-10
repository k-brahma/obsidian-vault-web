"""ElevenLabs の workspace 管理 API（secret / ツール / Agent）の薄いクライアント。

``manage.py setup_voice_agent`` からしか呼ばない運用専用の口。**リクエストの
組み立てはここに閉じ、コマンド側は「何を作るか」だけを書く**（HTTP の詳細が
コマンドに散らばると、テストで差し替えられる場所が増えて壊れやすくなる）。

通常のリクエスト経路（会話トークンの取得）は :mod:`vault.voice_service` 側に
ある。こちらは workspace 全体を書き換える操作なので、意図的に分けている。
"""

import logging

import httpx
from django.conf import settings

from .speech_service import ELEVENLABS_BASE_URL

logger = logging.getLogger('vault')

#: 管理系は件数の多い一覧を引くこともあるので、読み出しは少し長めに取る。
REQUEST_TIMEOUT = httpx.Timeout(10.0, read=60.0)

#: workspace secret の名前（値は ``VOICE_TOOL_SECRET``）。
TOOL_SECRET_NAME = 'vault-web-tool-secret'

#: Agent の LLM に渡す検索ツールの名前（``^[a-zA-Z0-9_-]{1,64}$``）。
TOOL_NAME = 'search_vault'

#: Agent の表示名（名前で探して作成 / 更新するので固定する）。
AGENT_NAME = 'vault-web concierge'


class ElevenLabsAdminError(RuntimeError):
    """ElevenLabs の管理 API が 2xx 以外を返した、または接続に失敗した。"""


def request(method: str, path: str, *, params: dict | None = None, json: dict | None = None):
    """管理 API を 1 回叩いて JSON を返す。

    API キーの付与・タイムアウト・エラー変換をここ 1 か所にまとめる。テストは
    ``httpx.Client`` を :class:`httpx.MockTransport` 入りのものへ差し替えて、
    実際の ElevenLabs には触れずに検証する。

    :param method: HTTP メソッド。
    :param path: ``/v1`` から先のパス（例 ``/convai/tools``）。
    :raises ElevenLabsAdminError: 接続に失敗した、または 2xx 以外が返った。
    :return: 応答の JSON（本文が無ければ空 dict）。
    """
    if not settings.ELEVENLABS_API_KEY:
        raise ElevenLabsAdminError('ELEVENLABS_API_KEY is not set')

    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
            response = client.request(
                method,
                f'{ELEVENLABS_BASE_URL}{path}',
                params=params,
                json=json,
                headers={'xi-api-key': settings.ELEVENLABS_API_KEY},
            )
    except httpx.HTTPError as exc:
        logger.exception('elevenlabs admin request failed (%s %s)', method, path)
        raise ElevenLabsAdminError(f'could not reach ElevenLabs ({method} {path})') from exc

    if response.status_code >= 400:
        # 応答本文にはキーも secret の値も載らない（送った側の値は返さない）
        logger.error('elevenlabs admin %s %s returned %s', method, path, response.status_code)
        raise ElevenLabsAdminError(
            f'ElevenLabs returned HTTP {response.status_code} for {method} {path}'
        )

    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError as exc:
        raise ElevenLabsAdminError(f'ElevenLabs returned an unreadable body for {path}') from exc


# ---------------------------------------------------------------------------
# workspace secret
# ---------------------------------------------------------------------------
def list_secrets() -> list[dict]:
    """workspace secret の一覧（``secret_id`` と ``name``）。"""
    return request('GET', '/convai/secrets').get('secrets') or []


def create_secret(name: str, value: str) -> str:
    """新しい workspace secret を作り、その ``secret_id`` を返す。"""
    body = request('POST', '/convai/secrets', json={'type': 'new', 'name': name, 'value': value})
    return body.get('secret_id', '')


def update_secret(secret_id: str, name: str, value: str) -> str:
    """既存の workspace secret の値を差し替える（名前は変えない）。"""
    body = request(
        'PATCH',
        f'/convai/secrets/{secret_id}',
        json={'type': 'update', 'name': name, 'value': value},
    )
    return body.get('secret_id', secret_id)


# ---------------------------------------------------------------------------
# ツール
# ---------------------------------------------------------------------------
def list_tools() -> list[dict]:
    """登録済みツールの一覧（``id`` と ``tool_config``）。"""
    return request('GET', '/convai/tools').get('tools') or []


def create_tool(tool_config: dict) -> str:
    """Webhook ツールを新規作成し、その ``id`` を返す。"""
    return request('POST', '/convai/tools', json={'tool_config': tool_config}).get('id', '')


def update_tool(tool_id: str, tool_config: dict) -> str:
    """既存の Webhook ツールの定義を丸ごと差し替える。"""
    body = request('PATCH', f'/convai/tools/{tool_id}', json={'tool_config': tool_config})
    return body.get('id', tool_id)


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------
def list_agents() -> list[dict]:
    """Agent の一覧（``agent_id`` と ``name``）。"""
    return request('GET', '/convai/agents').get('agents') or []


def create_agent(body: dict) -> str:
    """Agent を新規作成し、その ``agent_id`` を返す。"""
    return request('POST', '/convai/agents/create', json=body).get('agent_id', '')


def update_agent(agent_id: str, body: dict) -> str:
    """既存 Agent の設定を差し替える（会話設定・ツール・system prompt）。"""
    result = request('PATCH', f'/convai/agents/{agent_id}', json=body)
    return result.get('agent_id', agent_id)


def secret_name(item: dict) -> str:
    """secret 一覧の 1 件から名前を取り出す。"""
    return item.get('name') or ''


def tool_name(item: dict) -> str:
    """ツール一覧の 1 件から名前を取り出す（``tool_config`` の下にある）。"""
    return (item.get('tool_config') or {}).get('name') or ''


def agent_name(item: dict) -> str:
    """Agent 一覧の 1 件から名前を取り出す。"""
    return item.get('name') or ''


def find_by_name(items: list[dict], name: str, name_of) -> dict | None:
    """一覧から名前が一致する 1 件を返す（無ければ ``None``）。

    「名前で探して無ければ作り、あれば更新する」を secret / ツール / Agent の
    3 か所で同じ形に書くための helper。名前の置き場所が種類ごとに違うので、
    取り出し方は ``name_of``（:func:`secret_name` など）で渡す。
    """
    return next((item for item in items if name_of(item) == name), None)

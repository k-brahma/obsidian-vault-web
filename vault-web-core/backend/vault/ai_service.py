"""AI コンシェルジュ（RAG チャット）の Anthropic 連携。

検索で集めた根拠チャンクを system prompt に埋め込み、返信を SSE 用に
chunk 単位で yield する。AI には vault への書き込みツールを与えない
（読み取り専用）。
"""

import logging

import anthropic
from django.conf import settings

from core.ai_prompts import load_prompt_template

from .search import hybrid_search

logger = logging.getLogger('vault')

MAX_TOKENS = 4096

#: system prompt に含める会話履歴の上限（直近 N 件）。
HISTORY_LIMIT = 30

#: 1 回の質問で根拠として渡すチャンク数の上限。
DEFAULT_SOURCE_LIMIT = 8

#: SSE でクライアントに返す汎用エラーメッセージ（内部情報を漏らさない）。
AI_ERROR_MESSAGE = 'AI の応答生成に失敗しました。しばらくしてからもう一度お試しください。'


def _build_client() -> anthropic.Anthropic:
    """Anthropic クライアントを作る。

    identity-linked API key ではリクエスト先 workspace の明示が必須なので、
    設定されていればヘッダに載せる。
    """
    client_kwargs = {'api_key': settings.ANTHROPIC_API_KEY}
    if settings.ANTHROPIC_WORKSPACE_ID:
        client_kwargs['default_headers'] = {
            'anthropic-workspace-id': settings.ANTHROPIC_WORKSPACE_ID
        }
    return anthropic.Anthropic(**client_kwargs)


def retrieve_sources(service, query: str, limit: int = DEFAULT_SOURCE_LIMIT) -> list[dict]:
    """質問に関連するノートチャンクを検索して根拠候補として返す。

    検索は ``service`` が指すユーザーのノートに限定されるため、他ユーザーの
    本文が system prompt に混ざることはない。

    戻り値は ``content`` を含む（system prompt に埋め込むため）。API の
    ``sources`` イベントへ出すときは :func:`public_sources` で本文を落とすこと。
    """
    return hybrid_search(service, query, limit=limit)


def public_sources(sources: list[dict]) -> list[dict]:
    """API / DB へ出す形に絞り込む（チャンク本文は含めない）。

    ノート本文をチャット履歴の ``sources`` に二重保存しないための境界。
    """
    return [
        {
            'path': source['path'],
            'title': source['title'],
            'heading': source.get('heading'),
            'github_url': source.get('github_url'),
        }
        for source in sources
    ]


def source_wikilink(source: dict) -> str:
    """根拠チャンクを ``[[ノート名#見出し]]`` の表記にする。

    ``heading`` は ``'## 使い方'`` のように Markdown の記号込みで保存されている
    （検索 API がそのまま返す形）が、wikilink では記号を外した見出しテキストで
    なければ Obsidian 側で解決できないため、ここで落とす。
    """
    heading = (source.get('heading') or '').lstrip('#').strip()
    return f'{source["title"]}#{heading}' if heading else source['title']


def build_concierge_system_prompt(sources: list[dict]) -> str:
    """根拠チャンクを埋め込んだコンシェルジュ用 system prompt を組み立てる。"""
    if sources:
        blocks = [
            f'### [[{source_wikilink(source)}]] ({source["path"]})\n{source.get("content", "")}'
            for source in sources
        ]
        rendered = '\n\n'.join(blocks)
    else:
        rendered = '（今回の質問に一致するノートは見つかりませんでした）'

    template = load_prompt_template('vault/concierge_system.txt')
    return template.format(sources=rendered)


def build_history_messages(thread) -> list[dict]:
    """スレッドの会話履歴を Anthropic API の messages 形式へ変換する。"""
    messages = list(thread.messages.order_by('-created_at', '-id')[:HISTORY_LIMIT])
    messages.reverse()
    return [{'role': m.role, 'content': m.content} for m in messages]


def stream_concierge_reply(system: str, messages: list[dict]):
    """assistant の返信テキストを chunk 単位で yield するジェネレータ。

    呼び出し側（API 層）が chunk を SSE として配信し、完了後に全文を
    ``ChatMessage`` として保存する。
    """
    client = _build_client()
    with client.messages.stream(
        model=settings.ANTHROPIC_MODEL,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=messages,
    ) as stream:
        yield from stream.text_stream

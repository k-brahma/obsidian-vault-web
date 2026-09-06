"""コンシェルジュのプロンプト組み立てと履歴変換を検証する。

Anthropic API は呼ばない（クライアント生成のみ差し替えて確認する）。
"""

from unittest.mock import MagicMock

import pytest

from vault import ai_service
from vault.ai_service import (
    HISTORY_LIMIT,
    build_concierge_system_prompt,
    build_history_messages,
    public_sources,
    retrieve_sources,
    source_wikilink,
    stream_concierge_reply,
)
from vault.models import ChatMessage, ChatThread, Note, NoteChunk


class TestAiServiceBuildConciergeSystemPrompt:
    def test_embeds_sources_as_wikilink_headings(self):
        """根拠チャンクを [[ノート名#見出し]] (パス) 形式で埋め込むことを確認する。"""
        sources = [
            {
                'title': 'サンプル知識',
                'heading': '## 使い方',
                'path': '40_Knowledge/sample.md',
                'content': '本文の断片',
            }
        ]

        prompt = build_concierge_system_prompt(sources)

        assert '### [[サンプル知識#使い方]] (40_Knowledge/sample.md)' in prompt
        assert '本文の断片' in prompt

    def test_omits_heading_when_absent(self):
        """見出しが無ければ [[ノート名]] だけで示すことを確認する。"""
        sources = [{'title': 'メモ', 'heading': None, 'path': 'a.md', 'content': 'x'}]

        prompt = build_concierge_system_prompt(sources)

        assert '### [[メモ]] (a.md)' in prompt

    def test_states_when_no_sources_were_found(self):
        """根拠が無いときはその旨をプロンプトに入れることを確認する。"""
        prompt = build_concierge_system_prompt([])

        assert '見つかりませんでした' in prompt

    def test_includes_the_read_only_instruction(self):
        """vault を書き換えられないという指示が含まれることを確認する。"""
        prompt = build_concierge_system_prompt([])

        assert '書き換える能力を持たない' in prompt
        assert '日本語' in prompt


class TestAiServiceSourceWikilink:
    def test_strips_markdown_heading_markers(self):
        """見出しの # 記号を落として wikilink 表記にすることを確認する。"""
        source = {'title': 'ノート', 'heading': '### 深い見出し'}

        assert source_wikilink(source) == 'ノート#深い見出し'

    def test_uses_title_only_without_heading(self):
        """見出しが無ければノート名だけを返すことを確認する。"""
        assert source_wikilink({'title': 'ノート', 'heading': None}) == 'ノート'

    def test_treats_marker_only_heading_as_absent(self):
        """記号だけの見出しは無いものとして扱うことを確認する。"""
        assert source_wikilink({'title': 'ノート', 'heading': '##'}) == 'ノート'


class TestAiServicePublicSources:
    def test_drops_chunk_content(self):
        """API / DB に出す形にはノート本文を含めないことを確認する。"""
        sources = [
            {
                'path': 'a.md',
                'title': 'A',
                'heading': '# A',
                'github_url': 'https://example.com/a',
                'content': '秘密の本文',
                'score': 0.9,
            }
        ]

        result = public_sources(sources)

        assert result == [
            {
                'path': 'a.md',
                'title': 'A',
                'heading': '# A',
                'github_url': 'https://example.com/a',
            }
        ]

    def test_empty_input_returns_empty_list(self):
        """根拠が無ければ空リストを返すことを確認する。"""
        assert public_sources([]) == []


class TestAiServiceBuildHistoryMessages:
    def test_returns_messages_in_chronological_order(self, user, db):
        """履歴を古い順の role/content 形式で返すことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='t')
        ChatMessage.objects.create(thread=thread, role='user', content='1')
        ChatMessage.objects.create(thread=thread, role='assistant', content='2')
        ChatMessage.objects.create(thread=thread, role='user', content='3')

        assert build_history_messages(thread) == [
            {'role': 'user', 'content': '1'},
            {'role': 'assistant', 'content': '2'},
            {'role': 'user', 'content': '3'},
        ]

    def test_keeps_only_the_most_recent_messages(self, user, db):
        """直近 HISTORY_LIMIT 件だけを渡すことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='t')
        for i in range(HISTORY_LIMIT + 5):
            ChatMessage.objects.create(thread=thread, role='user', content=str(i))

        history = build_history_messages(thread)

        assert len(history) == HISTORY_LIMIT
        assert history[-1]['content'] == str(HISTORY_LIMIT + 4)

    def test_empty_thread_returns_empty_list(self, user, db):
        """発言が無ければ空リストを返すことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='t')

        assert build_history_messages(thread) == []


class TestAiServiceRetrieveSources:
    def test_delegates_to_hybrid_search_with_the_users_service(
        self, indexing_service, monkeypatch
    ):
        """hybrid_search にサービスごと委譲し、件数上限を渡すことを確認する。

        サービスを素通しすることで、検索がそのユーザーのノートに閉じる。
        """
        captured = {}

        def _fake(service, query, limit):
            captured['service'] = service
            captured['query'] = query
            captured['limit'] = limit
            return [{'path': 'a.md'}]

        monkeypatch.setattr(ai_service, 'hybrid_search', _fake)

        result = retrieve_sources(indexing_service, '質問', limit=3)

        assert result == [{'path': 'a.md'}]
        assert captured == {'service': indexing_service, 'query': '質問', 'limit': 3}

    def test_only_returns_the_service_owners_notes(self, indexing_service, user, other_user):
        """他ユーザーのノートが根拠候補に混ざらないことを確認する。"""
        mine = Note.objects.create(user=user, path='mine.md', title='自分', content_hash='1')
        NoteChunk.objects.create(note=mine, ordinal=0, content='alpha の話。')
        theirs = Note.objects.create(
            user=other_user, path='theirs.md', title='他人', content_hash='2'
        )
        NoteChunk.objects.create(note=theirs, ordinal=0, content='alpha の話。')

        sources = retrieve_sources(indexing_service, 'alpha')

        assert {s['path'] for s in sources} == {'mine.md'}


class TestAiServiceStreamConciergeReply:
    @pytest.fixture
    def fake_client(self, monkeypatch, settings):
        """Anthropic クライアントを差し替え、渡された引数を記録する。"""
        settings.ANTHROPIC_API_KEY = 'test-key'
        settings.ANTHROPIC_MODEL = 'claude-test'
        captured = {}

        stream = MagicMock()
        stream.text_stream = iter(['あ', 'い'])
        stream.__enter__ = MagicMock(return_value=stream)
        stream.__exit__ = MagicMock(return_value=False)

        client = MagicMock()
        client.messages.stream.side_effect = lambda **kwargs: captured.update(kwargs) or stream
        monkeypatch.setattr(ai_service.anthropic, 'Anthropic', lambda **kw: client)
        return captured

    def test_yields_text_chunks(self, fake_client):
        """text_stream の断片をそのまま yield することを確認する。"""
        assert list(stream_concierge_reply('system', [{'role': 'user', 'content': 'q'}])) == [
            'あ',
            'い',
        ]

    def test_passes_model_system_and_messages(self, fake_client):
        """モデル・system・messages を API に渡すことを確認する。"""
        messages = [{'role': 'user', 'content': 'q'}]

        list(stream_concierge_reply('system prompt', messages))

        assert fake_client['model'] == 'claude-test'
        assert fake_client['system'] == 'system prompt'
        assert fake_client['messages'] == messages
        assert fake_client['max_tokens'] == ai_service.MAX_TOKENS


class TestAiServiceBuildClient:
    def test_adds_workspace_header_when_configured(self, monkeypatch, settings):
        """workspace id が設定されていればヘッダに載せることを確認する。"""
        settings.ANTHROPIC_API_KEY = 'k'
        settings.ANTHROPIC_WORKSPACE_ID = 'ws-1'
        captured = {}
        monkeypatch.setattr(
            ai_service.anthropic, 'Anthropic', lambda **kw: captured.update(kw) or MagicMock()
        )

        ai_service._build_client()

        assert captured['default_headers'] == {'anthropic-workspace-id': 'ws-1'}

    def test_omits_workspace_header_when_unset(self, monkeypatch, settings):
        """workspace id が空ならヘッダを付けないことを確認する。"""
        settings.ANTHROPIC_API_KEY = 'k'
        settings.ANTHROPIC_WORKSPACE_ID = ''
        captured = {}
        monkeypatch.setattr(
            ai_service.anthropic, 'Anthropic', lambda **kw: captured.update(kw) or MagicMock()
        )

        ai_service._build_client()

        assert 'default_headers' not in captured

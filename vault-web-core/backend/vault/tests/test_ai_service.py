"""コンシェルジュのプロンプト組み立て・履歴変換・ツールのループを検証する。

Anthropic API は呼ばない。ループの検証では ``client.messages.stream()`` を
台本どおりのラウンドを返す偽物に差し替え、ツールは clone 済みの架空 vault
（``conftest.SEED_NOTES``）に対して実際に実行する。
"""

import copy
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from vault import ai_service
from vault.ai_service import (
    CONCIERGE_GUIDE_HEADING,
    CONCIERGE_GUIDE_MAX_CHARS,
    CONCIERGE_GUIDE_TRUNCATED_NOTE,
    FORCE_ANSWER_NOTE,
    HISTORY_LIMIT,
    MAX_FINAL_SOURCES,
    MAX_TOOL_ROUNDS,
    ROUND_TEXT_SEPARATOR,
    TOOL_DEADLINE_SECONDS,
    build_concierge_system_prompt,
    build_history_messages,
    load_concierge_guide,
    merge_sources,
    public_sources,
    render_concierge_guide,
    retrieve_sources,
    run_concierge,
    source_wikilink,
)
from vault.ai_tools import BUDGET_EXHAUSTED_MESSAGE, TOOLS, ConciergeToolbox
from vault.indexer import full_reindex
from vault.models import ChatMessage, ChatThread, Note, NoteChunk
from vault.services import VaultService
from vault.tests.conftest import make_bare_repo, make_vault_config

#: ユーザー B だけが持つ架空ノート。
OTHER_ONLY_NOTES = {'40_Knowledge/other-only.md': '# B だけ\n\nB の本文。\n'}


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

    def test_includes_the_search_guidance(self):
        """日付の表記揺れ・CSV の行単位の結果・正本・スナップショットの指針が入ることを確認する。"""
        prompt = build_concierge_system_prompt([])

        assert '日付は書き方が揺れる' in prompt
        assert '10月12日' in prompt
        assert 'CSV の台帳は行ごとに結果が返る' in prompt
        assert '正本を確かめる' in prompt
        assert 'スナップショットは古いことがある' in prompt

    def test_inserts_the_vault_guide_before_the_sources(self):
        """vault の案内があれば見出し付きの節として根拠ノートの前に入れることを確認する。"""
        prompt = build_concierge_system_prompt([], '台帳の正本は ledger.csv')

        assert CONCIERGE_GUIDE_HEADING in prompt
        assert '台帳の正本は ledger.csv' in prompt
        assert prompt.index(CONCIERGE_GUIDE_HEADING) < prompt.index('## 根拠ノート')

    def test_omits_the_guide_section_without_a_guide(self):
        """案内が無ければ節そのものを出さないことを確認する。"""
        assert CONCIERGE_GUIDE_HEADING not in build_concierge_system_prompt([])
        assert CONCIERGE_GUIDE_HEADING not in build_concierge_system_prompt([], '   ')

    def test_guide_with_braces_is_inserted_verbatim(self):
        """案内の中の波括弧がテンプレートの置換に影響しないことを確認する。"""
        prompt = build_concierge_system_prompt([], '書式 {sources} と {x}')

        assert '書式 {sources} と {x}' in prompt


class TestAiServiceRenderConciergeGuide:
    def test_renders_heading_and_body(self):
        """見出し・説明・本文の順の節にすることを確認する。"""
        section = render_concierge_guide('  本文  ')

        assert section.startswith(CONCIERGE_GUIDE_HEADING + '\n\n')
        assert section.endswith('本文\n\n')

    @pytest.mark.parametrize('guide', [None, '', ' \n '])
    def test_returns_empty_string_without_a_guide(self, guide):
        """案内が無い・空なら空文字を返すことを確認する。"""
        assert render_concierge_guide(guide) == ''

    def test_caps_the_body(self):
        """本文を CONCIERGE_GUIDE_MAX_CHARS 字で切り、切ったことを添えることを確認する。"""
        section = render_concierge_guide('ゑ' * (CONCIERGE_GUIDE_MAX_CHARS + 500))

        assert section.count('ゑ') == CONCIERGE_GUIDE_MAX_CHARS
        assert CONCIERGE_GUIDE_TRUNCATED_NOTE in section

    def test_does_not_mark_a_body_at_the_cap(self):
        """ちょうど上限の本文は切らず、注記も付けないことを確認する。"""
        section = render_concierge_guide('ゑ' * CONCIERGE_GUIDE_MAX_CHARS)

        assert section.count('ゑ') == CONCIERGE_GUIDE_MAX_CHARS
        assert CONCIERGE_GUIDE_TRUNCATED_NOTE not in section


class TestAiServiceLoadConciergeGuide:
    def test_reads_through_the_service(self):
        """利用者のサービスの read_concierge_guide を通して読むことを確認する。"""
        service = SimpleNamespace(read_concierge_guide=lambda: '案内')

        assert load_concierge_guide(service) == '案内'

    def test_returns_none_when_reading_fails(self):
        """読み出しが失敗しても例外にせず None を返すことを確認する。"""

        def _boom():
            raise OSError('disk error')

        assert load_concierge_guide(SimpleNamespace(read_concierge_guide=_boom)) is None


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
            role = 'user' if i % 2 == 0 else 'assistant'
            ChatMessage.objects.create(thread=thread, role=role, content=str(i))

        history = build_history_messages(thread)

        assert len(history) == HISTORY_LIMIT
        assert history[-1]['content'] == str(HISTORY_LIMIT + 4)

    def test_empty_thread_returns_empty_list(self, user, db):
        """発言が無ければ空リストを返すことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='t')

        assert build_history_messages(thread) == []

    def test_merges_consecutive_same_role_and_drops_empty_messages(self, user, db):
        """失敗した turn が残っていても API に通る形（空なし・role 交互）にすることを確認する。

        Anthropic API は空の本文と同じ role の連続を拒否するため。
        """
        thread = ChatThread.objects.create(user=user, title='t')
        ChatMessage.objects.create(thread=thread, role='user', content='最初の質問')
        ChatMessage.objects.create(thread=thread, role='assistant', content='   ')
        ChatMessage.objects.create(thread=thread, role='user', content='言い直し')
        ChatMessage.objects.create(thread=thread, role='assistant', content='回答')

        assert build_history_messages(thread) == [
            {'role': 'user', 'content': '最初の質問\n\n言い直し'},
            {'role': 'assistant', 'content': '回答'},
        ]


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


def _text(text):
    return SimpleNamespace(type='text', text=text)


def _tool(tool_id, name, tool_input):
    return SimpleNamespace(type='tool_use', id=tool_id, name=name, input=tool_input)


class _FakeStream:
    """``client.messages.stream()`` の代役（1 ラウンド分の応答を台本どおりに返す）。"""

    def __init__(self, texts, blocks, stop_reason):
        self._texts = texts
        self._message = SimpleNamespace(content=blocks, stop_reason=stop_reason)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @property
    def text_stream(self):
        return iter(self._texts)

    def get_final_message(self):
        return self._message


def _round(*texts, tools=()):
    """台本の 1 ラウンド。``tools`` があれば ``stop_reason='tool_use'`` で終わる。"""
    blocks = [_text(''.join(texts))] if texts else []
    blocks.extend(_tool(*t) for t in tools)
    return _FakeStream(list(texts), blocks, 'tool_use' if tools else 'end_turn')


class _FakeClient:
    """台本のラウンドを順に返し、各呼び出しの引数をその時点の写しで記録する。"""

    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.calls = []
        self.messages = self

    def stream(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs))
        return self.rounds.pop(0)


@pytest.fixture
def indexed_vault(service):
    """clone 済み vault をインデックスした状態にする。"""
    full_reindex(service, embed=False)
    return service


@pytest.fixture
def other_service(other_user, tmp_path, vault_env):
    """B 専用のリモートを clone したサービス（A とは別の内容）。"""
    bare = make_bare_repo(tmp_path, name='other-origin.git', notes=OTHER_ONLY_NOTES)
    svc = VaultService(make_vault_config(other_user, bare))
    svc.ensure_repo()
    return svc


@pytest.fixture
def thread(user, db):
    """質問を 1 件保存済みのスレッド。"""
    thread = ChatThread.objects.create(user=user, title='t')
    ChatMessage.objects.create(thread=thread, role='user', content='zetacell の状態は？')
    return thread


@pytest.fixture
def use_client(monkeypatch, settings):
    """台本どおりに応答する Anthropic クライアントを差し込む関数を返す。"""
    settings.ANTHROPIC_API_KEY = 'test-key'
    settings.ANTHROPIC_MODEL = 'claude-test'

    def _install(*rounds):
        client = _FakeClient(rounds)
        monkeypatch.setattr(ai_service.anthropic, 'Anthropic', lambda **kw: client)
        return client

    return _install


def _run(service, thread, **kwargs):
    return list(run_concierge(service, thread, 'zetacell の状態は？', **kwargs))


def _tool_results(call) -> list[dict]:
    """その呼び出しで送った最後の user 発言（ツール結果）のブロックを返す。"""
    return call['messages'][-1]['content']


class TestAiServiceRunConcierge:
    def test_emits_events_in_order(self, indexed_vault, thread, use_client):
        """sources → delta → tool ×4 → 区切り → delta → 最後の sources の順に流すことを確認する。"""
        use_client(
            _round('まず探します。', tools=[('tu_1', 'search_vault', {'query': 'zetacell'})]),
            _round(tools=[('tu_2', 'read_note', {'path': '40_Knowledge/ledger.csv'})]),
            _round('closed です。'),
        )

        events = _run(indexed_vault, thread)

        assert [kind for kind, _ in events] == [
            'sources',
            'delta',
            'tool',
            'tool',
            'tool',
            'tool',
            'delta',
            'delta',
            'sources',
        ]
        tools = [data for kind, data in events if kind == 'tool']
        assert [(t['id'], t['name'], t['status']) for t in tools] == [
            ('tu_1', 'search_vault', 'start'),
            ('tu_1', 'search_vault', 'done'),
            ('tu_2', 'read_note', 'start'),
            ('tu_2', 'read_note', 'done'),
        ]
        assert tools[0]['label'] == '検索: zetacell'
        assert 'detail' not in tools[0]
        assert tools[1]['detail'].endswith('件')
        assert tools[2]['label'] == '読む: 40_Knowledge/ledger.csv'
        deltas = [data for kind, data in events if kind == 'delta']
        assert deltas == ['まず探します。', ROUND_TEXT_SEPARATOR, 'closed です。']

    def test_reads_notes_through_the_users_service(
        self, indexed_vault, thread, use_client, monkeypatch
    ):
        """read_note は利用者の VaultService を通り、本文がツール結果で AI に渡ることを確認する。"""
        read_paths = []
        original = indexed_vault.read_note

        def _spy(path):
            read_paths.append(path)
            return original(path)

        monkeypatch.setattr(indexed_vault, 'read_note', _spy)
        client = use_client(
            _round(tools=[('tu_1', 'read_note', {'path': '40_Knowledge/ledger.csv'})]),
            _round('closed です。'),
        )

        _run(indexed_vault, thread)

        assert read_paths == ['40_Knowledge/ledger.csv']
        assistant = client.calls[1]['messages'][-2]
        assert assistant == {
            'role': 'assistant',
            'content': [
                {
                    'type': 'tool_use',
                    'id': 'tu_1',
                    'name': 'read_note',
                    'input': {'path': '40_Knowledge/ledger.csv'},
                }
            ],
        }
        result = _tool_results(client.calls[1])[0]
        assert result['type'] == 'tool_result'
        assert result['tool_use_id'] == 'tu_1'
        assert 'is_error' not in result
        assert json.loads(result['content'])['text'].count('zetacell-item') == 1

    def test_final_sources_merge_initial_searched_and_read_notes(
        self, indexed_vault, thread, use_client
    ):
        """最後の sources に最初の根拠・検索ヒット・通読したノートが重複なく入ることを確認する。"""
        use_client(
            _round(tools=[('tu_1', 'search_vault', {'query': 'gamma'})]),
            _round(tools=[('tu_2', 'read_note', {'path': '40_Knowledge/ledger.csv'})]),
            _round('答え'),
        )

        events = _run(indexed_vault, thread)

        first = events[0][1]
        final = events[-1][1]
        keys = [(s['path'], s['heading']) for s in final]
        assert final[: len(first)] == first
        assert len(keys) == len(set(keys))
        assert ('40_Knowledge/ledger.csv', None) in keys
        assert '40_Knowledge/sample.md' in {path for path, _ in keys}
        assert all(set(s) == {'path', 'title', 'heading', 'github_url'} for s in final)

    def test_no_separator_when_earlier_rounds_had_no_text(
        self, indexed_vault, thread, use_client
    ):
        """前のラウンドに文章が無ければ区切りを挟まないことを確認する。"""
        use_client(
            _round(tools=[('tu_1', 'list_dir', {})]),
            _round('一覧を見ました。', '以上です。'),
        )

        deltas = [data for kind, data in _run(indexed_vault, thread) if kind == 'delta']

        assert deltas == ['一覧を見ました。', '以上です。']

    def test_injects_the_vault_guide_into_the_system_prompt(
        self, indexed_vault, thread, use_client
    ):
        """vault の .vault-web/concierge.md の本文を system prompt に入れることを確認する。"""
        guide_dir = indexed_vault.clone_dir / '.vault-web'
        guide_dir.mkdir()
        (guide_dir / 'concierge.md').write_text('台帳は ledger.csv が正本。', encoding='utf-8')
        client = use_client(_round('答え'))

        _run(indexed_vault, thread)

        system = client.calls[0]['system']
        assert CONCIERGE_GUIDE_HEADING in system
        assert '台帳は ledger.csv が正本。' in system

    def test_omits_the_guide_when_the_vault_has_none(self, indexed_vault, thread, use_client):
        """案内ファイルが無い vault では案内の節を出さないことを確認する。"""
        client = use_client(_round('答え'))

        _run(indexed_vault, thread)

        assert CONCIERGE_GUIDE_HEADING not in client.calls[0]['system']

    def test_warm_start_finds_dates_in_a_natural_language_question(
        self, indexed_vault, thread, use_client, user
    ):
        """空白の無い日本語の質問でも、日付の別表記で書かれたノートが最初の根拠に入ることを確認する。"""
        note = Note.objects.create(user=user, path='log.md', title='記録', content_hash='q')
        NoteChunk.objects.create(note=note, ordinal=0, content='10/12 に提出した記録。')
        client = use_client(_round('答え'))

        events = list(
            run_concierge(indexed_vault, thread, '2026年10月12日に提出したものは何件ですか？')
        )

        assert [s['path'] for s in events[0][1]] == ['log.md']
        assert '10/12 に提出した記録。' in client.calls[0]['system']

    def test_passes_model_system_tools_and_history(self, indexed_vault, thread, use_client):
        """モデル・system・ツール定義・履歴を渡し、通常はツールを禁止しないことを確認する。"""
        client = use_client(_round('答え'))

        _run(indexed_vault, thread)

        call = client.calls[0]
        assert call['model'] == 'claude-test'
        assert call['max_tokens'] == ai_service.MAX_TOKENS
        assert call['tools'] == TOOLS
        assert 'tool_choice' not in call
        assert '## 根拠ノート' in call['system']
        assert call['messages'] == [{'role': 'user', 'content': 'zetacell の状態は？'}]

    def test_forces_an_answer_after_the_round_cap(self, indexed_vault, thread, use_client):
        """ツールのラウンドが上限に達したら、ツールを禁止した最終ラウンドで答えさせることを確認する。"""
        rounds = [
            _round(tools=[(f'tu_{i}', 'list_dir', {})]) for i in range(MAX_TOOL_ROUNDS)
        ]
        client = use_client(*rounds, _round('ここまでの情報で答えます。'))

        events = _run(indexed_vault, thread)

        assert len(client.calls) == MAX_TOOL_ROUNDS + 1
        assert all('tool_choice' not in c for c in client.calls[:-1])
        assert client.calls[-1]['tool_choice'] == {'type': 'none'}
        assert _tool_results(client.calls[-1])[-1] == {'type': 'text', 'text': FORCE_ANSWER_NOTE}
        assert [d for k, d in events if k == 'delta'] == ['ここまでの情報で答えます。']
        assert events[-1][0] == 'sources'

    def test_final_round_ignores_further_tool_calls(self, indexed_vault, thread, use_client):
        """最終ラウンドの応答がツールを求めても実行せずに終えることを確認する。"""
        rounds = [
            _round(tools=[(f'tu_{i}', 'list_dir', {})]) for i in range(MAX_TOOL_ROUNDS + 1)
        ]
        client = use_client(*rounds)

        events = _run(indexed_vault, thread)

        assert len(client.calls) == MAX_TOOL_ROUNDS + 1
        assert sum(1 for k, _ in events if k == 'tool') == MAX_TOOL_ROUNDS * 2

    def test_forces_an_answer_when_the_output_budget_runs_out(
        self, indexed_vault, thread, use_client, monkeypatch
    ):
        """ツール出力の合計が上限に達したら、その旨を返して次のラウンドで答えさせることを確認する。"""
        monkeypatch.setattr(
            ai_service, 'ConciergeToolbox', lambda service: ConciergeToolbox(service, 50)
        )
        client = use_client(
            _round(tools=[('tu_1', 'read_note', {'path': '40_Knowledge/sample.md'})]),
            _round('答え'),
        )

        events = _run(indexed_vault, thread)

        results = _tool_results(client.calls[1])
        assert results[0]['content'] == BUDGET_EXHAUSTED_MESSAGE
        assert results[0]['is_error'] is True
        assert results[-1]['text'] == FORCE_ANSWER_NOTE
        assert client.calls[1]['tool_choice'] == {'type': 'none'}
        assert ('40_Knowledge/sample.md', None) not in {
            (s['path'], s['heading']) for s in events[-1][1]
        }

    def test_forces_an_answer_after_the_deadline(self, indexed_vault, thread, use_client):
        """経過時間が TOOL_DEADLINE_SECONDS を超えたら次のラウンドで答えさせることを確認する。"""
        ticks = iter([0.0, TOOL_DEADLINE_SECONDS + 1])
        client = use_client(
            _round(tools=[('tu_1', 'list_dir', {})]),
            _round('答え'),
        )

        _run(indexed_vault, thread, clock=lambda: next(ticks))

        assert client.calls[1]['tool_choice'] == {'type': 'none'}
        assert _tool_results(client.calls[1])[-1]['text'] == FORCE_ANSWER_NOTE

    def test_invalid_path_becomes_an_error_tool_result(self, indexed_vault, thread, use_client):
        """VaultPathError は例外にならず is_error のツール結果として AI に返ることを確認する。"""
        client = use_client(
            _round(tools=[('tu_1', 'read_note', {'path': '../outside.md'})]),
            _round('読めませんでした。'),
        )

        events = _run(indexed_vault, thread)

        result = _tool_results(client.calls[1])[0]
        assert result['is_error'] is True
        assert 'tool_choice' not in client.calls[1]
        done = [d for k, d in events if k == 'tool' and d['status'] == 'done']
        assert done[0]['detail'] == '不正なパス'
        assert events[-1][0] == 'sources'

    def test_cannot_read_another_users_note(
        self, indexed_vault, other_service, thread, use_client
    ):
        """B だけが持つノートは A のスレッドのツールからは読めないことを確認する。"""
        path = '40_Knowledge/other-only.md'
        assert other_service.read_note(path)
        client = use_client(
            _round(tools=[('tu_1', 'read_note', {'path': path})]),
            _round('見つかりません。'),
        )

        events = _run(indexed_vault, thread)

        result = _tool_results(client.calls[1])[0]
        assert result['is_error'] is True
        assert 'B の本文' not in result['content']
        assert path not in {s['path'] for s in events[-1][1]}

    def test_continues_without_sources_when_retrieval_fails(
        self, indexed_vault, thread, use_client, monkeypatch
    ):
        """最初の検索が失敗しても根拠なしで回答を続けることを確認する。"""

        def _boom(service, query, limit):
            raise RuntimeError('search backend down')

        monkeypatch.setattr(ai_service, 'hybrid_search', _boom)
        use_client(_round('答え'))

        events = _run(indexed_vault, thread)

        assert events[0] == ('sources', [])
        assert events[1] == ('delta', '答え')

    def test_propagates_api_failures(self, indexed_vault, thread, use_client):
        """Anthropic API の失敗は呼び出し側（API 層）へ送出することを確認する。"""
        client = use_client()
        client.stream = MagicMock(side_effect=RuntimeError('anthropic is down'))

        with pytest.raises(RuntimeError):
            _run(indexed_vault, thread)


class TestAiServiceMergeSources:
    def test_dedupes_by_path_and_heading_keeping_order(self):
        """path + heading で重複を除き、先に出た順を保つことを確認する。"""
        sources = [
            {'path': 'a.md', 'heading': '## x'},
            {'path': 'a.md', 'heading': None},
            {'path': 'a.md', 'heading': '## x'},
            {'path': 'b.md', 'heading': None},
            {'path': 'a.md'},
        ]

        assert merge_sources(sources) == [
            {'path': 'a.md', 'heading': '## x'},
            {'path': 'a.md', 'heading': None},
            {'path': 'b.md', 'heading': None},
        ]

    def test_caps_the_number_of_sources(self):
        """MAX_FINAL_SOURCES 件で打ち切ることを確認する。"""
        sources = [{'path': f'{i}.md', 'heading': None} for i in range(MAX_FINAL_SOURCES + 5)]

        assert len(merge_sources(sources)) == MAX_FINAL_SOURCES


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

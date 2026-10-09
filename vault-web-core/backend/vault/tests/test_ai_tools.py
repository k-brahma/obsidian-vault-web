"""AI コンシェルジュの読み取り専用ツール（``vault.ai_tools``）を検証する。

ツールは利用者の ``VaultService`` を通るので、clone 済みの架空 vault
（``conftest.SEED_NOTES``）を使って実際に読む。Anthropic API は呼ばない。
"""

import json

import pytest

from vault import ai_tools
from vault.ai_tools import (
    BUDGET_EXHAUSTED_MESSAGE,
    LIST_DIR_MAX_ENTRIES,
    READ_NOTE_CHARS,
    SEARCH_LIMIT_MAX,
    TOOLS,
    ConciergeToolbox,
    tool_label,
)
from vault.indexer import full_reindex
from vault.services import VaultService
from vault.tests.conftest import make_bare_repo, make_vault_config

#: ユーザー B だけが持つ架空ノート。
OTHER_ONLY_NOTES = {'40_Knowledge/other-only.md': '# B だけ\n\nB の本文。\n'}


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


class TestAiToolsTools:
    def test_defines_only_the_three_read_only_tools(self):
        """ツール定義は search_vault / read_note / list_dir の 3 つだけであることを確認する。"""
        assert [t['name'] for t in TOOLS] == ['search_vault', 'read_note', 'list_dir']
        assert all(t['input_schema']['type'] == 'object' for t in TOOLS)


class TestAiToolsToolLabel:
    @pytest.mark.parametrize(
        'name,tool_input,expected',
        [
            ('search_vault', {'query': ' alpha '}, '検索: alpha'),
            ('read_note', {'path': '40_Knowledge/sample.md'}, '読む: 40_Knowledge/sample.md'),
            ('list_dir', {'path': '40_Knowledge'}, '一覧: 40_Knowledge'),
            ('list_dir', {}, '一覧: ルート'),
            ('unknown', {}, 'unknown'),
            ('search_vault', None, '検索: '),
        ],
    )
    def test_builds_a_japanese_label(self, name, tool_input, expected):
        """ツール名と入力から画面表示用の日本語ラベルを作ることを確認する。"""
        assert tool_label(name, tool_input) == expected


class TestConciergeToolboxSearchVault:
    def test_returns_compact_hits_without_content(self, indexed_vault):
        """検索結果は path/title/heading/snippet/score だけで本文を含まないことを確認する。"""
        outcome = ConciergeToolbox(indexed_vault).execute('search_vault', {'query': 'gamma'})

        hits = json.loads(outcome.content)
        assert not outcome.is_error
        assert hits
        assert all(set(h) == {'path', 'title', 'heading', 'snippet', 'score'} for h in hits)
        assert '40_Knowledge/sample.md' in {h['path'] for h in hits}
        assert outcome.detail == f'{len(hits)}件'

    def test_reports_hits_as_sources(self, indexed_vault):
        """AI が受け取った検索結果を sources（本文なし）として返すことを確認する。"""
        outcome = ConciergeToolbox(indexed_vault).execute('search_vault', {'query': 'zetacell'})

        assert [s['path'] for s in outcome.sources] == ['40_Knowledge/ledger.csv']
        assert set(outcome.sources[0]) == {'path', 'title', 'heading', 'github_url'}

    def test_caps_the_limit(self, indexing_service, monkeypatch):
        """limit は SEARCH_LIMIT_MAX で頭打ちにすることを確認する。"""
        captured = {}

        def _fake(service, query, limit):
            captured['limit'] = limit
            captured['service'] = service
            return []

        monkeypatch.setattr(ai_tools, 'hybrid_search', _fake)

        ConciergeToolbox(indexing_service).execute('search_vault', {'query': 'x', 'limit': 999})

        assert captured == {'limit': SEARCH_LIMIT_MAX, 'service': indexing_service}

    def test_empty_query_is_an_error_result(self, indexing_service):
        """空の検索語は例外ではなく is_error の結果になることを確認する。"""
        outcome = ConciergeToolbox(indexing_service).execute('search_vault', {'query': ' '})

        assert outcome.is_error


class TestConciergeToolboxReadNote:
    def test_reads_the_body_of_a_note(self, service):
        """本文（frontmatter を除く）を全文と位置情報つきで返すことを確認する。"""
        outcome = ConciergeToolbox(service).execute(
            'read_note', {'path': '40_Knowledge/sample.md'}
        )

        result = json.loads(outcome.content)
        assert not outcome.is_error
        assert result['title'] == 'サンプル知識'
        assert result['offset'] == 0
        assert result['truncated'] is False
        assert 'gamma に注意する' in result['text']
        assert 'tags:' not in result['text']
        assert result['total_chars'] == len(result['text'])
        assert outcome.sources == [
            {
                'path': '40_Knowledge/sample.md',
                'title': 'サンプル知識',
                'heading': None,
                'github_url': service.github_url('40_Knowledge/sample.md'),
            }
        ]

    def test_reads_a_csv_as_a_note(self, service):
        """CSV も read_note で読め、タイトルは拡張子なしになることを確認する。"""
        outcome = ConciergeToolbox(service).execute(
            'read_note', {'path': '40_Knowledge/ledger.csv'}
        )

        result = json.loads(outcome.content)
        assert result['title'] == 'ledger'
        assert '2,zetacell-item,closed' in result['text']

    def test_pages_long_notes_with_offset(self, service, monkeypatch):
        """長い本文は READ_NOTE_CHARS ごとに区切り、offset で続きを読めることを確認する。"""
        body = 'x' * (READ_NOTE_CHARS + 10)
        monkeypatch.setattr(
            service,
            'read_note',
            lambda path: {'path': path, 'title': 't', 'body': body, 'github_url': ''},
        )
        toolbox = ConciergeToolbox(service)

        first = toolbox.execute('read_note', {'path': 'a.md'})
        second = toolbox.execute('read_note', {'path': 'a.md', 'offset': READ_NOTE_CHARS})

        first_result = json.loads(first.content)
        second_result = json.loads(second.content)
        assert len(first_result['text']) == READ_NOTE_CHARS
        assert first_result['truncated'] is True
        assert first.detail == f'{READ_NOTE_CHARS + 10}字中 1-{READ_NOTE_CHARS}字'
        assert second_result['text'] == 'x' * 10
        assert second_result['truncated'] is False

    @pytest.mark.parametrize(
        'path',
        ['../secret.md', '/etc/passwd.md', 'scripts/tool.md', '.git/config.md', 'a.txt', ''],
    )
    def test_invalid_path_is_an_error_result(self, service, path):
        """VaultPathError は例外にせず is_error のツール結果になることを確認する。"""
        outcome = ConciergeToolbox(service).execute('read_note', {'path': path})

        assert outcome.is_error
        assert outcome.sources == []

    def test_missing_note_is_an_error_result(self, service):
        """存在しないノートは is_error のツール結果になることを確認する。"""
        outcome = ConciergeToolbox(service).execute('read_note', {'path': 'nope/missing.md'})

        assert outcome.is_error
        assert 'nope/missing.md' in outcome.content

    def test_cannot_read_another_users_note(self, service, other_service):
        """B の clone にだけあるノートは A のサービスからは読めないことを確認する。"""
        path = '40_Knowledge/other-only.md'
        assert other_service.read_note(path)['body']

        outcome = ConciergeToolbox(service).execute('read_note', {'path': path})

        assert outcome.is_error
        assert 'B の本文' not in outcome.content


class TestConciergeToolboxListDir:
    def test_lists_the_root(self, service):
        """ルートの直下ディレクトリを返し、除外ディレクトリは出さないことを確認する。"""
        outcome = ConciergeToolbox(service).execute('list_dir', {})

        result = json.loads(outcome.content)
        names = [e['name'] for e in result['entries']]
        assert names == ['00_Inbox', '10_Daily', '40_Knowledge']
        assert all(e['type'] == 'dir' for e in result['entries'])
        assert result['truncated'] is False

    def test_lists_files_in_a_directory(self, service):
        """ディレクトリ直下の .md / .csv だけを返すことを確認する。"""
        outcome = ConciergeToolbox(service).execute('list_dir', {'path': '40_Knowledge'})

        names = [e['name'] for e in json.loads(outcome.content)['entries']]
        assert names == ['ledger.csv', 'sample.md', '別のノート.md']
        assert outcome.detail == '3件'

    def test_caps_the_number_of_entries(self, service, monkeypatch):
        """エントリ数は LIST_DIR_MAX_ENTRIES で打ち切り、truncated を立てることを確認する。"""
        entries = [
            {'name': f'n{i}.md', 'path': f'n{i}.md', 'type': 'file'}
            for i in range(LIST_DIR_MAX_ENTRIES + 5)
        ]
        monkeypatch.setattr(service, 'list_dir', lambda path: entries)

        result = json.loads(ConciergeToolbox(service).execute('list_dir', {}).content)

        assert len(result['entries']) == LIST_DIR_MAX_ENTRIES
        assert result['truncated'] is True

    @pytest.mark.parametrize('path', ['..', 'scripts', '.git', '/abs', 'a\\b'])
    def test_invalid_path_is_an_error_result(self, service, path):
        """validate_path と同じ規則に反するパスは is_error になることを確認する。"""
        outcome = ConciergeToolbox(service).execute('list_dir', {'path': path})

        assert outcome.is_error

    def test_missing_directory_is_an_error_result(self, service):
        """存在しないディレクトリは is_error になることを確認する。"""
        outcome = ConciergeToolbox(service).execute('list_dir', {'path': 'nope'})

        assert outcome.is_error


class TestConciergeToolboxExecute:
    def test_unknown_tool_is_an_error_result(self, indexing_service):
        """未知のツール名は is_error の結果になることを確認する。"""
        outcome = ConciergeToolbox(indexing_service).execute('write_note', {})

        assert outcome.is_error

    def test_unexpected_exception_becomes_a_generic_error(self, indexing_service, monkeypatch):
        """想定外の例外は内部情報を出さず汎用の失敗文言になることを確認する。"""

        def _boom(service, query, limit):
            raise RuntimeError('db password leaked')

        monkeypatch.setattr(ai_tools, 'hybrid_search', _boom)

        outcome = ConciergeToolbox(indexing_service).execute('search_vault', {'query': 'x'})

        assert outcome.is_error
        assert 'password' not in outcome.content

    def test_stops_returning_output_after_the_budget(self, service):
        """出力の合計が上限を超えたら本文の代わりに上限到達を返し、以後も同じになることを確認する。"""
        probe = ConciergeToolbox(service).execute(
            'read_note', {'path': '40_Knowledge/別のノート.md'}
        )
        toolbox = ConciergeToolbox(service, budget_chars=len(probe.content) + 10)

        first = toolbox.execute('read_note', {'path': '40_Knowledge/別のノート.md'})
        second = toolbox.execute('read_note', {'path': '40_Knowledge/sample.md'})
        third = toolbox.execute('list_dir', {})

        assert not first.is_error
        assert toolbox.used_chars == len(first.content)
        assert second.content == BUDGET_EXHAUSTED_MESSAGE
        assert second.sources == []
        assert third.content == BUDGET_EXHAUSTED_MESSAGE
        assert toolbox.budget_exhausted is True

    def test_errors_do_not_consume_the_budget(self, service):
        """エラー結果は出力上限に数えないことを確認する。"""
        toolbox = ConciergeToolbox(service)

        toolbox.execute('read_note', {'path': '../x.md'})

        assert toolbox.used_chars == 0

"""``/api/vault/`` 各エンドポイントのステータスと応答形状を検証する。

Anthropic / OpenAI は呼ばない（Anthropic クライアントを台本どおりに答える偽物へ差し替える）。
SSE は ``response.streaming_content`` を結合して順序を確認する。
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from vault import ai_service
from vault import api as vault_api
from vault import indexer as indexer_module
from vault.indexer import full_reindex
from vault.models import ChatMessage, ChatThread, Note, VoiceSession
from vault.services import VaultBusyError, VaultPushError
from vault.tests.conftest import make_vault_config, unique_email


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def indexed_vault(service):
    """clone 済み vault をインデックスした状態にする。"""
    full_reindex(service, embed=False)
    return service


class _FakeAnthropicStream:
    """``client.messages.stream()`` の代役（1 ラウンド分を台本どおりに返す）。"""

    def __init__(self, texts, tool_uses=()):
        self.text_stream = iter(texts)
        blocks = [SimpleNamespace(type='text', text=''.join(texts))] if texts else []
        blocks += [
            SimpleNamespace(type='tool_use', id=tool_id, name=name, input=tool_input)
            for tool_id, name, tool_input in tool_uses
        ]
        stop_reason = 'tool_use' if tool_uses else 'end_turn'
        self._message = SimpleNamespace(content=blocks, stop_reason=stop_reason)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self._message


def _install_fake_anthropic(monkeypatch, settings, *rounds):
    """ラウンドの台本を順に返す Anthropic クライアントを差し込む。"""
    settings.ANTHROPIC_API_KEY = 'test-key'
    queue = list(rounds)
    client = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: queue.pop(0)))
    monkeypatch.setattr(ai_service.anthropic, 'Anthropic', lambda **kw: client)


def _sse_events(response) -> list[dict]:
    """SSE レスポンスを結合して data イベントの JSON を順に返す。"""
    body = b''.join(response.streaming_content).decode('utf-8')
    return [
        json.loads(line[len('data: ') :])
        for line in body.split('\n\n')
        if line.startswith('data: ')
    ]


class TestVaultApiAuthentication:
    @pytest.mark.parametrize(
        'method,path',
        [
            ('get', '/api/vault/status/'),
            ('post', '/api/vault/sync/'),
            ('get', '/api/vault/tree/'),
            ('get', '/api/vault/notes/?path=00_Inbox/keep.md'),
            ('get', '/api/vault/resolve/?name=x'),
            ('get', '/api/vault/search/?q=x'),
            ('post', '/api/vault/capture/'),
            ('get', '/api/vault/chat/threads/'),
            ('post', '/api/vault/chat/threads/1/messages/1/speech/'),
            # voice/tools/search/ は ElevenLabs からの Webhook なので JWT を持たない
            # （共有秘密ヘッダで守る。ここには入れない）。
            ('post', '/api/vault/voice/sessions/'),
            ('get', '/api/vault/voice/credits/'),
        ],
    )
    def test_requires_bearer_token(self, client, db, method, path):
        """認証なしのアクセスは 401 になることを確認する。"""
        response = getattr(client, method)(path)

        assert response.status_code == 401


class TestVaultApiGetStatus:
    def test_returns_counts_and_branch(self, client, auth_headers, indexed_vault):
        """branch とインデックス件数を返すことを確認する。"""
        response = client.get('/api/vault/status/', **auth_headers)

        data = response.json()
        assert response.status_code == 200
        assert data['branch'] == 'main'
        assert data['note_count'] == Note.objects.count()
        assert data['configured'] is True
        assert data['embedding_enabled'] is False
        assert data['speech_enabled'] is False
        assert data['voice_enabled'] is False
        assert data['github_repo_url'] == 'https://github.com/example/vault'

    def test_reports_speech_enabled_when_elevenlabs_key_is_set(
        self, client, auth_headers, vault_config, settings
    ):
        """ELEVENLABS_API_KEY があれば speech_enabled が true になることを確認する。"""
        settings.ELEVENLABS_API_KEY = 'xi-test'

        data = client.get('/api/vault/status/', **auth_headers).json()

        assert data['speech_enabled'] is True

    def test_reports_voice_enabled_when_all_three_settings_are_set(
        self, client, auth_headers, vault_config, settings
    ):
        """キー・Agent ID・共有秘密がそろえば voice_enabled が true になることを確認する。"""
        settings.ELEVENLABS_API_KEY = 'xi-test'
        settings.ELEVENLABS_AGENT_ID = 'agent-test'
        settings.VOICE_TOOL_SECRET = 'tool-secret'

        data = client.get('/api/vault/status/', **auth_headers).json()

        assert data['voice_enabled'] is True

    def test_reports_voice_disabled_without_the_agent_id(
        self, client, auth_headers, vault_config, settings
    ):
        """Agent ID が欠けていれば voice_enabled が false のままであることを確認する。"""
        settings.ELEVENLABS_API_KEY = 'xi-test'
        settings.ELEVENLABS_AGENT_ID = ''
        settings.VOICE_TOOL_SECRET = 'tool-secret'

        data = client.get('/api/vault/status/', **auth_headers).json()

        assert data['voice_enabled'] is False

    def test_reports_null_before_first_sync(self, client, auth_headers, vault_config):
        """一度も同期していなければ head_commit などが null であることを確認する。"""
        data = client.get('/api/vault/status/', **auth_headers).json()

        assert data['head_commit'] is None
        assert data['last_synced_at'] is None


class TestVaultApiSyncVault:
    def test_returns_sync_result(self, client, auth_headers, service):
        """同期結果が契約どおりの形で返ることを確認する。"""
        response = client.post('/api/vault/sync/', **auth_headers)

        data = response.json()
        assert response.status_code == 200
        assert set(data) == {
            'pulled',
            'head_commit',
            'changed',
            'indexed',
            'removed',
            'embedded_chunks',
            'duration_ms',
        }
        assert data['indexed'] > 0

    def test_returns_409_while_another_sync_runs(
        self, client, auth_headers, service, monkeypatch
    ):
        """sync が実行中なら 409 を返すことを確認する。"""

        def _busy():
            raise VaultBusyError('sync already running')

        monkeypatch.setattr(vault_api, 'sync_and_index', lambda *a, **kw: _busy())

        response = client.post('/api/vault/sync/', **auth_headers)

        assert response.status_code == 409
        assert response.json()['detail'] == 'sync already running'

    def test_returns_409_when_lock_is_actually_held(self, client, auth_headers, service):
        """実際にロックを保持した状態でも 409 になることを確認する。"""
        with service.lock():
            response = client.post('/api/vault/sync/', **auth_headers)

        assert response.status_code == 409


class TestVaultApiGetTree:
    def test_returns_sorted_tree(self, client, auth_headers, indexed_vault):
        """dir → file、名前順のツリーを返すことを確認する。"""
        response = client.get('/api/vault/tree/', **auth_headers)

        root = response.json()['root']
        assert response.status_code == 200
        assert root['path'] == ''
        assert [c['name'] for c in root['children']] == ['00_Inbox', '10_Daily', '40_Knowledge']

    def test_excludes_excluded_directories(self, client, auth_headers, indexed_vault):
        """除外ディレクトリを含めないことを確認する。"""
        root = client.get('/api/vault/tree/', **auth_headers).json()['root']

        assert 'scripts' not in {c['name'] for c in root['children']}

    def test_includes_csv_files(self, client, auth_headers, indexed_vault):
        """`.csv` がファイルノードとしてツリーに出ることを確認する。"""
        root = client.get('/api/vault/tree/', **auth_headers).json()['root']
        knowledge = next(c for c in root['children'] if c['name'] == '40_Knowledge')
        ledger = next(c for c in knowledge['children'] if c['name'] == 'ledger.csv')

        assert ledger['type'] == 'file'
        assert ledger['path'] == '40_Knowledge/ledger.csv'
        assert ledger['title'] == 'ledger'


class TestVaultApiGetNote:
    def test_returns_content_frontmatter_and_body(self, client, auth_headers, indexed_vault):
        """content / frontmatter / body を分けて返すことを確認する。"""
        response = client.get(
            '/api/vault/notes/', {'path': '40_Knowledge/sample.md'}, **auth_headers
        )

        data = response.json()
        assert response.status_code == 200
        assert data['title'] == 'サンプル知識'
        assert data['frontmatter']['tags'] == ['demo', 'python']
        assert data['content'].startswith('---')
        assert data['body'].startswith('# サンプル知識')
        assert data['github_url'].endswith('?plain=1')

    def test_returns_backlinks_from_the_index(self, client, auth_headers, indexed_vault):
        """このノートを [[…]] で参照するノートを backlinks に返すことを確認する。"""
        data = client.get(
            '/api/vault/notes/', {'path': '40_Knowledge/別のノート.md'}, **auth_headers
        ).json()

        assert [b['path'] for b in data['backlinks']] == ['40_Knowledge/sample.md']

    def test_returns_empty_backlinks_when_unreferenced(self, client, auth_headers, indexed_vault):
        """参照が無ければ backlinks は空配列であることを確認する。"""
        data = client.get(
            '/api/vault/notes/', {'path': '10_Daily/2020-01-01.md'}, **auth_headers
        ).json()

        assert data['backlinks'] == []

    def test_returns_csv_as_raw_body(self, client, auth_headers, indexed_vault):
        """CSV は body に生の CSV、frontmatter は空で返すことを確認する。"""
        response = client.get(
            '/api/vault/notes/', {'path': '40_Knowledge/ledger.csv'}, **auth_headers
        )

        data = response.json()
        assert response.status_code == 200
        assert data['title'] == 'ledger'
        assert data['frontmatter'] == {}
        assert data['body'] == data['content']
        assert data['body'].splitlines()[0] == 'id,item,status'
        assert data['backlinks'] == []

    @pytest.mark.parametrize(
        'bad_path',
        ['../secret.md', '/etc/passwd.md', 'scripts/tool.md', 'notes/file.txt', '../secret.csv'],
    )
    def test_returns_400_for_unsafe_path(self, client, auth_headers, indexed_vault, bad_path):
        """安全規則に反するパスは 400 になることを確認する。"""
        response = client.get('/api/vault/notes/', {'path': bad_path}, **auth_headers)

        assert response.status_code == 400

    def test_returns_404_for_missing_note(self, client, auth_headers, indexed_vault):
        """存在しないノートは 404 になることを確認する。"""
        response = client.get('/api/vault/notes/', {'path': '00_Inbox/nope.md'}, **auth_headers)

        assert response.status_code == 404


class TestVaultApiResolveWikilink:
    def test_resolves_by_frontmatter_title(self, client, auth_headers, indexed_vault):
        """frontmatter の title でパスに解決できることを確認する。"""
        response = client.get('/api/vault/resolve/', {'name': 'サンプル知識'}, **auth_headers)

        assert response.status_code == 200
        assert response.json()['path'] == '40_Knowledge/sample.md'

    def test_resolves_by_filename(self, client, auth_headers, indexed_vault):
        """ファイル名（.md 抜き）でも解決できることを確認する。"""
        response = client.get('/api/vault/resolve/', {'name': 'keep'}, **auth_headers)

        assert response.status_code == 200
        assert response.json()['path'] == '00_Inbox/keep.md'

    def test_resolves_by_folder_path(self, client, auth_headers, indexed_vault):
        """フォルダ付きで書かれた link（``[[40_Knowledge/sample]]``）を解決できることを確認する。"""
        response = client.get(
            '/api/vault/resolve/', {'name': '40_Knowledge/sample'}, **auth_headers
        )

        assert response.status_code == 200
        assert response.json()['path'] == '40_Knowledge/sample.md'

    def test_folder_path_must_start_at_a_folder_boundary(self, client, auth_headers, indexed_vault):
        """フォルダ名の途中から始まる末尾パス（``Knowledge/sample``）は解決しないことを確認する。"""
        response = client.get('/api/vault/resolve/', {'name': 'Knowledge/sample'}, **auth_headers)

        assert response.status_code == 404

    def test_resolves_a_name_written_with_its_extension(self, client, auth_headers, indexed_vault):
        """``[[ledger.csv]]`` のように拡張子付きで書かれた名前を解決できることを確認する。"""
        response = client.get('/api/vault/resolve/', {'name': 'ledger.csv'}, **auth_headers)

        assert response.status_code == 200
        assert response.json()['path'] == '40_Knowledge/ledger.csv'

    def test_resolves_a_markdown_name_written_with_its_extension(
        self, client, auth_headers, indexed_vault
    ):
        """``[[keep.md]]`` も ``00_Inbox/keep.md`` へ解決できることを確認する。"""
        response = client.get('/api/vault/resolve/', {'name': 'keep.md'}, **auth_headers)

        assert response.status_code == 200
        assert response.json()['path'] == '00_Inbox/keep.md'

    def test_ignores_heading_and_alias_suffixes(self, client, auth_headers, indexed_vault):
        """#見出し や |別名 を落として解決することを確認する。"""
        response = client.get(
            '/api/vault/resolve/', {'name': 'サンプル知識#使い方'}, **auth_headers
        )

        assert response.json()['path'] == '40_Knowledge/sample.md'

    def test_prefers_the_shallowest_path_on_duplicates(
        self, client, auth_headers, indexed_vault, user
    ):
        """同名が複数あるときは最も浅いパスを返すことを確認する。"""
        Note.objects.create(
            user=user, path='deep/deeper/同名.md', title='同名', content_hash='a'
        )
        Note.objects.create(user=user, path='同名.md', title='同名', content_hash='b')

        response = client.get('/api/vault/resolve/', {'name': '同名'}, **auth_headers)

        assert response.json()['path'] == '同名.md'

    def test_returns_404_when_not_found(self, client, auth_headers, indexed_vault):
        """解決できなければ 404 になることを確認する。"""
        response = client.get('/api/vault/resolve/', {'name': '存在しない'}, **auth_headers)

        assert response.status_code == 404

    def test_falls_back_to_csv_when_no_markdown_matches(self, client, auth_headers, indexed_vault):
        """同名の `.md` が無いときだけ `.csv` へ解決することを確認する（AI の台帳引用用）。"""
        response = client.get('/api/vault/resolve/', {'name': 'ledger'}, **auth_headers)

        assert response.status_code == 200
        assert response.json()['path'] == '40_Knowledge/ledger.csv'

    def test_prefers_markdown_over_csv_with_the_same_name(
        self, client, auth_headers, indexed_vault, user
    ):
        """同名の `.md` と `.csv` があるときは `.md` が勝つことを確認する。"""
        Note.objects.create(
            user=user, path='90_Archive/ledger.md', title='ledger', content_hash='x'
        )
        response = client.get('/api/vault/resolve/', {'name': 'ledger'}, **auth_headers)

        assert response.status_code == 200
        assert response.json()['path'] == '90_Archive/ledger.md'


class TestVaultApiSearchNotes:
    def test_returns_matching_notes(self, client, auth_headers, indexed_vault):
        """本文一致のノートを結果に返すことを確認する。"""
        response = client.get('/api/vault/search/', {'q': 'alpha'}, **auth_headers)

        data = response.json()
        assert response.status_code == 200
        assert data['query'] == 'alpha'
        assert '10_Daily/2020-01-01.md' in {r['path'] for r in data['results']}

    def test_result_shape_matches_contract(self, client, auth_headers, indexed_vault):
        """結果が契約どおりのフィールドを持ち、本文を含まないことを確認する。"""
        data = client.get('/api/vault/search/', {'q': 'alpha'}, **auth_headers).json()

        result = data['results'][0]
        assert set(result) == {
            'path',
            'title',
            'heading',
            'snippet',
            'score',
            'modified_at',
            'github_url',
        }

    def test_terms_are_combined_with_and(self, client, auth_headers, indexed_vault):
        """スペース区切りが AND 条件になることを確認する。

        AND はチャンク単位で効く。``alpha`` 単独なら sample.md も日次ノートも
        ヒットするが、両方の語を含むチャンクを持つのは日次ノートだけ。
        """
        both = client.get('/api/vault/search/', {'q': 'alpha beta'}, **auth_headers).json()
        single = client.get('/api/vault/search/', {'q': 'alpha'}, **auth_headers).json()

        assert {r['path'] for r in both['results']} == {'10_Daily/2020-01-01.md'}
        assert {r['path'] for r in single['results']} == {
            '10_Daily/2020-01-01.md',
            '40_Knowledge/sample.md',
        }

    def test_hits_csv_cell_with_row_range_heading(self, client, auth_headers, indexed_vault):
        """CSV のセルの値で検索でき、heading に行範囲が入ることを確認する。"""
        data = client.get('/api/vault/search/', {'q': 'zetacell'}, **auth_headers).json()

        assert [(r['path'], r['heading']) for r in data['results']] == [
            ('40_Knowledge/ledger.csv', 'rows 2-4')
        ]
        assert 'zetacell' in data['results'][0]['snippet']

    def test_empty_query_returns_400(self, client, auth_headers, indexed_vault):
        """空のクエリは 400 になることを確認する。"""
        response = client.get('/api/vault/search/', {'q': '  '}, **auth_headers)

        assert response.status_code == 400

    def test_limit_caps_the_number_of_results(self, client, auth_headers, indexed_vault):
        """limit で件数を絞れることを確認する。"""
        data = client.get(
            '/api/vault/search/', {'q': 'alpha', 'limit': 1}, **auth_headers
        ).json()

        assert len(data['results']) == 1


class TestVaultApiCaptureNote:
    def test_creates_note_and_returns_201(self, client, auth_headers, service):
        """Inbox に新規ノートを作り 201 を返すことを確認する。"""
        response = client.post(
            '/api/vault/capture/',
            data=json.dumps({'title': 'API から', 'body': '本文'}),
            content_type='application/json',
            **auth_headers,
        )

        data = response.json()
        assert response.status_code == 201
        assert data['path'].startswith('00_Inbox/')
        assert data['title'] == 'API から'
        assert data['pushed'] is True
        assert (service.clone_dir / data['path']).exists()

    def test_indexes_the_new_note_for_keyword_search(self, client, auth_headers, service):
        """保存直後から（同期を待たずに）キーワード検索に出ることを確認する。"""
        response = client.post(
            '/api/vault/capture/',
            data=json.dumps({'title': 'すぐ探す', 'body': 'kappaword を含む本文'}),
            content_type='application/json',
            **auth_headers,
        )

        found = client.get('/api/vault/search/', {'q': 'kappaword'}, **auth_headers).json()
        assert response.status_code == 201
        assert response.json()['path'] in {item['path'] for item in found['results']}

    def test_empty_title_uses_generated_name(self, client, auth_headers, service):
        """タイトルが空でも自動命名で作成できることを確認する。"""
        response = client.post(
            '/api/vault/capture/',
            data=json.dumps({'title': '', 'body': 'メモ'}),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 201
        assert response.json()['path'].endswith('-memo.md')

    def test_returns_502_when_push_fails(self, client, auth_headers, service, monkeypatch):
        """push に失敗したら 502 を返すことを確認する。"""

        def _fail(*args, **kwargs):
            raise VaultPushError('push failed')

        monkeypatch.setattr(type(service), 'create_inbox_note', _fail)

        response = client.post(
            '/api/vault/capture/',
            data=json.dumps({'title': '送れない', 'body': ''}),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 502

    def test_rejects_an_over_long_title(self, client, auth_headers, service):
        """上限を超えるタイトルはサーバエラーにせず 4xx で弾くことを確認する。

        スキーマの ``max_length``（422）とサービス層の ``title too long``（400）で
        二重に止めている。
        """
        response = client.post(
            '/api/vault/capture/',
            data=json.dumps({'title': 'あ' * 300, 'body': '本文'}),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code in (400, 422)

    def test_rejects_an_over_long_body(self, client, auth_headers, service):
        """本文の上限を超えたら 422 で弾くことを確認する。"""
        response = client.post(
            '/api/vault/capture/',
            data=json.dumps({'title': '長い本文', 'body': 'あ' * 100_001}),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 422

    def test_accepts_a_long_but_allowed_title(self, client, auth_headers, service):
        """上限内の長い日本語タイトルは作成できることを確認する。"""
        response = client.post(
            '/api/vault/capture/',
            data=json.dumps({'title': 'あ' * 100, 'body': '本文'}),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 201
        assert (service.clone_dir / response.json()['path']).is_file()

    def test_returns_409_while_locked(self, client, auth_headers, service):
        """ロック中の capture は 409 になることを確認する。"""
        with service.lock():
            response = client.post(
                '/api/vault/capture/',
                data=json.dumps({'title': 'ロック中', 'body': ''}),
                content_type='application/json',
                **auth_headers,
            )

        assert response.status_code == 409


class TestVaultApiIndexCapturedNote:
    def test_indexes_without_embedding(self, service, monkeypatch, settings):
        """キーワード検索用に索引へ入れ、embedding は作らないことを確認する。"""
        settings.OPENAI_API_KEY = 'test-key'
        monkeypatch.setattr(
            indexer_module, 'embed_texts', lambda texts: pytest.fail('embedding requested')
        )

        vault_api._index_captured_note(service, '40_Knowledge/sample.md')

        note = Note.objects.get(user=service.user, path='40_Knowledge/sample.md')
        assert note.chunks.filter(embedding__isnull=True).count() == note.chunks.count()

    def test_swallows_indexing_errors(self, service, monkeypatch):
        """索引に失敗しても例外を外へ出さないことを確認する（メモは保存済みのため）。"""

        def _boom(*args, **kwargs):
            raise RuntimeError('index failed')

        monkeypatch.setattr(vault_api, 'index_paths', _boom)

        vault_api._index_captured_note(service, '40_Knowledge/sample.md')

        assert not Note.objects.filter(user=service.user).exists()


class TestVaultApiListThreads:
    def test_returns_only_own_threads_newest_first(self, client, auth_headers, user, vault_config):
        """自分のスレッドだけを更新の新しい順で返すことを確認する。"""
        other = get_user_model().objects.create_user(email=unique_email('other0'), password='x')
        ChatThread.objects.create(user=other, title='他人のスレッド')
        old = ChatThread.objects.create(user=user, title='古い')
        new = ChatThread.objects.create(user=user, title='新しい')

        data = client.get('/api/vault/chat/threads/', **auth_headers).json()

        assert [t['id'] for t in data] == [new.id, old.id]
        assert '他人のスレッド' not in {t['title'] for t in data}

    def test_includes_message_count(self, client, auth_headers, user, vault_config):
        """message_count に発言数が入ることを確認する。"""
        thread = ChatThread.objects.create(user=user, title='t')
        ChatMessage.objects.create(thread=thread, role='user', content='a')
        ChatMessage.objects.create(thread=thread, role='assistant', content='b')

        data = client.get('/api/vault/chat/threads/', **auth_headers).json()

        assert data[0]['message_count'] == 2


class TestVaultApiCreateThread:
    def test_creates_thread_with_201(self, client, auth_headers, user, vault_config):
        """スレッドを作って 201 を返すことを確認する。"""
        response = client.post(
            '/api/vault/chat/threads/',
            data=json.dumps({'title': '相談'}),
            content_type='application/json',
            **auth_headers,
        )

        data = response.json()
        assert response.status_code == 201
        assert data['title'] == '相談'
        assert data['message_count'] == 0
        assert ChatThread.objects.get(id=data['id']).user == user


class TestVaultApiGetThread:
    def test_returns_messages_in_order(self, client, auth_headers, user, vault_config):
        """発言を作成順で返すことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='t')
        ChatMessage.objects.create(thread=thread, role='user', content='質問')
        ChatMessage.objects.create(
            thread=thread,
            role='assistant',
            content='回答',
            sources=[{'path': 'a.md', 'title': 'a', 'heading': None, 'github_url': 'u'}],
        )

        data = client.get(f'/api/vault/chat/threads/{thread.id}/', **auth_headers).json()

        assert [m['role'] for m in data['messages']] == ['user', 'assistant']
        assert data['messages'][1]['sources'][0]['path'] == 'a.md'

    def test_returns_404_for_another_users_thread(self, client, auth_headers, vault_config):
        """他人のスレッドは 404 になることを確認する。"""
        other = get_user_model().objects.create_user(email=unique_email('other2'), password='x')
        thread = ChatThread.objects.create(user=other, title='他人')

        response = client.get(f'/api/vault/chat/threads/{thread.id}/', **auth_headers)

        assert response.status_code == 404


class TestVaultApiDeleteThread:
    def test_deletes_and_returns_204(self, client, auth_headers, user, vault_config):
        """自分のスレッドを削除して 204 を返すことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='消す')

        response = client.delete(f'/api/vault/chat/threads/{thread.id}/', **auth_headers)

        assert response.status_code == 204
        assert not ChatThread.objects.filter(id=thread.id).exists()

    def test_returns_404_for_another_users_thread(self, client, auth_headers, vault_config):
        """他人のスレッドは削除できず 404 になることを確認する。"""
        other = get_user_model().objects.create_user(email=unique_email('other3'), password='x')
        thread = ChatThread.objects.create(user=other, title='他人')

        response = client.delete(f'/api/vault/chat/threads/{thread.id}/', **auth_headers)

        assert response.status_code == 404
        assert ChatThread.objects.filter(id=thread.id).exists()


class TestVaultApiSendChatMessage:
    @pytest.fixture
    def fake_stream(self, monkeypatch, settings):
        """Anthropic 呼び出しを、ツールを使わず固定チャンクで答える 1 ラウンドに差し替える。"""
        _install_fake_anthropic(monkeypatch, settings, _FakeAnthropicStream(['回答の', '断片']))

    def test_streams_sources_then_deltas_then_done(
        self, client, auth_headers, user, indexed_vault, fake_stream
    ):
        """sources → delta → sources → done の順に SSE を流すことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='')

        response = client.post(
            f'/api/vault/chat/threads/{thread.id}/messages/',
            data=json.dumps({'message': 'alpha について教えて'}),
            content_type='application/json',
            **auth_headers,
        )

        events = _sse_events(response)
        assert response.status_code == 200
        assert response['Content-Type'] == 'text/event-stream'
        assert response['X-Accel-Buffering'] == 'no'
        assert 'sources' in events[0]
        assert [e['delta'] for e in events[1:-2]] == ['回答の', '断片']
        assert 'sources' in events[-2]
        assert events[-1]['done'] is True

    def test_saves_user_and_assistant_messages(
        self, client, auth_headers, user, indexed_vault, fake_stream
    ):
        """ユーザー発言と assistant 発言の両方を保存することを確認する。"""
        thread = ChatThread.objects.create(user=user, title='')

        response = client.post(
            f'/api/vault/chat/threads/{thread.id}/messages/',
            data=json.dumps({'message': 'alpha について教えて'}),
            content_type='application/json',
            **auth_headers,
        )
        events = _sse_events(response)

        messages = list(thread.messages.order_by('created_at', 'id'))
        assert [m.role for m in messages] == ['user', 'assistant']
        assert messages[1].content == '回答の断片'
        assert messages[1].id == events[-1]['message_id']

    def test_sources_omit_chunk_content(
        self, client, auth_headers, user, indexed_vault, fake_stream
    ):
        """sources イベントにノート本文を含めないことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='')

        response = client.post(
            f'/api/vault/chat/threads/{thread.id}/messages/',
            data=json.dumps({'message': 'alpha'}),
            content_type='application/json',
            **auth_headers,
        )

        sources = _sse_events(response)[0]['sources']
        assert sources
        assert all(set(s) == {'path', 'title', 'heading', 'github_url'} for s in sources)

    def test_sets_title_from_the_first_message(
        self, client, auth_headers, user, indexed_vault, fake_stream
    ):
        """title が空なら最初の発言の先頭 40 文字を入れることを確認する。"""
        thread = ChatThread.objects.create(user=user, title='')
        question = 'あ' * 60

        client.post(
            f'/api/vault/chat/threads/{thread.id}/messages/',
            data=json.dumps({'message': question}),
            content_type='application/json',
            **auth_headers,
        )

        thread.refresh_from_db()
        assert thread.title == 'あ' * 40

    def test_keeps_existing_title(self, client, auth_headers, user, indexed_vault, fake_stream):
        """既にタイトルがあれば上書きしないことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='決めたタイトル')

        client.post(
            f'/api/vault/chat/threads/{thread.id}/messages/',
            data=json.dumps({'message': '別の話'}),
            content_type='application/json',
            **auth_headers,
        )

        thread.refresh_from_db()
        assert thread.title == '決めたタイトル'

    def test_streams_error_event_on_failure(
        self, client, auth_headers, user, indexed_vault, monkeypatch
    ):
        """AI 呼び出しが失敗したら error イベントで終わることを確認する。"""

        def _boom(service, thread, question):
            raise RuntimeError('anthropic is down')
            yield  # pragma: no cover

        monkeypatch.setattr(vault_api, 'run_concierge', _boom)
        thread = ChatThread.objects.create(user=user, title='')

        response = client.post(
            f'/api/vault/chat/threads/{thread.id}/messages/',
            data=json.dumps({'message': 'alpha'}),
            content_type='application/json',
            **auth_headers,
        )

        events = _sse_events(response)
        assert 'error' in events[-1]
        assert not thread.messages.filter(role='assistant').exists()

    def test_streams_tool_events_and_saves_the_final_sources(
        self, client, auth_headers, user, indexed_vault, monkeypatch, settings
    ):
        """tool イベントと 2 回目の sources が流れ、2 回目を保存することを確認する。"""
        _install_fake_anthropic(
            monkeypatch,
            settings,
            _FakeAnthropicStream(
                ['台帳を読みます。'],
                [('tu_1', 'read_note', {'path': '40_Knowledge/ledger.csv'})],
            ),
            _FakeAnthropicStream(['closed です。']),
        )
        thread = ChatThread.objects.create(user=user, title='')

        response = client.post(
            f'/api/vault/chat/threads/{thread.id}/messages/',
            data=json.dumps({'message': 'alpha'}),
            content_type='application/json',
            **auth_headers,
        )

        events = _sse_events(response)
        tools = [e['tool'] for e in events if 'tool' in e]
        sources = [e['sources'] for e in events if 'sources' in e]
        assert [(t['id'], t['name'], t['status']) for t in tools] == [
            ('tu_1', 'read_note', 'start'),
            ('tu_1', 'read_note', 'done'),
        ]
        assert tools[0]['label'] == '読む: 40_Knowledge/ledger.csv'
        assert len(sources) == 2
        assert 'sources' in events[0]
        assert 'sources' in events[-2]
        assert ('40_Knowledge/ledger.csv', None) in {(s['path'], s['heading']) for s in sources[1]}
        delta = ''.join(e['delta'] for e in events if 'delta' in e)
        assert delta == '台帳を読みます。\n\nclosed です。'
        saved = thread.messages.get(role='assistant')
        assert saved.sources == sources[1]
        assert saved.content == delta

    def test_returns_404_for_another_users_thread(self, client, auth_headers, indexed_vault, db):
        """他人のスレッドには送信できないことを確認する。"""
        other = get_user_model().objects.create_user(email=unique_email('other4'), password='x')
        thread = ChatThread.objects.create(user=other, title='他人')

        response = client.post(
            f'/api/vault/chat/threads/{thread.id}/messages/',
            data=json.dumps({'message': 'x'}),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 404


class TestVaultApiSpeakChatMessage:
    @pytest.fixture
    def assistant_message(self, user):
        """読み上げ対象になる assistant 発言を 1 件用意する。"""
        thread = ChatThread.objects.create(user=user, title='t')
        return ChatMessage.objects.create(
            thread=thread, role=ChatMessage.ROLE_ASSISTANT, content='## 要点\n\n**こんにちは**。'
        )

    @pytest.fixture
    def fake_synthesize(self, settings, monkeypatch):
        """ElevenLabs 呼び出しを固定バイト列に差し替え、渡されたテキストを記録する。"""
        settings.ELEVENLABS_API_KEY = 'xi-test'
        calls: list[str] = []

        def _synthesize(text):
            calls.append(text)
            return b'ID3fake-audio'

        monkeypatch.setattr(vault_api, 'synthesize_speech', _synthesize)
        return calls

    def _speak(self, client, auth_headers, message):
        return client.post(
            f'/api/vault/chat/threads/{message.thread_id}/messages/{message.id}/speech/',
            **auth_headers,
        )

    def test_synthesizes_and_returns_audio(
        self, client, auth_headers, vault_config, assistant_message, fake_synthesize
    ):
        """Markdown を平文にして合成し、audio/mpeg で返すことを確認する。"""
        response = self._speak(client, auth_headers, assistant_message)

        assert response.status_code == 200
        assert response['Content-Type'] == 'audio/mpeg'
        assert response['X-Speech-Cached'] == 'false'
        assert response.content == b'ID3fake-audio'
        assert fake_synthesize == ['要点\n\nこんにちは。']

    def test_saves_audio_under_the_tenant_directory(
        self, client, auth_headers, vault_config, assistant_message, fake_synthesize, media_root
    ):
        """音声を private/chat_audio/<user>/<thread>/<id>.mp3 に保存することを確認する。"""
        self._speak(client, auth_headers, assistant_message)

        assistant_message.refresh_from_db()
        thread = assistant_message.thread
        expected = f'chat_audio/{thread.user_id}/{thread.id}/{assistant_message.id}.mp3'
        assert assistant_message.audio.name == expected
        assert (media_root / 'private' / expected).read_bytes() == b'ID3fake-audio'
        assert assistant_message.has_audio is True

    def test_returns_saved_audio_without_calling_elevenlabs_again(
        self, client, auth_headers, vault_config, assistant_message, fake_synthesize
    ):
        """2 回目は保存済みの音声を返し、ElevenLabs を呼ばないことを確認する。"""
        self._speak(client, auth_headers, assistant_message)

        response = self._speak(client, auth_headers, assistant_message)

        assert response.status_code == 200
        assert response['X-Speech-Cached'] == 'true'
        assert b''.join(response.streaming_content) == b'ID3fake-audio'
        assert len(fake_synthesize) == 1

    def test_serves_saved_audio_even_when_speech_is_disabled(
        self, client, auth_headers, vault_config, assistant_message, fake_synthesize, settings
    ):
        """API キーを外しても保存済みの音声は返すことを確認する。"""
        self._speak(client, auth_headers, assistant_message)
        settings.ELEVENLABS_API_KEY = ''

        response = self._speak(client, auth_headers, assistant_message)

        assert response.status_code == 200
        assert response['X-Speech-Cached'] == 'true'

    def test_resynthesizes_when_the_file_is_missing(
        self, client, auth_headers, vault_config, assistant_message, fake_synthesize, media_root
    ):
        """DB に名前が残っていてファイルが無ければ合成し直すことを確認する。"""
        self._speak(client, auth_headers, assistant_message)
        assistant_message.refresh_from_db()
        (media_root / 'private' / assistant_message.audio.name).unlink()

        response = self._speak(client, auth_headers, assistant_message)

        assert response.status_code == 200
        assert response['X-Speech-Cached'] == 'false'
        assert len(fake_synthesize) == 2

    def test_deleting_the_thread_removes_the_audio_file(
        self,
        client,
        auth_headers,
        vault_config,
        assistant_message,
        fake_synthesize,
        media_root,
        django_capture_on_commit_callbacks,
    ):
        """スレッド削除でファイルも消えることを確認する（django-cleanup、commit 後）。"""
        self._speak(client, auth_headers, assistant_message)
        assistant_message.refresh_from_db()
        path = media_root / 'private' / assistant_message.audio.name
        assert path.exists()

        with django_capture_on_commit_callbacks(execute=True):
            client.delete(
                f'/api/vault/chat/threads/{assistant_message.thread_id}/', **auth_headers
            )

        assert not path.exists()

    def test_thread_detail_reports_has_audio(
        self, client, auth_headers, vault_config, assistant_message, fake_synthesize
    ):
        """スレッド詳細の has_audio が保存の前後で切り替わることを確認する。"""
        url = f'/api/vault/chat/threads/{assistant_message.thread_id}/'
        assert client.get(url, **auth_headers).json()['messages'][0]['has_audio'] is False

        self._speak(client, auth_headers, assistant_message)

        assert client.get(url, **auth_headers).json()['messages'][0]['has_audio'] is True

    def test_returns_502_when_audio_storage_save_fails(
        self, client, auth_headers, vault_config, assistant_message, fake_synthesize, monkeypatch
    ):
        """音声保存先が失敗したら 502 にして DB に保存済み扱いを残さないことを確認する。"""

        def _fail_save(*args, **kwargs):
            raise OSError('storage denied')

        monkeypatch.setattr(type(assistant_message.audio), 'save', _fail_save)

        response = self._speak(client, auth_headers, assistant_message)

        assert response.status_code == 502
        assert response.json() == {'detail': 'speech synthesis failed'}
        assistant_message.refresh_from_db()
        assert assistant_message.audio.name == ''

    def test_returns_503_when_not_configured(
        self, client, auth_headers, vault_config, assistant_message, settings
    ):
        """API キーが無ければ 503 speech not configured を返すことを確認する。"""
        settings.ELEVENLABS_API_KEY = ''

        response = self._speak(client, auth_headers, assistant_message)

        assert response.status_code == 503
        assert response.json() == {'detail': 'speech not configured'}

    def test_returns_422_when_nothing_to_read(
        self, client, auth_headers, vault_config, assistant_message, fake_synthesize
    ):
        """記号だけの発言は 422 にして ElevenLabs を呼ばないことを確認する。"""
        assistant_message.content = '---\n\n***\n'
        assistant_message.save(update_fields=['content'])

        response = self._speak(client, auth_headers, assistant_message)

        assert response.status_code == 422
        assert fake_synthesize == []

    def test_returns_502_when_synthesis_fails(
        self, client, auth_headers, vault_config, assistant_message, settings, monkeypatch
    ):
        """ElevenLabs が失敗したら 502 で、何も保存しないことを確認する。"""
        settings.ELEVENLABS_API_KEY = 'xi-test'

        def _boom(text):
            raise vault_api.SpeechSynthesisError('down')

        monkeypatch.setattr(vault_api, 'synthesize_speech', _boom)

        response = self._speak(client, auth_headers, assistant_message)

        assert response.status_code == 502
        assert response.json() == {'detail': 'speech synthesis failed'}
        assistant_message.refresh_from_db()
        assert assistant_message.has_audio is False

    def test_returns_404_for_user_messages(
        self, client, auth_headers, vault_config, assistant_message, fake_synthesize
    ):
        """ユーザー発言は読み上げ対象外（404）であることを確認する。"""
        question = ChatMessage.objects.create(
            thread=assistant_message.thread, role=ChatMessage.ROLE_USER, content='質問'
        )

        response = self._speak(client, auth_headers, question)

        assert response.status_code == 404
        assert fake_synthesize == []

    def test_returns_404_when_message_belongs_to_another_thread(
        self, client, auth_headers, user, vault_config, assistant_message, fake_synthesize
    ):
        """URL のスレッドと発言の組み合わせが違えば 404 にすることを確認する。"""
        other_thread = ChatThread.objects.create(user=user, title='別')

        response = client.post(
            f'/api/vault/chat/threads/{other_thread.id}/messages/{assistant_message.id}/speech/',
            **auth_headers,
        )

        assert response.status_code == 404


@pytest.fixture
def voice_settings(settings):
    """音声対話が有効になる 3 つの設定を入れる（conftest は空にしている）。"""
    settings.ELEVENLABS_API_KEY = 'xi-test'
    settings.ELEVENLABS_AGENT_ID = 'agent-test'
    settings.VOICE_TOOL_SECRET = 'tool-secret'
    return settings


@pytest.fixture
def fake_conversation_token(monkeypatch):
    """ElevenLabs の会話トークン取得を固定値に差し替える。"""
    monkeypatch.setattr(vault_api, 'fetch_conversation_token', lambda: 'tok-1')


class TestVaultApiCreateVoiceSession:
    def test_returns_the_connection_payload(
        self, client, auth_headers, vault_config, voice_settings, fake_conversation_token, user
    ):
        """契約どおりのトークン・セッション・Agent ID を返すことを確認する。"""
        response = client.post('/api/vault/voice/sessions/', **auth_headers)

        data = response.json()
        assert response.status_code == 200
        assert set(data) == {'conversation_token', 'vault_session', 'expires_at', 'agent_id'}
        assert data['conversation_token'] == 'tok-1'
        assert data['agent_id'] == 'agent-test'
        session = VoiceSession.objects.get(token=data['vault_session'])
        assert session.user == user

    def test_returns_503_when_voice_is_not_configured(
        self, client, auth_headers, vault_config, settings
    ):
        """設定が欠けていれば 503 voice not configured を返すことを確認する。"""
        settings.ELEVENLABS_AGENT_ID = ''

        response = client.post('/api/vault/voice/sessions/', **auth_headers)

        assert response.status_code == 503
        assert response.json() == {'detail': 'voice not configured'}

    def test_returns_502_and_creates_no_session_when_the_token_fails(
        self, client, auth_headers, vault_config, voice_settings, monkeypatch
    ):
        """トークンを取れなければ 502 で、セッションも作らないことを確認する。"""

        def _boom():
            raise vault_api.VoiceSessionError('down')

        monkeypatch.setattr(vault_api, 'fetch_conversation_token', _boom)

        response = client.post('/api/vault/voice/sessions/', **auth_headers)

        assert response.status_code == 502
        assert response.json() == {'detail': 'voice session failed'}
        assert not VoiceSession.objects.exists()

    def test_returns_409_when_the_vault_is_not_configured(
        self, client, auth_headers, vault_env, db, voice_settings, fake_conversation_token
    ):
        """vault 未設定なら 409 を返すことを確認する。"""
        response = client.post('/api/vault/voice/sessions/', **auth_headers)

        assert response.status_code == 409
        assert response.json() == {'detail': 'vault not configured'}


@pytest.fixture
def fake_credits(monkeypatch):
    """ElevenLabs の残高取得を固定値に差し替える（実 API は呼ばない）。"""
    credits = {
        'tier': 'starter',
        'used': 10150,
        'limit': 30000,
        'remaining': 19850,
        'resets_at': datetime(2026, 10, 10, 19, 23, 58, tzinfo=UTC),
    }
    monkeypatch.setattr(vault_api, 'fetch_credits', lambda: credits)
    return credits


class TestVaultApiGetVoiceCredits:
    URL = '/api/vault/voice/credits/'

    def test_returns_the_balance(self, client, auth_headers, vault_config, fake_credits):
        """契約どおりの 5 項目で残高を返すことを確認する。"""
        response = client.get(self.URL, **auth_headers)

        data = response.json()
        assert response.status_code == 200
        assert set(data) == {'tier', 'used', 'limit', 'remaining', 'resets_at'}
        assert data['tier'] == 'starter'
        assert data['used'] == 10150
        assert data['limit'] == 30000
        assert data['remaining'] == 19850

    def test_resets_at_is_iso_8601_utc(self, client, auth_headers, vault_config, fake_credits):
        """resets_at を Z 付きの ISO 8601（UTC）で返すことを確認する。"""
        data = client.get(self.URL, **auth_headers).json()

        assert data['resets_at'] == '2026-10-10T19:23:58Z'

    def test_returns_the_balance_without_a_vault_config(
        self, client, auth_headers, vault_env, db, fake_credits
    ):
        """vault 未設定のユーザーでも 409 にせず残高を返すことを確認する。

        読み上げ・音声対話の枠はサーバの API キーに紐づくもので、vault の
        設定とは無関係のため（API_CONTRACT §5b-3）。
        """
        response = client.get(self.URL, **auth_headers)

        assert response.status_code == 200
        assert response.json()['remaining'] == 19850

    def test_returns_503_when_the_api_key_is_missing(
        self, client, auth_headers, vault_config, vault_env
    ):
        """ELEVENLABS_API_KEY が無ければ 503 speech not configured を返すことを確認する。"""
        vault_env.ELEVENLABS_API_KEY = ''

        response = client.get(self.URL, **auth_headers)

        assert response.status_code == 503
        assert response.json() == {'detail': 'speech not configured'}

    def test_returns_502_when_elevenlabs_does_not_answer(
        self, client, auth_headers, vault_config, monkeypatch
    ):
        """ElevenLabs が残高を返さなければ 502 credits unavailable を返すことを確認する。"""

        def _boom():
            raise vault_api.CreditsError('down')

        monkeypatch.setattr(vault_api, 'fetch_credits', _boom)

        response = client.get(self.URL, **auth_headers)

        assert response.status_code == 502
        assert response.json() == {'detail': 'credits unavailable'}


class TestVaultApiVoiceToolSearch:
    URL = '/api/vault/voice/tools/search/'

    @pytest.fixture
    def session_token(self, user, voice_settings):
        """A のための有効な ``vault_session``。"""
        return VoiceSession.objects.create(
            user=user, token='session-a', expires_at=timezone.now() + timedelta(minutes=30)
        ).token

    def _search(self, client, token, query='alpha', secret='tool-secret'):
        headers = {} if secret is None else {'HTTP_X_VAULT_TOOL_SECRET': secret}
        return client.post(
            self.URL,
            data=json.dumps({'query': query, 'vault_session': token}),
            content_type='application/json',
            **headers,
        )

    def test_returns_results_without_a_jwt(self, client, indexed_vault, session_token):
        """JWT 無しでも共有秘密とセッションだけで検索できることを確認する。"""
        response = self._search(client, session_token)

        data = response.json()
        assert response.status_code == 200
        assert data['count'] == len(data['results'])
        assert data['count'] > 0
        assert set(data['results'][0]) == {'note', 'heading', 'excerpt', 'path'}

    def test_returns_notes_from_the_sessions_vault(self, client, indexed_vault, session_token):
        """seed の架空ノートが結果に出ることを確認する。"""
        data = self._search(client, session_token, query='beta').json()

        assert '40_Knowledge/sample.md' in {result['path'] for result in data['results']}

    def test_returns_an_empty_list_when_nothing_matches(self, client, indexed_vault, session_token):
        """一致が無ければ空の結果を 200 で返すことを確認する。"""
        response = self._search(client, session_token, query='該当しない語')

        assert response.status_code == 200
        assert response.json() == {'results': [], 'count': 0}

    def test_caps_the_number_of_results(self, client, indexed_vault, session_token, voice_settings):
        """VOICE_TOOL_RESULT_LIMIT を超える件数は返さないことを確認する。"""
        voice_settings.VOICE_TOOL_RESULT_LIMIT = 1

        data = self._search(client, session_token).json()

        assert data['count'] <= 1

    def test_returns_401_without_the_secret_header(self, client, indexed_vault, session_token):
        """共有秘密ヘッダが無ければ 401 にすることを確認する。"""
        response = self._search(client, session_token, secret=None)

        assert response.status_code == 401
        assert response.json() == {'detail': 'invalid tool secret'}

    def test_returns_401_for_a_wrong_secret(self, client, indexed_vault, session_token):
        """共有秘密が一致しなければ 401 にすることを確認する。"""
        response = self._search(client, session_token, secret='tool-secre')

        assert response.status_code == 401

    def test_returns_404_for_an_unknown_session(self, client, indexed_vault, session_token):
        """未知の vault_session は 404 にすることを確認する。"""
        response = self._search(client, 'nope')

        assert response.status_code == 404
        assert response.json() == {'detail': 'voice session not found'}

    def test_returns_404_for_an_expired_session(self, client, indexed_vault, user, voice_settings):
        """失効した vault_session は 404 にすることを確認する。"""
        VoiceSession.objects.create(
            user=user, token='old', expires_at=timezone.now() - timedelta(minutes=1)
        )

        response = self._search(client, 'old')

        assert response.status_code == 404

    def test_returns_409_when_the_vault_is_not_configured(
        self, client, other_user, vault_env, voice_settings
    ):
        """設定を消された後のセッションは 409 になることを確認する。"""
        VoiceSession.objects.create(
            user=other_user, token='no-config', expires_at=timezone.now() + timedelta(minutes=30)
        )

        response = self._search(client, 'no-config')

        assert response.status_code == 409
        assert response.json() == {'detail': 'vault not configured'}

    def test_does_not_return_notes_of_another_user(
        self, client, indexed_vault, other_user, bare_repo, voice_settings
    ):
        """他ユーザーのセッションで自分（A）のノートが返らないことを確認する。"""
        make_vault_config(other_user, bare_repo)
        VoiceSession.objects.create(
            user=other_user, token='session-b', expires_at=timezone.now() + timedelta(minutes=30)
        )

        response = self._search(client, 'session-b')

        assert response.status_code == 200
        assert response.json() == {'results': [], 'count': 0}


class TestVaultApiFindBacklinks:
    def test_matches_title_and_filename_forms(self, user, db):
        """title 一致とファイル名一致の両方で被リンクを拾うことを確認する。"""
        Note.objects.create(
            user=user, path='a.md', title='A', content_hash='1', wikilinks=['サンプル知識']
        )
        Note.objects.create(
            user=user, path='b.md', title='B', content_hash='2', wikilinks=['sample']
        )
        Note.objects.create(
            user=user, path='c.md', title='C', content_hash='3', wikilinks=['無関係']
        )

        result = vault_api.find_backlinks(user, '40_Knowledge/sample.md', 'サンプル知識')

        assert {b['path'] for b in result} == {'a.md', 'b.md'}

    def test_excludes_self_reference(self, user, db):
        """自分自身は backlinks に含めないことを確認する。"""
        Note.objects.create(
            user=user, path='self.md', title='Self', content_hash='1', wikilinks=['Self']
        )

        assert vault_api.find_backlinks(user, 'self.md', 'Self') == []

    def test_returns_empty_for_csv(self, user, db):
        """`.csv` には同名の wikilink があっても backlinks を返さないことを確認する。"""
        Note.objects.create(
            user=user, path='a.md', title='A', content_hash='1', wikilinks=['ledger']
        )

        assert vault_api.find_backlinks(user, 'data/ledger.csv', 'ledger') == []


class TestVaultApiResolveNote:
    def test_title_match_is_case_insensitive(self, user, db):
        """タイトル一致で大文字小文字を区別しないことを確認する。"""
        Note.objects.create(user=user, path='x.md', title='MyNote', content_hash='1')

        assert vault_api.resolve_note(user, 'mynote').path == 'x.md'

    def test_falls_back_to_filename_match(self, user, db):
        """タイトルで見つからなければファイル名で解決することを確認する。"""
        Note.objects.create(user=user, path='dir/target.md', title='まったく違う', content_hash='1')

        assert vault_api.resolve_note(user, 'target').path == 'dir/target.md'

    def test_returns_none_when_missing(self, user, db):
        """見つからなければ None を返すことを確認する。"""
        assert vault_api.resolve_note(user, '存在しない') is None

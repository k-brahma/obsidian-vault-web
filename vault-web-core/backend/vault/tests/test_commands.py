"""``manage.py reindex_vault`` と ``vault_config_import`` の動作を検証する。"""

import subprocess
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from vault import indexer
from vault.models import Note, NoteChunk, SyncState, VaultConfig
from vault.services import VaultGitError, VaultService, generate_deploy_key


@pytest.fixture
def openssh_key(tmp_path):
    """``ssh-keygen`` 相当の OpenSSH 秘密鍵ファイルを作る。

    ``vault_config_import --deploy-key-file`` が読む形式を用意するために、
    アプリと同じ生成経路（:func:`~vault.services.generate_deploy_key`）で
    作った鍵をファイルへ書き出す。
    """

    def _make(config):
        generate_deploy_key(config)
        path = tmp_path / 'deploy_key'
        path.write_text(config.get_deploy_key_private(), encoding='utf-8')
        config.clear_deploy_key()
        config.save()
        return path

    return _make


class TestReindexVaultCommand:
    def test_clones_and_indexes_the_vault(self, vault_config, user):
        """clone からフルインデックスまで通しで動くことを確認する。"""
        out = StringIO()

        call_command('reindex_vault', '--user', user.email, '--no-embed', stdout=out)

        assert 'cloned repository' in out.getvalue()
        assert Note.objects.filter(user=user, path='40_Knowledge/sample.md').exists()
        assert not Note.objects.filter(user=user, path='scripts/tool.md').exists()

    def test_updates_sync_state(self, vault_config, user):
        """head_commit と同期時刻を記録することを確認する。"""
        call_command('reindex_vault', '--user', user.email, '--no-embed', stdout=StringIO())

        state = SyncState.load(user)
        assert state.head_commit
        assert state.last_synced_at is not None
        assert state.last_indexed_at is not None

    def test_no_embed_skips_embedding(self, vault_config, user, monkeypatch):
        """--no-embed を付けると embedding を生成しないことを確認する。"""
        monkeypatch.setattr(indexer, 'embedding_enabled', lambda: True)
        monkeypatch.setattr(
            indexer, 'embed_texts', lambda texts: pytest.fail('embedding must not be requested')
        )

        call_command('reindex_vault', '--user', user.email, '--no-embed', stdout=StringIO())

        assert NoteChunk.objects.filter(embedding__isnull=False).count() == 0

    def test_generates_embeddings_by_default(self, vault_config, user, monkeypatch, settings):
        """オプション無しなら embedding を生成することを確認する。"""
        dimensions = settings.OPENAI_EMBEDDING_DIMENSIONS
        monkeypatch.setattr(indexer, 'embedding_enabled', lambda: True)
        monkeypatch.setattr(
            indexer, 'embed_texts', lambda texts: [[0.02] * dimensions for _ in texts]
        )

        call_command('reindex_vault', '--user', user.email, stdout=StringIO())

        assert NoteChunk.objects.count() > 0
        assert NoteChunk.objects.filter(embedding__isnull=True).count() == 0

    def test_reports_counts_only(self, vault_config, user):
        """出力が件数のみで、ノートのパスやタイトルを含まないことを確認する。"""
        out = StringIO()

        call_command('reindex_vault', '--user', user.email, '--no-embed', stdout=out)

        output = out.getvalue()
        assert 'indexed=' in output
        assert '40_Knowledge/sample.md' not in output
        assert 'サンプル知識' not in output

    def test_second_run_reuses_existing_clone(self, vault_config, user):
        """2 回目は clone せず既存の作業ツリーを使うことを確認する。"""
        call_command('reindex_vault', '--user', user.email, '--no-embed', stdout=StringIO())
        out = StringIO()

        call_command('reindex_vault', '--user', user.email, '--no-embed', stdout=out)

        assert 'repository already present' in out.getvalue()

    def test_git_failure_becomes_command_error(self, vault_config, user, monkeypatch):
        """git が失敗したら CommandError にすることを確認する。"""

        def _fail(self):
            raise VaultGitError('remote unreachable')

        monkeypatch.setattr('vault.services.VaultService.ensure_repo', _fail)

        with pytest.raises(CommandError, match='git operation failed'):
            call_command('reindex_vault', '--user', user.email, '--no-embed', stdout=StringIO())

    def test_busy_lock_becomes_command_error(self, vault_config, user):
        """別の同期が動いている間は CommandError にすることを確認する。"""
        with VaultService(vault_config).lock():
            with pytest.raises(CommandError, match='already running'):
                call_command(
                    'reindex_vault', '--user', user.email, '--no-embed', stdout=StringIO()
                )

    def test_unknown_user_becomes_command_error(self, vault_env, db):
        """存在しないメールアドレスは CommandError にすることを確認する。"""
        with pytest.raises(CommandError, match='user not found'):
            call_command('reindex_vault', '--user', 'nobody@example.com', stdout=StringIO())

    def test_unconfigured_user_becomes_command_error(self, user, vault_env):
        """設定の無いユーザーは CommandError にすることを確認する。"""
        with pytest.raises(CommandError, match='not configured'):
            call_command('reindex_vault', '--user', user.email, stdout=StringIO())

    def test_only_touches_the_given_users_index(self, vault_config, user, other_user):
        """他ユーザーのインデックスに触らないことを確認する。"""
        Note.objects.create(user=other_user, path='keep-me.md', title='他人', content_hash='x')

        call_command('reindex_vault', '--user', user.email, '--no-embed', stdout=StringIO())

        assert Note.objects.filter(user=other_user, path='keep-me.md').exists()
        assert not Note.objects.filter(user=other_user, path='40_Knowledge/sample.md').exists()


class TestVaultConfigImportCommand:
    def test_creates_config_with_encrypted_key(self, user, vault_env, tmp_path, openssh_key):
        """鍵ファイルを読み、暗号化して保存することを確認する。"""
        key_path = openssh_key(VaultConfig.objects.create(user=user))
        VaultConfig.objects.all().delete()
        out = StringIO()

        call_command(
            'vault_config_import',
            '--user',
            user.email,
            '--repo-url',
            'git@github.com:example/vault.git',
            '--branch',
            'main',
            '--deploy-key-file',
            str(key_path),
            stdout=out,
        )

        config = VaultConfig.objects.get(user=user)
        assert config.repo_url == 'git@github.com:example/vault.git'
        assert config.deploy_key_public.startswith('ssh-ed25519 ')
        assert config.deploy_key_fingerprint.startswith('SHA256:')
        assert 'BEGIN OPENSSH PRIVATE KEY' not in config.deploy_key_private_encrypted
        assert 'BEGIN OPENSSH PRIVATE KEY' in config.get_deploy_key_private()

    def test_output_hides_the_private_key(self, user, vault_env, openssh_key):
        """標準出力に秘密鍵を出さないことを確認する。"""
        config = VaultConfig.objects.create(user=user)
        key_path = openssh_key(config)
        private = key_path.read_text(encoding='utf-8')
        out = StringIO()

        call_command(
            'vault_config_import',
            '--user',
            user.email,
            '--repo-url',
            'git@github.com:example/vault.git',
            '--deploy-key-file',
            str(key_path),
            stdout=out,
        )

        output = out.getvalue()
        assert 'BEGIN OPENSSH PRIVATE KEY' not in output
        assert private.splitlines()[1] not in output
        assert 'SHA256:' in output

    def test_adopts_an_existing_clone(self, user, vault_env, tmp_path):
        """既存 clone をユーザー専用ディレクトリへ移すことを確認する。"""
        legacy = tmp_path / 'legacy-repo'
        (legacy / '.git').mkdir(parents=True)
        (legacy / 'note.md').write_text('# note\n', encoding='utf-8')
        out = StringIO()

        call_command(
            'vault_config_import',
            '--user',
            user.email,
            '--repo-url',
            'git@github.com:example/vault.git',
            '--adopt-clone',
            str(legacy),
            stdout=out,
        )

        config = VaultConfig.objects.get(user=user)
        assert (config.clone_dir / 'note.md').is_file()
        assert not legacy.exists()
        assert 'moved' in out.getvalue()

    def test_adopt_skips_when_destination_exists(self, user, vault_config, tmp_path):
        """移動先が既にあるときは何もしないことを確認する。"""
        vault_config.clone_dir.mkdir(parents=True, exist_ok=True)
        (vault_config.clone_dir / 'existing.md').write_text('# keep\n', encoding='utf-8')
        legacy = tmp_path / 'legacy-repo'
        legacy.mkdir()
        out = StringIO()

        call_command(
            'vault_config_import',
            '--user',
            user.email,
            '--repo-url',
            'git@github.com:example/vault.git',
            '--adopt-clone',
            str(legacy),
            stdout=out,
        )

        assert (vault_config.clone_dir / 'existing.md').is_file()
        assert legacy.exists()
        assert 'skipped' in out.getvalue()

    def test_rejects_an_unsafe_repo_url(self, user, vault_env):
        """SSH 形式でない repo_url は CommandError にすることを確認する。"""
        with pytest.raises(CommandError):
            call_command(
                'vault_config_import',
                '--user',
                user.email,
                '--repo-url',
                'ext::sh -c "id"',
                stdout=StringIO(),
            )

    def test_rejects_an_unreadable_key_file(self, user, vault_env, tmp_path):
        """鍵として読めないファイルは CommandError にすることを確認する。"""
        broken = tmp_path / 'broken_key'
        broken.write_text('not a key\n', encoding='utf-8')

        with pytest.raises(CommandError, match='OpenSSH private key'):
            call_command(
                'vault_config_import',
                '--user',
                user.email,
                '--repo-url',
                'git@github.com:example/vault.git',
                '--deploy-key-file',
                str(broken),
                stdout=StringIO(),
            )

    def test_imported_config_can_clone(self, user, vault_env, bare_repo):
        """取り込んだ設定でそのまま clone できることを確認する。

        本番移行では ``--adopt-clone`` を使うが、鍵なし・ローカルリモートでも
        設定が正しく組み上がることをここで押さえる。
        """
        call_command(
            'vault_config_import',
            '--user',
            user.email,
            '--repo-url',
            'git@github.com:example/vault.git',
            stdout=StringIO(),
        )
        config = VaultConfig.objects.get(user=user)
        # ローカル bare リポジトリは検証を通らないので ORM で差し替える
        config.repo_url = str(bare_repo)
        config.save(update_fields=['repo_url'])

        assert VaultService(config).ensure_repo() is True
        assert (config.clone_dir / '40_Knowledge' / 'sample.md').is_file()
        assert subprocess.run(
            ['git', 'status'], cwd=str(config.clone_dir), capture_output=True, timeout=60
        ).returncode == 0

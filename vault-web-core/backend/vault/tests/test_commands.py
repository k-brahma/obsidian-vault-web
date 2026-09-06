"""``manage.py reindex_vault`` の動作を検証する。"""

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from vault import indexer
from vault.models import Note, NoteChunk, SyncState
from vault.services import VaultGitError, get_vault_service


class TestReindexVaultCommand:
    def test_clones_and_indexes_the_vault(self, vault_settings):
        """clone からフルインデックスまで通しで動くことを確認する。"""
        out = StringIO()

        call_command('reindex_vault', '--no-embed', stdout=out)

        assert 'cloned repository' in out.getvalue()
        assert Note.objects.filter(path='40_Knowledge/sample.md').exists()
        assert not Note.objects.filter(path='scripts/tool.md').exists()

    def test_updates_sync_state(self, vault_settings):
        """head_commit と同期時刻を記録することを確認する。"""
        call_command('reindex_vault', '--no-embed', stdout=StringIO())

        state = SyncState.load()
        assert state.head_commit
        assert state.last_synced_at is not None
        assert state.last_indexed_at is not None

    def test_no_embed_skips_embedding(self, vault_settings, monkeypatch):
        """--no-embed を付けると embedding を生成しないことを確認する。"""
        monkeypatch.setattr(indexer, 'embedding_enabled', lambda: True)
        monkeypatch.setattr(
            indexer, 'embed_texts', lambda texts: pytest.fail('embedding must not be requested')
        )

        call_command('reindex_vault', '--no-embed', stdout=StringIO())

        assert NoteChunk.objects.filter(embedding__isnull=False).count() == 0

    def test_generates_embeddings_by_default(self, vault_settings, monkeypatch, settings):
        """オプション無しなら embedding を生成することを確認する。"""
        dimensions = settings.OPENAI_EMBEDDING_DIMENSIONS
        monkeypatch.setattr(indexer, 'embedding_enabled', lambda: True)
        monkeypatch.setattr(
            indexer, 'embed_texts', lambda texts: [[0.02] * dimensions for _ in texts]
        )

        call_command('reindex_vault', stdout=StringIO())

        assert NoteChunk.objects.count() > 0
        assert NoteChunk.objects.filter(embedding__isnull=True).count() == 0

    def test_reports_counts_only(self, vault_settings):
        """出力が件数のみで、ノートのパスやタイトルを含まないことを確認する。"""
        out = StringIO()

        call_command('reindex_vault', '--no-embed', stdout=out)

        output = out.getvalue()
        assert 'indexed=' in output
        assert '40_Knowledge/sample.md' not in output
        assert 'サンプル知識' not in output

    def test_second_run_reuses_existing_clone(self, vault_settings):
        """2 回目は clone せず既存の作業ツリーを使うことを確認する。"""
        call_command('reindex_vault', '--no-embed', stdout=StringIO())
        out = StringIO()

        call_command('reindex_vault', '--no-embed', stdout=out)

        assert 'repository already present' in out.getvalue()

    def test_git_failure_becomes_command_error(self, vault_settings, monkeypatch):
        """git が失敗したら CommandError にすることを確認する。"""

        def _fail(self):
            raise VaultGitError('remote unreachable')

        monkeypatch.setattr('vault.services.VaultService.ensure_repo', _fail)

        with pytest.raises(CommandError, match='git operation failed'):
            call_command('reindex_vault', '--no-embed', stdout=StringIO())

    def test_busy_lock_becomes_command_error(self, vault_settings):
        """別の同期が動いている間は CommandError にすることを確認する。"""
        with get_vault_service().lock():
            with pytest.raises(CommandError, match='already running'):
                call_command('reindex_vault', '--no-embed', stdout=StringIO())

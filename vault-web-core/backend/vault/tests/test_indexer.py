"""チャンク分割・wikilink 抽出・差分インデックスを検証する。

OpenAI は呼ばない（``embed_texts`` を monkeypatch して固定ベクトルを返す）。
"""

import pytest

from vault import indexer
from vault.indexer import (
    chunk_note,
    extract_wikilinks,
    full_reindex,
    incremental_reindex,
    index_paths,
    sync_and_index,
)
from vault.models import Note, NoteChunk, SyncState


@pytest.fixture
def fake_embeddings(monkeypatch, settings):
    """embedding 生成を固定ベクトルに差し替える（API を呼ばない）。"""
    settings.OPENAI_API_KEY = 'test-key'
    dimensions = settings.OPENAI_EMBEDDING_DIMENSIONS

    def _fake_embed(texts):
        return [[0.01] * dimensions for _ in texts]

    monkeypatch.setattr(indexer, 'embed_texts', _fake_embed)
    monkeypatch.setattr(indexer, 'embedding_enabled', lambda: True)
    return _fake_embed


class TestIndexerChunkNote:
    def test_splits_by_heading_and_keeps_heading_out_of_content(self):
        """見出しごとに分割し、見出し行は content に含めないことを確認する。"""
        body = '# 見出し1\n\n本文1\n\n## 見出し2\n\n本文2\n'

        chunks = chunk_note(body)

        assert chunks == [('# 見出し1', '本文1'), ('## 見出し2', '本文2')]

    def test_content_before_first_heading_has_no_heading(self):
        """最初の見出しより前の本文は heading=None になることを確認する。"""
        chunks = chunk_note('前書き\n\n# 見出し\n\n本文\n')

        assert chunks[0] == (None, '前書き')

    def test_drops_empty_chunks(self):
        """本文が空の見出しはチャンクを作らないことを確認する。"""
        chunks = chunk_note('# 空の見出し\n\n## 中身あり\n\n本文\n')

        assert chunks == [('## 中身あり', '本文')]

    def test_splits_long_chunk_at_paragraph_boundary(self):
        """1500 文字を超えるチャンクを段落境界で分割することを確認する。"""
        paragraph = 'あ' * 800
        body = f'# 長い見出し\n\n{paragraph}\n\n{paragraph}\n\n{paragraph}\n'

        chunks = chunk_note(body)

        assert len(chunks) > 1
        assert all(len(content) <= indexer.MAX_CHUNK_CHARS for _, content in chunks)
        assert all(heading == '# 長い見出し' for heading, _ in chunks)

    def test_heading_inside_code_block_is_not_a_heading(self):
        """コードブロック内の # 行で分割しないことを確認する。"""
        body = '# 本物\n\n```\n# コメント\n```\n'

        chunks = chunk_note(body)

        assert len(chunks) == 1
        assert '# コメント' in chunks[0][1]

    def test_empty_body_returns_no_chunks(self):
        """空の本文はチャンクを作らないことを確認する。"""
        assert chunk_note('') == []


class TestIndexerExtractWikilinks:
    def test_extracts_plain_alias_and_heading_forms(self):
        """[[name]] / [[name|alias]] / [[name#heading]] から name を取ることを確認する。"""
        body = '[[普通]] と [[表示名付き|別名]] と [[見出し付き#節]] を参照。'

        assert extract_wikilinks(body) == ['普通', '表示名付き', '見出し付き']

    def test_deduplicates_preserving_order(self):
        """重複を除きつつ出現順を保つことを確認する。"""
        assert extract_wikilinks('[[A]] [[B]] [[A]] [[C]]') == ['A', 'B', 'C']

    def test_ignores_links_inside_code_block(self):
        """コードブロック内の [[…]] を無視することを確認する。"""
        body = '[[外]]\n\n```\n[[中]]\n```\n'

        assert extract_wikilinks(body) == ['外']

    def test_empty_body_returns_empty_list(self):
        """本文が無ければ空リストを返すことを確認する。"""
        assert extract_wikilinks('') == []


class TestIndexerIndexPaths:
    def test_creates_note_with_chunks_and_wikilinks(self, service):
        """ノートとチャンクを作り、wikilink を保存することを確認する。"""
        result = index_paths(service, ['40_Knowledge/sample.md'], embed=False)

        note = Note.objects.get(path='40_Knowledge/sample.md')
        assert result['indexed'] == 1
        assert note.title == 'サンプル知識'
        assert note.chunks.count() == 3
        assert note.wikilinks == ['別のノート']

    def test_skips_when_content_hash_is_unchanged(self, service):
        """内容が変わらなければ再インデックスをスキップすることを確認する。"""
        index_paths(service, ['40_Knowledge/sample.md'], embed=False)

        result = index_paths(service, ['40_Knowledge/sample.md'], embed=False)

        assert result['indexed'] == 0
        assert result['skipped'] == 1

    def test_reindexes_when_content_changes(self, service):
        """内容が変わればチャンクを作り直すことを確認する。"""
        index_paths(service, ['40_Knowledge/sample.md'], embed=False)
        target = service.clone_dir / '40_Knowledge' / 'sample.md'
        target.write_text('# 差し替え\n\n新しい本文。\n', encoding='utf-8')

        result = index_paths(service, ['40_Knowledge/sample.md'], embed=False)

        note = Note.objects.get(path='40_Knowledge/sample.md')
        assert result['indexed'] == 1
        assert note.chunks.count() == 1
        assert '新しい本文' in note.chunks.first().content

    def test_removes_note_when_file_is_gone(self, service):
        """ファイルが消えていれば Note ごと削除することを確認する。"""
        index_paths(service, ['40_Knowledge/sample.md'], embed=False)
        (service.clone_dir / '40_Knowledge' / 'sample.md').unlink()

        result = index_paths(service, ['40_Knowledge/sample.md'], embed=False)

        assert result['removed'] == 1
        assert not Note.objects.filter(path='40_Knowledge/sample.md').exists()

    def test_stores_embeddings_when_enabled(self, service, fake_embeddings):
        """embed=True なら各チャンクに embedding が入ることを確認する。"""
        result = index_paths(service, ['40_Knowledge/sample.md'], embed=True)

        assert result['embedded_chunks'] == 3
        assert NoteChunk.objects.filter(embedding__isnull=True).count() == 0

    def test_leaves_embedding_null_without_api_key(self, service):
        """OPENAI_API_KEY が空なら embedding は None のままであることを確認する。"""
        index_paths(service, ['40_Knowledge/sample.md'], embed=True)

        assert NoteChunk.objects.filter(embedding__isnull=False).count() == 0


class TestIndexerFullReindex:
    def test_indexes_all_notes_excluding_excluded_dirs(self, service):
        """対象ノートを全部入れ、除外ディレクトリを入れないことを確認する。"""
        full_reindex(service, embed=False)

        paths = set(Note.objects.values_list('path', flat=True))
        assert '40_Knowledge/sample.md' in paths
        assert 'scripts/tool.md' not in paths

    def test_removes_notes_missing_from_the_vault(self, service):
        """vault に無いノートをインデックスから消すことを確認する。"""
        Note.objects.create(
            user=service.user, path='90_Gone/stale.md', title='stale', content_hash='x'
        )

        full_reindex(service, embed=False)

        assert not Note.objects.filter(path='90_Gone/stale.md').exists()

    def test_updates_last_indexed_at(self, service):
        """last_indexed_at を更新することを確認する。"""
        full_reindex(service, embed=False)

        assert SyncState.load(service.user).last_indexed_at is not None


class TestIndexerIncrementalReindex:
    def test_indexes_changed_and_removes_deleted(self, service):
        """変更パスを入れ、削除パスを消すことを確認する。"""
        full_reindex(service, embed=False)
        target = service.clone_dir / '00_Inbox' / 'keep.md'
        target.write_text('# Keep\n\n更新後の本文。\n', encoding='utf-8')

        result = incremental_reindex(
            service, ['00_Inbox/keep.md'], ['40_Knowledge/sample.md'], embed=False
        )

        assert result['indexed'] == 1
        assert result['removed'] == 1
        assert not Note.objects.filter(path='40_Knowledge/sample.md').exists()


class TestIndexerSyncAndIndex:
    def test_first_run_does_full_index(self, service):
        """初回は差分が取れないためフルインデックスになることを確認する。"""
        result = sync_and_index(service, embed=False)

        assert result['indexed'] == Note.objects.count()
        assert result['head_commit']
        assert SyncState.load(service.user).head_commit == result['head_commit']

    def test_second_run_skips_unchanged_notes(self, service):
        """2 回目は変更が無いので indexed=0 になることを確認する。"""
        sync_and_index(service, embed=False)

        result = sync_and_index(service, embed=False)

        assert result['indexed'] == 0
        assert result['pulled'] is False

    def test_raises_busy_when_lock_is_held(self, service):
        """ロック保持中の sync は VaultBusyError になることを確認する。"""
        with service.lock():
            with pytest.raises(indexer.VaultBusyError):
                sync_and_index(service, embed=False)

    def test_reports_duration(self, service):
        """duration_ms を返すことを確認する。"""
        assert sync_and_index(service, embed=False)['duration_ms'] >= 0

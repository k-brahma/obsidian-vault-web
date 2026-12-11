"""チャンク分割・wikilink 抽出・差分インデックスを検証する。

OpenAI は呼ばない（``embed_texts`` を monkeypatch して固定ベクトルを返す）。
"""

import pytest

from vault import indexer
from vault.indexer import (
    chunk_csv,
    chunk_for_path,
    chunk_note,
    extract_wikilinks,
    full_reindex,
    incremental_reindex,
    index_paths,
    sync_and_index,
)
from vault.models import Note, NoteChunk, SyncState
from vault.tests.conftest import _git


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


@pytest.fixture
def flaky_embeddings(monkeypatch, settings):
    """最初の 1 回だけ embedding 生成に失敗する（API 障害・キー未設定を想定）。"""
    settings.OPENAI_API_KEY = 'test-key'
    dimensions = settings.OPENAI_EMBEDDING_DIMENSIONS
    calls = {'count': 0}

    def _flaky_embed(texts):
        calls['count'] += 1
        if calls['count'] == 1:
            return [None for _ in texts]
        return [[0.01] * dimensions for _ in texts]

    monkeypatch.setattr(indexer, 'embed_texts', _flaky_embed)
    monkeypatch.setattr(indexer, 'embedding_enabled', lambda: True)
    return calls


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


class TestIndexerChunkCsv:
    def test_small_csv_is_one_chunk_with_row_range(self):
        """小さい CSV はヘッダ込みの 1 チャンクになり、heading が行範囲になることを確認する。"""
        body = 'id,item\n1,first\n2,second\n'

        assert chunk_csv(body) == [('rows 2-3', 'id,item\n1,first\n2,second')]

    def test_every_chunk_starts_with_header_and_respects_size(self):
        """行が多い CSV は分割され、全チャンクがヘッダで始まり上限以内に収まることを確認する。"""
        header = 'id,item,status'
        rows = [f'{n},{"x" * 90},open' for n in range(1, 101)]
        body = '\n'.join([header, *rows]) + '\n'

        chunks = chunk_csv(body)

        assert len(chunks) > 1
        assert all(content.startswith(header + '\n') for _, content in chunks)
        assert all(len(content) <= indexer.MAX_CHUNK_CHARS for _, content in chunks)
        data_lines = [line for _, content in chunks for line in content.split('\n')[1:]]
        assert data_lines == rows

    def test_headings_cover_consecutive_row_ranges(self):
        """heading がヘッダを 1 行目とした、途切れず重ならない行範囲になることを確認する。"""
        rows = [f'{n},{"y" * 300}' for n in range(1, 21)]
        body = '\n'.join(['id,text', *rows])

        headings = [heading for heading, _ in chunk_csv(body)]
        ranges = [
            tuple(int(n) for n in heading.split(' ', 1)[1].split('-')) for heading in headings
        ]

        assert ranges[0][0] == 2
        assert ranges[-1][-1] == 21
        assert [r[0] for r in ranges[1:]] == [r[-1] + 1 for r in ranges[:-1]]

    def test_over_long_row_becomes_its_own_chunk(self):
        """上限を超える 1 行は途中で切らず、単独（+ ヘッダ）のチャンクになることを確認する。"""
        long_row = '2,' + 'z' * (indexer.MAX_CHUNK_CHARS + 100)
        body = f'id,text\n1,short\n{long_row}\n3,short\n'

        chunks = chunk_csv(body)

        assert chunks == [
            ('row 2', 'id,text\n1,short'),
            ('row 3', f'id,text\n{long_row}'),
            ('row 4', 'id,text\n3,short'),
        ]

    def test_quoted_cells_with_commas_and_newlines_survive(self):
        """カンマや改行を含む引用セルが 1 レコードとして保たれることを確認する。"""
        body = 'id,note\n1,"a, b"\n2,"line1\nline2"\n'

        chunks = chunk_csv(body)

        assert chunks == [('rows 2-3', 'id,note\n1,"a, b"\n2,"line1\nline2"')]

    def test_blank_lines_are_skipped_but_counted(self):
        """空行は捨てるが、行番号は数えることを確認する。"""
        body = 'id,item\n\n1,first\n'

        assert chunk_csv(body) == [('row 3', 'id,item\n1,first')]

    def test_header_only_csv_is_one_chunk(self):
        """ヘッダだけの CSV はヘッダ 1 行のチャンクになることを確認する。"""
        assert chunk_csv('id,item\n') == [('row 1', 'id,item')]

    def test_empty_body_returns_no_chunks(self):
        """空・空白だけの CSV はチャンクを作らないことを確認する。"""
        assert chunk_csv('') == []
        assert chunk_csv('\n\n') == []

    def test_falls_back_to_lines_when_csv_parsing_fails(self, monkeypatch):
        """csv の解析で例外が出たら改行区切りに落とすことを確認する。"""

        def _broken_reader(*args, **kwargs):
            raise indexer.csv.Error('broken')

        monkeypatch.setattr(indexer.csv, 'reader', _broken_reader)

        assert chunk_csv('id,item\n1,"first\n') == [('row 2', 'id,item\n1,"first')]


class TestIndexerChunkForPath:
    def test_dispatches_on_suffix(self):
        """`.csv` は行単位、`.md` は見出し単位で分割されることを確認する。"""
        body = '# id\nvalue\n'

        assert chunk_for_path('a/ledger.csv', body) == [('row 2', '# id\nvalue')]
        assert chunk_for_path('a/note.md', body) == [('# id', 'value')]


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

    def test_indexes_csv_by_rows_without_wikilinks(self, service):
        """CSV をヘッダ付きの行チャンクで取り込み、wikilink は持たないことを確認する。"""
        csv_path = service.clone_dir / '40_Knowledge' / 'links.csv'
        csv_path.write_text('id,ref\n1,[[別のノート]]\n', encoding='utf-8')

        result = index_paths(
            service, ['40_Knowledge/ledger.csv', '40_Knowledge/links.csv'], embed=False
        )

        ledger = Note.objects.get(path='40_Knowledge/ledger.csv')
        links = Note.objects.get(path='40_Knowledge/links.csv')
        chunks = list(ledger.chunks.order_by('ordinal'))
        assert result['indexed'] == 2
        assert ledger.title == 'ledger'
        assert ledger.frontmatter == {}
        assert [chunk.heading for chunk in chunks] == ['rows 2-4']
        assert chunks[0].content.startswith('id,item,status\n')
        assert links.wikilinks == []

    def test_leaves_embedding_null_without_api_key(self, service):
        """OPENAI_API_KEY が空なら embedding は None のままであることを確認する。"""
        index_paths(service, ['40_Knowledge/sample.md'], embed=True)

        assert NoteChunk.objects.filter(embedding__isnull=False).count() == 0


class TestIndexerEmbedMissing:
    def test_fills_only_own_chunks_up_to_the_limit(self, service, other_user, fake_embeddings):
        """自分の embedding 欠けチャンクだけを、上限件数まで埋めることを確認する。"""
        index_paths(service, ['40_Knowledge/sample.md'], embed=False)
        other_note = Note.objects.create(
            user=other_user, path='x.md', title='x', content_hash='x'
        )
        NoteChunk.objects.create(note=other_note, ordinal=0, content='他人のチャンク')

        filled = indexer._embed_missing(service.user, limit=2)

        assert filled == 2
        assert NoteChunk.objects.filter(
            note__user=service.user, embedding__isnull=True
        ).count() == 1
        assert NoteChunk.objects.get(note=other_note).embedding is None


class TestIndexerFullReindex:
    def test_indexes_all_notes_excluding_excluded_dirs(self, service):
        """対象ノートを全部入れ、除外ディレクトリを入れないことを確認する。"""
        full_reindex(service, embed=False)

        paths = set(Note.objects.values_list('path', flat=True))
        assert '40_Knowledge/sample.md' in paths
        assert '40_Knowledge/ledger.csv' in paths
        assert 'scripts/tool.md' not in paths
        assert '40_Knowledge/data.txt' not in paths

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

    def test_fills_embeddings_missing_from_an_earlier_run(self, service, flaky_embeddings):
        """前回 embedding に失敗したチャンクを、本文が同じでも埋め直すことを確認する。"""
        full_reindex(service, embed=True)
        assert NoteChunk.objects.filter(embedding__isnull=True).exists()

        result = full_reindex(service, embed=True)

        assert result['indexed'] == 0
        assert result['embedded_chunks'] > 0
        assert not NoteChunk.objects.filter(embedding__isnull=True).exists()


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

    def test_fills_embeddings_missing_from_an_earlier_sync(self, service, flaky_embeddings):
        """前回 sync で embedding に失敗したチャンクを、変更の無い sync で埋めることを確認する。"""
        sync_and_index(service, embed=True)
        assert NoteChunk.objects.filter(embedding__isnull=True).exists()

        result = sync_and_index(service, embed=True)

        assert result['changed'] == 0
        assert result['embedded_chunks'] > 0
        assert not NoteChunk.objects.filter(embedding__isnull=True).exists()

    def test_indexes_note_captured_between_syncs(self, service):
        """sync → Web からのメモ → sync で、メモが索引に入ることを確認する。

        capture は commit を作業ツリーの HEAD に積むので、2 回目の sync の pull
        前の HEAD を差分の起点にするとメモの commit が差分から漏れる。
        """
        sync_and_index(service, embed=False)
        captured = service.create_inbox_note('あとで探すメモ', 'deltaword を含む本文。')

        sync_and_index(service, embed=False)

        note = Note.objects.get(user=service.user, path=captured['path'])
        assert 'deltaword' in note.body

    def test_indexes_remote_change_pulled_by_capture(self, service, bare_repo, tmp_path):
        """capture の前の pull で取り込んだ PC 側の変更も、次の sync で索引に入ることを確認する。"""
        sync_and_index(service, embed=False)
        _push_note_from_other_clone(
            bare_repo, tmp_path / 'pc', '40_Knowledge/from-pc.md', '# PC から\n\nepsilonword。\n'
        )
        service.pull()  # capture_note が commit の前に行う pull と同じ
        service.create_inbox_note('メモ', '本文')

        sync_and_index(service, embed=False)

        assert Note.objects.filter(user=service.user, path='40_Knowledge/from-pc.md').exists()

    def test_falls_back_to_full_index_when_recorded_commit_is_unknown(self, service):
        """記録済みの commit が clone に無ければ、フルインデックスで追いつくことを確認する。"""
        sync_and_index(service, embed=False)
        state = SyncState.load(service.user)
        state.head_commit = '0' * 40
        state.save()
        captured = service.create_inbox_note('消えた起点', '本文')

        sync_and_index(service, embed=False)

        assert Note.objects.filter(user=service.user, path=captured['path']).exists()


def _push_note_from_other_clone(bare_repo, clone_dir, rel_path: str, content: str) -> None:
    """別の clone（PC 側を想定）からノートを 1 件 commit・push する。"""
    _git(['clone', str(bare_repo), str(clone_dir)], cwd=clone_dir.parent)
    _git(['config', 'user.email', 'pc@example.com'], cwd=clone_dir)
    _git(['config', 'user.name', 'PC'], cwd=clone_dir)
    target = clone_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding='utf-8', newline='\n')
    _git(['add', '-A'], cwd=clone_dir)
    _git(['commit', '-m', 'from pc'], cwd=clone_dir)
    _git(['push', 'origin', 'main'], cwd=clone_dir)

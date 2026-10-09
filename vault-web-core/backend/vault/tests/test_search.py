"""キーワード検索・snippet 生成・RRF 融合を検証する。

意味検索は OpenAI を呼ばないよう ``semantic_search`` を monkeypatch する。
"""

import pytest
from django.conf import settings

from vault import search as search_module
from vault.indexer import chunk_csv
from vault.models import Note, NoteChunk
from vault.search import build_snippet, hybrid_search, keyword_search, split_terms


@pytest.fixture
def indexed_notes(user, db):
    """検索用の架空ノートを直接インデックスに作る（git を経由しない）。"""
    alpha = Note.objects.create(
        user=user, path='40_Knowledge/alpha.md', title='アルファ入門', content_hash='h1'
    )
    NoteChunk.objects.create(
        note=alpha,
        ordinal=0,
        heading='## 概要',
        content='alpha と beta を組み合わせた設計についての説明。',
    )
    NoteChunk.objects.create(
        note=alpha, ordinal=1, heading='## 詳細', content='alpha だけを扱う節。'
    )

    beta = Note.objects.create(
        user=user, path='10_Daily/beta.md', title='ベータ日誌', content_hash='h2'
    )
    NoteChunk.objects.create(note=beta, ordinal=0, heading=None, content='beta の記録のみ。')

    gamma = Note.objects.create(
        user=user, path='40_Knowledge/gamma/deep.md', title='ガンマ', content_hash='h3'
    )
    NoteChunk.objects.create(note=gamma, ordinal=0, heading='# ガンマ', content='無関係な内容。')
    return {'alpha': alpha, 'beta': beta, 'gamma': gamma}


def _vector(*leading: float) -> list[float]:
    """先頭だけ指定した、DB の次元数どおりのベクトルを作る。

    ``embedding`` カラムの次元は migration で固定されているため、テストでも
    設定値と同じ長さにそろえる必要がある。
    """
    return list(leading) + [0.0] * (settings.OPENAI_EMBEDDING_DIMENSIONS - len(leading))


@pytest.fixture
def embedded_notes(user, db):
    """cosine 距離の並びを確認するための embedding 付きチャンクを作る。

    ``a`` がクエリベクトル（第 1 成分のみ）に最も近く、``d`` は embedding を持たない。
    """
    vectors = {
        'a': _vector(1.0, 0.0),
        'b': _vector(0.8, 0.6),
        'c': _vector(0.0, 1.0),
    }
    for name, vector in vectors.items():
        note = Note.objects.create(
            user=user, path=f'{name}.md', title=name.upper(), content_hash=name
        )
        NoteChunk.objects.create(
            note=note, ordinal=0, heading=None, content=f'{name} の本文', embedding=vector
        )
        # 同じノートの 2 つ目のチャンク（重複排除の確認用）
        NoteChunk.objects.create(
            note=note, ordinal=1, heading=None, content=f'{name} の続き', embedding=vector
        )

    plain = Note.objects.create(user=user, path='d.md', title='D', content_hash='d')
    NoteChunk.objects.create(note=plain, ordinal=0, heading=None, content='embedding なし')
    return vectors


class TestSearchSplitTerms:
    def test_splits_on_half_and_full_width_spaces(self):
        """半角・全角スペースの両方で語を区切ることを確認する。"""
        assert split_terms('alpha　beta gamma') == ['alpha', 'beta', 'gamma']

    def test_empty_query_returns_empty_list(self):
        """空クエリは語なしになることを確認する。"""
        assert split_terms('') == []
        assert split_terms('   ') == []


class TestSearchKeywordSearch:
    def test_requires_all_terms_to_match(self, indexed_notes, indexing_service, user):
        """スペース区切りの語を AND 条件で扱うことを確認する。"""
        results = keyword_search(user, 'alpha beta')

        assert [r['chunk'].note.path for r in results] == ['40_Knowledge/alpha.md']

    def test_single_term_matches_multiple_notes(self, indexed_notes, indexing_service, user):
        """1 語なら該当する複数ノートが返ることを確認する。"""
        paths = {r['chunk'].note.path for r in keyword_search(user, 'beta')}

        assert paths == {'40_Knowledge/alpha.md', '10_Daily/beta.md'}

    def test_matches_note_title(self, indexed_notes, indexing_service, user):
        """本文に無くてもタイトル一致で拾えることを確認する。"""
        paths = {r['chunk'].note.path for r in keyword_search(user, 'ガンマ')}

        assert '40_Knowledge/gamma/deep.md' in paths

    def test_returns_one_result_per_note(self, indexed_notes, indexing_service, user):
        """同じノートの複数チャンクがヒットしても 1 件にまとめることを確認する。"""
        results = keyword_search(user, 'alpha')

        alpha_hits = [r for r in results if r['chunk'].note.path == '40_Knowledge/alpha.md']
        assert len(alpha_hits) == 1
        assert alpha_hits[0]['chunk'].ordinal == 0

    def test_matches_csv_cell_value(self, indexed_notes, indexing_service, user):
        """CSV のチャンクもセルの値で拾え、該当する行範囲のチャンクが返ることを確認する。"""
        rows = [f'{n},item-{n},{"pad" * 40}' for n in range(1, 41)]
        rows[29] = '30,uniquecellvalue,closed'
        ledger = Note.objects.create(
            user=user, path='30_Areas/ledger.csv', title='ledger', content_hash='h4'
        )
        chunks = chunk_csv('\n'.join(['id,item,memo', *rows]))
        for ordinal, (heading, content) in enumerate(chunks):
            NoteChunk.objects.create(note=ledger, ordinal=ordinal, heading=heading, content=content)

        results = keyword_search(user, 'uniquecellvalue')

        assert len(chunks) > 1
        assert [r['chunk'].note.path for r in results] == ['30_Areas/ledger.csv']
        hit = results[0]['chunk']
        assert hit.content.startswith('id,item,memo\n')
        numbers = [int(n) for n in hit.heading.split(' ', 1)[1].split('-')]
        assert numbers[0] <= 31 <= numbers[-1]

    def test_empty_query_returns_nothing(self, indexed_notes, indexing_service, user):
        """空クエリでは検索しないことを確認する。"""
        assert keyword_search(user, '') == []

    def test_respects_limit(self, indexed_notes, indexing_service, user):
        """limit を超えるノートを返さないことを確認する。"""
        assert len(keyword_search(user, '。', limit=1)) == 1


class TestSearchBuildSnippet:
    def test_centres_on_the_first_matching_term(self):
        """最初にヒットした語の周辺を切り出すことを確認する。"""
        content = 'x' * 200 + 'target' + 'y' * 200

        snippet = build_snippet(content, ['target'])

        assert 'target' in snippet
        assert snippet.startswith('…')
        assert snippet.endswith('…')

    def test_falls_back_to_the_beginning(self):
        """語が見つからなければ先頭を返すことを確認する。"""
        snippet = build_snippet('あ' * 300, ['見つからない'])

        assert snippet.startswith('あ')
        assert len(snippet) <= search_module.SNIPPET_FALLBACK + 1

    def test_strips_markdown_symbols(self):
        """Markdown の装飾記号を落としてプレーンテキストにすることを確認する。"""
        snippet = build_snippet('## **強調** と `コード` と [[リンク]]', ['強調'])

        assert '*' not in snippet
        assert '`' not in snippet
        assert '#' not in snippet
        assert '[' not in snippet

    def test_empty_content_returns_empty_string(self):
        """空の本文では空文字を返すことを確認する。"""
        assert build_snippet('', ['x']) == ''


class TestSearchHybridSearch:
    def test_returns_contract_shaped_results(
        self, indexed_notes, indexing_service, monkeypatch
    ):
        """API_CONTRACT のフィールドを備えた結果を返すことを確認する。"""
        monkeypatch.setattr(search_module, 'semantic_search', lambda scope, q, limit=20: [])

        results = hybrid_search(indexing_service, 'alpha')

        assert results[0]['path'] == '40_Knowledge/alpha.md'
        assert results[0]['title'] == 'アルファ入門'
        assert results[0]['heading'] == '## 概要'
        assert results[0]['score'] == 1.0
        assert results[0]['github_url'].endswith('40_Knowledge/alpha.md?plain=1')

    def test_fuses_keyword_and_semantic_by_rrf(
        self, indexed_notes, indexing_service, monkeypatch
    ):
        """両方の検索でヒットしたノートが最上位に来ることを確認する。"""
        gamma_chunk = NoteChunk.objects.get(note=indexed_notes['gamma'])
        beta_chunk = NoteChunk.objects.get(note=indexed_notes['beta'])
        monkeypatch.setattr(
            search_module,
            'semantic_search',
            lambda scope, q, limit=20: [
                {'chunk': beta_chunk, 'rank': 0},
                {'chunk': gamma_chunk, 'rank': 1},
            ],
        )

        results = hybrid_search(indexing_service, 'beta')

        # beta はキーワードでも意味検索でもヒットするため RRF で最上位になる
        assert results[0]['path'] == '10_Daily/beta.md'
        assert {r['path'] for r in results} >= {'10_Daily/beta.md', '40_Knowledge/gamma/deep.md'}

    def test_includes_semantic_only_notes(self, indexed_notes, indexing_service, monkeypatch):
        """キーワードで拾えないノートも意味検索経由で入ることを確認する。"""
        gamma_chunk = NoteChunk.objects.get(note=indexed_notes['gamma'])
        monkeypatch.setattr(
            search_module,
            'semantic_search',
            lambda scope, q, limit=20: [{'chunk': gamma_chunk, 'rank': 0}],
        )

        results = hybrid_search(indexing_service, 'alpha')

        assert '40_Knowledge/gamma/deep.md' in {r['path'] for r in results}

    def test_scores_are_normalised_to_one(self, indexed_notes, indexing_service, monkeypatch):
        """score を最大 1.0 に正規化することを確認する。"""
        monkeypatch.setattr(search_module, 'semantic_search', lambda scope, q, limit=20: [])

        results = hybrid_search(indexing_service, 'beta')

        assert max(r['score'] for r in results) == 1.0
        assert all(0.0 <= r['score'] <= 1.0 for r in results)

    def test_empty_query_returns_nothing(self, indexed_notes, indexing_service):
        """空クエリでは検索しないことを確認する。"""
        assert hybrid_search(indexing_service, '   ') == []

    def test_no_match_returns_empty_list(self, indexed_notes, indexing_service, monkeypatch):
        """一致が無ければ空リストを返すことを確認する。"""
        monkeypatch.setattr(search_module, 'semantic_search', lambda scope, q, limit=20: [])

        assert hybrid_search(indexing_service, '該当しない語') == []


class TestSearchSemanticSearch:
    def test_returns_empty_without_embeddings(self, indexed_notes, indexing_service, user):
        """embedding を作れない設定では空リストになることを確認する。"""
        assert search_module.semantic_search(user, 'alpha') == []

    def test_returns_empty_for_blank_query(self, indexed_notes, indexing_service, user):
        """空クエリでは埋め込みを作らないことを確認する。"""
        assert search_module.semantic_search(user, '  ') == []

    def test_orders_by_cosine_distance(
        self, embedded_notes, indexing_service, monkeypatch, user
    ):
        """クエリベクトルに近いチャンクほど上位になることを確認する。"""
        monkeypatch.setattr(search_module, 'embed_texts', lambda texts: [_vector(1.0, 0.0)])

        results = search_module.semantic_search(user, 'どれでも')

        assert [r['chunk'].note.path for r in results] == ['a.md', 'b.md', 'c.md']
        assert [r['rank'] for r in results] == [0, 1, 2]

    def test_skips_chunks_without_embedding(
        self, embedded_notes, indexing_service, monkeypatch, user
    ):
        """embedding が無いチャンクは意味検索の対象外であることを確認する。"""
        monkeypatch.setattr(search_module, 'embed_texts', lambda texts: [_vector(1.0, 0.0)])

        paths = {r['chunk'].note.path for r in search_module.semantic_search(user, 'どれでも')}

        assert 'd.md' not in paths

    def test_returns_empty_when_embedding_fails(
        self, embedded_notes, indexing_service, monkeypatch, user
    ):
        """クエリの埋め込みを作れなければ空リストを返すことを確認する。"""
        monkeypatch.setattr(search_module, 'embed_texts', lambda texts: [None])

        assert search_module.semantic_search(user, 'どれでも') == []

    def test_deduplicates_to_one_chunk_per_note(
        self, embedded_notes, indexing_service, monkeypatch, user
    ):
        """同じノートの複数チャンクは 1 件にまとめることを確認する。"""
        monkeypatch.setattr(search_module, 'embed_texts', lambda texts: [_vector(1.0, 0.0)])

        results = search_module.semantic_search(user, 'どれでも')

        paths = [r['chunk'].note.path for r in results]
        assert len(paths) == len(set(paths))

"""キーワード検索・日付の表記揺れ・snippet 生成・RRF 融合を検証する。

意味検索は OpenAI を呼ばないよう ``semantic_search`` を monkeypatch する。
"""

from datetime import datetime
from datetime import timezone as dt_timezone

import pytest
from django.conf import settings

from vault import search as search_module
from vault.indexer import chunk_csv
from vault.models import Note, NoteChunk
from vault.search import (
    MAX_CHUNKS_PER_NOTE,
    SearchTerm,
    build_snippet,
    cap_per_note,
    date_pattern,
    hybrid_search,
    keyword_search,
    split_terms,
)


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
    各ノートは :data:`MAX_CHUNKS_PER_NOTE` より多い 3 チャンクを持つ。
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
        # 同じノートの 2 つ目・3 つ目のチャンク（ノートごとの上限の確認用）
        for ordinal in (1, 2):
            NoteChunk.objects.create(
                note=note,
                ordinal=ordinal,
                heading=f'## {ordinal}',
                content=f'{name} の続き {ordinal}',
                embedding=vector,
            )

    plain = Note.objects.create(user=user, path='d.md', title='D', content_hash='d')
    NoteChunk.objects.create(note=plain, ordinal=0, heading=None, content='embedding なし')
    return vectors


def _note(user, path, *contents, title=None, modified_at=None, headings=None):
    """1 ノート分のチャンクを直接作る（ランキングの確認用）。"""
    note = Note.objects.create(
        user=user,
        path=path,
        title=title if title is not None else path,
        content_hash=path,
        modified_at=modified_at,
    )
    for ordinal, content in enumerate(contents):
        heading = headings[ordinal] if headings else f'## {ordinal}'
        NoteChunk.objects.create(note=note, ordinal=ordinal, heading=heading, content=content)
    return note


def _ledger(user, path, rows, marker_rows, marker):
    """``marker`` を含む行が飛び飛びにある架空の台帳 CSV をチャンク化して作る。"""
    lines = [f'{n},item-{n},{"pad" * 40}' for n in range(1, rows + 1)]
    for index in marker_rows:
        lines[index] = f'{index + 1},{marker},{"pad" * 40}'
    note = Note.objects.create(user=user, path=path, title='ledger', content_hash=path)
    chunks = chunk_csv('\n'.join(['id,item,memo', *lines]))
    for ordinal, (heading, content) in enumerate(chunks):
        NoteChunk.objects.create(note=note, ordinal=ordinal, heading=heading, content=content)
    return chunks


class TestSearchSplitTerms:
    def test_splits_on_half_and_full_width_spaces(self):
        """半角・全角スペースの両方で語を区切ることを確認する。"""
        assert split_terms('alpha　beta gamma') == ['alpha', 'beta', 'gamma']

    def test_empty_query_returns_empty_list(self):
        """空クエリは語なしになることを確認する。"""
        assert split_terms('') == []
        assert split_terms('   ') == []

    def test_extracts_dates_from_a_natural_language_question(self):
        """空白なしの長い質問文からは日付らしい部分だけを語にすることを確認する。"""
        assert split_terms('2026年10月12日に提出した書類は何件でしたか？') == ['2026年10月12日']
        assert split_terms('10/12と10月3日の予定を教えてください') == ['10/12', '10月3日']

    def test_does_not_split_a_full_date_into_month_day(self):
        """年付きの日付から月日だけを切り出さないことを確認する。"""
        assert split_terms('2026/10/12の記録はどこにありますか') == ['2026/10/12']

    def test_keeps_a_long_question_without_dates_as_is(self):
        """日付を含まない質問文は従来どおり 1 語のままにすることを確認する。"""
        question = 'サンプルの設計方針について教えてください'

        assert split_terms(question) == [question]

    def test_keeps_short_or_spaced_queries_as_is(self):
        """短いクエリや空白区切りのクエリでは日付の抽出をしないことを確認する。"""
        assert split_terms('10/12記録') == ['10/12記録']
        assert split_terms('2026-10-12 記録 の件数を教えてください') == [
            '2026-10-12',
            '記録',
            'の件数を教えてください',
        ]

    def test_normalises_full_width_digits(self):
        """全角数字の日付も NFKC で半角にしてから扱うことを確認する。"""
        assert split_terms('２０２６－１０－１２') == ['2026-10-12']

    def test_drops_duplicate_terms(self):
        """同じ語の繰り返しは 1 つにまとめることを確認する。"""
        assert split_terms('alpha alpha beta') == ['alpha', 'beta']


class TestSearchDatePattern:
    @pytest.mark.parametrize(
        'term',
        ['2026年10月12日', '2026-10-12', '2026/10/12', '2026.10.12', '10/12', '10月12日'],
    )
    def test_every_notation_matches_every_notation(self, term):
        """どの表記の日付の語も、本文のどの表記にも一致することを確認する。"""
        regex = SearchTerm.build(term).regex
        for text in ['2026-10-12', '2026/10/12', '2026年10月12日', '10/12', '10月12日']:
            assert regex.search(f'記録 {text} の行'), (term, text)

    def test_absorbs_zero_padding(self):
        """月日のゼロ埋めの有無（10/02 と 10/2）を吸収することを確認する。"""
        regex = SearchTerm.build('2026-10-02').regex

        assert regex.search('10/2 の件')
        assert regex.search('10/02 の件')
        assert regex.search('10月2日')
        assert regex.search('2026-10-2')
        assert SearchTerm.build('3/4').regex.search('2026-03-04')

    def test_does_not_match_neighbouring_numbers(self):
        """前後に数字が続く位置（10/20、110/2）には一致しないことを確認する。"""
        regex = SearchTerm.build('10/2').regex

        assert not regex.search('10/20 の件')
        assert not regex.search('110/2')
        assert not regex.search('2026-10-21')

    def test_full_date_does_not_match_another_full_year(self):
        """年付きの語は別の年の年付き表記（2025-10-12）には一致しないことを確認する。"""
        assert not SearchTerm.build('2026-10-12').regex.search('2025-10-12')

    @pytest.mark.parametrize('term', ['alpha', '13/45', '2026-13-01', '0/5', '1234', '10/12記録'])
    def test_returns_none_for_non_dates(self, term):
        """日付でない語・ありえない月日は日付扱いしないことを確認する。"""
        assert date_pattern(term) is None

    def test_plain_terms_stay_substring_matches(self):
        """日付でない語は大文字小文字を区別しない部分一致のままであることを確認する。"""
        term = SearchTerm.build('Alpha')

        assert term.pattern is None
        assert term.matches('xxALPHAxx')
        assert not term.matches('')
        assert not term.matches(None)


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

    def test_returns_each_matching_chunk_of_a_note(self, indexed_notes, indexing_service, user):
        """同じノートでヒットしたチャンクを ordinal 順にそれぞれ返すことを確認する。"""
        results = keyword_search(user, 'alpha')

        alpha_hits = [r for r in results if r['chunk'].note.path == '40_Knowledge/alpha.md']
        assert [r['chunk'].ordinal for r in alpha_hits] == [0, 1]
        assert [r['rank'] for r in results] == list(range(len(results)))

    def test_title_only_match_returns_the_first_chunk(self, indexed_notes, indexing_service, user):
        """タイトルだけで一致したノートは先頭チャンク 1 つだけを返すことを確認する。"""
        results = keyword_search(user, 'アルファ')

        assert [(r['chunk'].note.path, r['chunk'].ordinal) for r in results] == [
            ('40_Knowledge/alpha.md', 0)
        ]

    def test_caps_markdown_notes_at_max_chunks(self, user, db):
        """Markdown は同じノートから MAX_CHUNKS_PER_NOTE チャンクまでに抑えることを確認する。"""
        _note(user, 'long.md', *(['omega の節'] * (MAX_CHUNKS_PER_NOTE + 3)))

        results = keyword_search(user, 'omega')

        assert [r['chunk'].ordinal for r in results] == list(range(MAX_CHUNKS_PER_NOTE))

    def test_matches_csv_cell_value(self, indexed_notes, indexing_service, user):
        """CSV のチャンクもセルの値で拾え、該当する行範囲のチャンクが返ることを確認する。"""
        chunks = _ledger(user, '30_Areas/ledger.csv', 40, [29], 'uniquecellvalue')

        results = keyword_search(user, 'uniquecellvalue')

        assert len(chunks) > 1
        assert [r['chunk'].note.path for r in results] == ['30_Areas/ledger.csv']
        hit = results[0]['chunk']
        assert hit.content.startswith('id,item,memo\n')
        numbers = [int(n) for n in hit.heading.split(' ', 1)[1].split('-')]
        assert numbers[0] <= 31 <= numbers[-1]

    def test_returns_every_matching_csv_row_chunk(self, user, db):
        """CSV はヒットした行チャンクをすべて別々の結果として返すことを確認する。"""
        _ledger(user, '30_Areas/ledger.csv', 60, [4, 30, 55], 'rowmarker')

        hits = [r['chunk'] for r in keyword_search(user, 'rowmarker')]

        assert len(hits) == 3
        assert {c.note.path for c in hits} == {'30_Areas/ledger.csv'}
        assert len({c.heading for c in hits}) == 3
        assert [c.ordinal for c in hits] == sorted(c.ordinal for c in hits)

    def test_ranks_notes_by_matching_chunk_count_not_path(self, user, db):
        """パスの順ではなく、本文で一致したチャンクが多いノートを上位にすることを確認する。"""
        _note(user, 'a/early.md', 'sigma が 1 回')
        _note(user, 'z/late.csv', 'sigma の行', 'sigma の行', 'sigma の行')

        results = keyword_search(user, 'sigma')

        # 一致数の多い台帳が先頭。2 件目からはノートをまたいで順番に拾う（round-robin）
        assert [r['chunk'].note.path for r in results] == [
            'z/late.csv',
            'a/early.md',
            'z/late.csv',
            'z/late.csv',
        ]

    def test_title_match_breaks_ties(self, user, db):
        """一致チャンク数が同じなら、タイトルが語に一致するノートを上位にすることを確認する。"""
        _note(user, 'a.md', 'tau の話', title='無関係')
        _note(user, 'b.md', 'tau の話', title='tau のまとめ')

        results = keyword_search(user, 'tau')

        assert [r['chunk'].note.path for r in results] == ['b.md', 'a.md']

    def test_newer_notes_break_remaining_ties(self, user, db):
        """一致数もタイトルも同じなら modified_at の新しい順、不明は最後にすることを確認する。"""
        older = datetime(2020, 1, 1, tzinfo=dt_timezone.utc)
        newer = datetime(2024, 1, 1, tzinfo=dt_timezone.utc)
        _note(user, 'a.md', 'upsilon', title='x', modified_at=older)
        _note(user, 'b.md', 'upsilon', title='x', modified_at=newer)
        _note(user, '0.md', 'upsilon', title='x')

        results = keyword_search(user, 'upsilon')

        assert [r['chunk'].note.path for r in results] == ['b.md', 'a.md', '0.md']

    def test_relevant_ledger_is_not_cut_by_path_order(self, user, db):
        """一致するノートが多くても、一致の多い台帳がパス順で limit から落ちないことを確認する。

        以前はパス順に limit 件で切っていたため、パスが後ろの台帳が落ちていた。
        """
        for index in range(12):
            _note(user, f'a{index:02d}.md', '2026-10-12 phi')
        _note(user, 'z/ledger.csv', '10/12,phi', '10/12,phi', headings=['row 2', 'row 3'])

        results = keyword_search(user, '2026年10月12日 phi', limit=5)

        assert results[0]['chunk'].note.path == 'z/ledger.csv'
        assert len(results) == 5

    def test_date_term_matches_every_notation(self, user, db):
        """日付の語は本文の表記が違っても一致し、他の語との AND は保つことを確認する。"""
        _note(user, 'iso.md', '2026-10-12 chi')
        _note(user, 'slash.md', '10/12 chi')
        _note(user, 'kanji.md', '10月12日 chi')
        _note(user, 'other-day.md', '10/1 chi と 10/120 chi')
        _note(user, 'no-term.md', '2026-10-12 だけ')

        paths = {r['chunk'].note.path for r in keyword_search(user, '2026年10月12日 chi')}

        assert paths == {'iso.md', 'slash.md', 'kanji.md'}

    def test_natural_language_question_uses_the_date(self, user, db):
        """空白の無い日本語の質問文でも、含まれる日付で検索できることを確認する。"""
        _note(user, 'log.md', '10/12 に 2 件')
        _note(user, 'other.md', '10/13 に 1 件')

        results = keyword_search(user, '2026年10月12日の件数は何件でしたか？')

        assert [r['chunk'].note.path for r in results] == ['log.md']

    def test_empty_query_returns_nothing(self, indexed_notes, indexing_service, user):
        """空クエリでは検索しないことを確認する。"""
        assert keyword_search(user, '') == []

    def test_respects_limit(self, indexed_notes, indexing_service, user):
        """limit を超えるチャンクを返さないことを確認する。"""
        assert len(keyword_search(user, '。', limit=1)) == 1

    def test_ignores_other_users_notes(self, user, other_user, db):
        """他ユーザーのチャンクは一致しても返さないことを確認する。"""
        _note(user, 'mine.md', 'kappa')
        _note(other_user, 'theirs.md', 'kappa', 'kappa')

        assert [r['chunk'].note.path for r in keyword_search(user, 'kappa')] == ['mine.md']


class TestSearchCapPerNote:
    def test_caps_markdown_but_not_csv(self, user, db):
        """Markdown だけをノートごとの上限で間引き、CSV は全行チャンクを残すことを確認する。"""
        md = list(_note(user, 'a.md', *'xxxx').chunks.order_by('ordinal'))
        rows = list(_note(user, 'b.csv', *'xxxx').chunks.order_by('ordinal'))

        picked = cap_per_note([*md, *rows], limit=100)

        # round-robin: 各ノートの 1 件目 → 2 件目 → … の順。md は 2 件で打ち止め、csv は全行
        assert picked == [md[0], rows[0], md[1], rows[1], *rows[2:]]

    def test_keeps_order_and_limit(self, user, db):
        """並び順を保ったまま limit 件で止めることを確認する。"""
        md = list(_note(user, 'a.md', *'xx').chunks.order_by('ordinal'))
        rows = list(_note(user, 'b.csv', *'xxx').chunks.order_by('ordinal'))
        mixed = [rows[0], md[0], rows[1], md[1], rows[2]]

        assert cap_per_note(mixed, limit=3) == mixed[:3]

    def test_empty_input(self, db):
        """空の入力では空リストを返すことを確認する。"""
        assert cap_per_note([], limit=5) == []


class TestSearchBuildSnippet:
    def test_centres_on_the_first_matching_term(self):
        """最初にヒットした語の周辺を切り出すことを確認する。"""
        content = 'x' * 200 + 'target' + 'y' * 200

        snippet = build_snippet(content, ['target'])

        assert 'target' in snippet
        assert snippet.startswith('…')
        assert snippet.endswith('…')

    def test_centres_on_a_date_variant(self):
        """日付の語は本文の別表記（10/12）の位置を中心にすることを確認する。"""
        content = 'x' * 300 + ' 10/12 の記録 ' + 'y' * 300

        snippet = build_snippet(content, ['2026年10月12日'])

        assert '10/12 の記録' in snippet
        assert snippet.startswith('…')

    def test_accepts_search_terms(self):
        """SearchTerm のリストもそのまま受け取れることを確認する。"""
        snippet = build_snippet('a' * 300 + 'Target', [SearchTerm.build('target')])

        assert 'Target' in snippet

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
        assert set(results[0]) == {
            'path',
            'title',
            'heading',
            'snippet',
            'score',
            'modified_at',
            'github_url',
            'content',
        }

    def test_same_path_can_appear_with_different_headings(
        self, indexed_notes, indexing_service, monkeypatch
    ):
        """同じノートの別チャンクが heading 違いの別の結果として並ぶことを確認する。"""
        monkeypatch.setattr(search_module, 'semantic_search', lambda scope, q, limit=20: [])

        results = hybrid_search(indexing_service, 'alpha')

        alpha = [r for r in results if r['path'] == '40_Knowledge/alpha.md']
        assert [r['heading'] for r in alpha] == ['## 概要', '## 詳細']
        assert alpha[1]['snippet'].startswith('alpha')

    def test_fuses_by_chunk_and_caps_markdown_notes(
        self, indexed_notes, indexing_service, monkeypatch
    ):
        """RRF はチャンク単位で融合し、最終結果でも Markdown の上限をかけることを確認する。"""
        extra = NoteChunk.objects.create(
            note=indexed_notes['alpha'], ordinal=2, heading='## 追加', content='意味だけで近い'
        )
        detail = NoteChunk.objects.get(note=indexed_notes['alpha'], ordinal=1)
        monkeypatch.setattr(
            search_module,
            'semantic_search',
            lambda scope, q, limit=20: [
                {'chunk': detail, 'rank': 0},
                {'chunk': extra, 'rank': 1},
            ],
        )

        results = hybrid_search(indexing_service, 'alpha')

        alpha = [r for r in results if r['path'] == '40_Knowledge/alpha.md']
        # 詳細はキーワードと意味の両方で拾われて最上位。上限 2 なので 3 つ目は落ちる
        assert results[0]['heading'] == '## 詳細'
        assert len(alpha) == MAX_CHUNKS_PER_NOTE

    def test_returns_every_csv_row_hit_up_to_the_limit(
        self, user, indexing_service, monkeypatch
    ):
        """CSV の行チャンクはノートごとの上限なしで、limit まで並ぶことを確認する。"""
        monkeypatch.setattr(search_module, 'semantic_search', lambda scope, q, limit=20: [])
        _note(user, 'l.csv', *(['psi'] * 5), headings=[f'row {n}' for n in range(2, 7)])

        assert len(hybrid_search(indexing_service, 'psi', limit=10)) == 5
        limited = hybrid_search(indexing_service, 'psi', limit=3)
        assert [r['heading'] for r in limited] == ['row 2', 'row 3', 'row 4']

    def test_fuses_keyword_and_semantic_by_rrf(
        self, indexed_notes, indexing_service, monkeypatch
    ):
        """両方の検索でヒットしたチャンクが最上位に来ることを確認する。"""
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

    def test_keyword_hits_rank_above_semantic_only_hits(
        self, indexed_notes, indexing_service, monkeypatch
    ):
        """意味検索だけで拾ったチャンクは、キーワード一致のチャンクの後ろに来る。"""
        gamma_chunk = NoteChunk.objects.get(note=indexed_notes['gamma'])
        monkeypatch.setattr(
            search_module,
            'semantic_search',
            lambda scope, q, limit=20: [{'chunk': gamma_chunk, 'rank': 0}],
        )

        results = hybrid_search(indexing_service, 'alpha')

        # 意味検索の 1 位でも、キーワード一致（alpha）の各ノートの 1 件目より下に置かれる
        # （cap_per_note の round-robin で、alpha の 2 件目はさらに後ろに回りうる）
        paths = [r['path'] for r in results]
        gamma_at = paths.index('40_Knowledge/gamma/deep.md')
        assert gamma_at > 0
        assert all('alpha' in (r['content'] + r['title']).lower() for r in results[:gamma_at])
        assert all(r['path'] != '40_Knowledge/gamma/deep.md' for r in results[:gamma_at])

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

        assert [r['chunk'].note.path for r in results] == [
            'a.md',
            'b.md',
            'c.md',
            'a.md',
            'b.md',
            'c.md',
        ]
        assert [r['rank'] for r in results] == list(range(6))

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

    def test_caps_chunks_per_markdown_note(
        self, embedded_notes, indexing_service, monkeypatch, user
    ):
        """同じ Markdown ノートのチャンクは MAX_CHUNKS_PER_NOTE 件までにすることを確認する。"""
        monkeypatch.setattr(search_module, 'embed_texts', lambda texts: [_vector(1.0, 0.0)])

        results = search_module.semantic_search(user, 'どれでも')

        paths = [r['chunk'].note.path for r in results]
        assert all(paths.count(p) == MAX_CHUNKS_PER_NOTE for p in set(paths))

    def test_respects_limit(self, embedded_notes, indexing_service, monkeypatch, user):
        """limit はチャンク数の上限であることを確認する。"""
        monkeypatch.setattr(search_module, 'embed_texts', lambda texts: [_vector(1.0, 0.0)])

        results = search_module.semantic_search(user, 'どれでも', limit=3)

        assert [r['chunk'].note.path for r in results] == ['a.md', 'b.md', 'c.md']

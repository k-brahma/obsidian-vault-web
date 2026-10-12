"""キーワード検索・意味検索と、その RRF 融合。

検索は**チャンク単位**で行い、最後に「ノートごとの上限」をかけて返す。

- ``.csv``（台帳）は 1 チャンクが数行のレコードなので、ヒットした行チャンクを
  すべて別々の結果として返す（上限なし）。1 ノート 1 件にまとめると、台帳の
  別の行にある該当レコードが隠れてしまうため。
- ``.md`` は同じノートから最大 :data:`MAX_CHUNKS_PER_NOTE` チャンクまで。
  1 本の長いノートが結果を埋め尽くさないようにするため。

したがって同じ ``path`` が見出し（``heading``）違いで複数回現れうる。
``limit`` は返す結果（チャンク）の数の上限。

日付は vault の中で書き方が揺れる（``2026-10-12`` / ``10/12`` / ``10月12日`` など）
ので、日付らしい検索語はどの表記にも一致させる（:func:`date_pattern`）。

embedding が無い環境（``OPENAI_API_KEY`` 未設定）でもキーワード側だけで結果が
返ることを前提にしている。

**どの入口も必ず ``note__user`` で絞る。** 他ユーザーのチャンクが検索結果や
AI の根拠に混ざらないことは、この 1 点で担保している。
"""

import logging
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from django.db.models import F, Q
from pgvector.django import CosineDistance

from .embeddings import embed_texts
from .models import NoteChunk
from .services import indexable_suffix

logger = logging.getLogger('vault')

#: Reciprocal Rank Fusion の平滑化定数。順位差を穏やかにする慣用値。
RRF_K = 60

#: Markdown ノート 1 本から返すチャンク数の上限（CSV には適用しない）。
MAX_CHUNKS_PER_NOTE = 2

#: キーワード検索で一度に DB から読むチャンク数の上限（並べ替えは Python 側で
#: 行うため、ヒットを全件読む。異常に多いときの歯止め）。
KEYWORD_CHUNK_CAP = 2000

#: 融合前の各検索から取る候補数の倍率。ノートごとの上限で落ちる分を見込む。
CANDIDATE_FACTOR = 2

#: 空白を含まずこの文字数を超えるクエリは、自然文の質問とみなして日付だけを
#: 検索語として取り出す（日本語の質問文は 1 語の巨大な語になり、そのままでは
#: 何にも一致しないため）。
NATURAL_QUERY_MIN_CHARS = 12

#: snippet の前後に含める文字数と、クエリ語が見つからない場合の先頭文字数。
SNIPPET_WINDOW = 80
SNIPPET_FALLBACK = 160

#: Markdown の装飾記号（snippet をプレーンテキストにするために落とす）。
MARKDOWN_NOISE_RE = re.compile(r'(```+|~~~+|[*_`>#\[\]])')
WHITESPACE_RE = re.compile(r'\s+')

#: 検索語そのものが日付かを判定する（NFKC 正規化後の語に使う）。
#: ``2026-10-12`` / ``2026/10/12`` / ``2026.10.12`` / ``2026年10月12日``。
FULL_DATE_TERM_RE = re.compile(
    r'^(\d{4})(?:[-/.](\d{1,2})[-/.](\d{1,2})|年(\d{1,2})月(\d{1,2})日?)$'
)
#: 年なしの月日。``10/12`` / ``10月12日``。
MONTH_DAY_TERM_RE = re.compile(r'^(?:(\d{1,2})/(\d{1,2})|(\d{1,2})月(\d{1,2})日)$')

#: 自然文のクエリから日付らしい部分を抜き出す。年付きの形を先に試すので、
#: ``2026/10/12`` から ``10/12`` だけが切り出されることはない。
DATE_IN_TEXT_RE = re.compile(
    r'(?<!\d)(?:\d{4}(?:[-/.]\d{1,2}[-/.]\d{1,2}|年\d{1,2}月\d{1,2}日?)'
    r'|\d{1,2}月\d{1,2}日|\d{1,2}/\d{1,2})(?!\d)'
)


def split_terms(query: str) -> list[str]:
    """検索クエリを AND 条件の語に分解する。

    - 全角スペースも区切りとして扱う（日本語入力でそのまま打たれるため）。
    - 空白を含まない長いクエリ（:data:`NATURAL_QUERY_MIN_CHARS` 超）は自然文の
      質問とみなし、日付らしい部分（``2026年10月12日`` / ``10/12`` など）があれば
      それだけを語にする。AI コンシェルジュの最初の検索（質問文そのまま）が
      空振りしないようにするため。日付が無ければ元の 1 語のまま返す。

    :return: NFKC 正規化済みの語のリスト（重複なし、出現順）。
    """
    if not query:
        return []
    normalized = unicodedata.normalize('NFKC', query)
    terms = list(dict.fromkeys(term for term in normalized.split() if term))
    if len(terms) == 1 and len(terms[0]) > NATURAL_QUERY_MIN_CHARS:
        dates = [m.group(0) for m in DATE_IN_TEXT_RE.finditer(terms[0])]
        if dates:
            return list(dict.fromkeys(dates))
    return terms


def date_pattern(term: str) -> str | None:
    """日付らしい検索語を、どの表記にも一致する正規表現（の本体）にする。

    ``2026年10月12日`` / ``2026-10-12`` / ``2026/10/12`` / ``10/12`` / ``10月12日``
    のどれで検索しても、本文がどの書き方でも一致させるための変換。月日は
    ゼロ埋めの有無（``10/02`` と ``10/2``）も吸収する。

    - 年付きの語は、年付きの表記と年なしの月日表記の両方に一致させる
      （vault では年を省いて ``10/12`` と書くことが多いため。別の年の同じ月日にも
      一致しうるが、取りこぼしよりはよいと判断した）。
    - 年なしの語は、どの年の年付き表記にも一致させる。
    - 前後が数字の場合は一致させない（``10/2`` が ``10/20`` に一致しないように）。
      この境界は呼び出し側（:class:`SearchTerm`）が付ける。

    :param term: NFKC 正規化済みの検索語 1 つ。
    :return: 選択肢を ``|`` でつないだ正規表現。日付でなければ ``None``。
    """
    full = FULL_DATE_TERM_RE.match(term)
    if full:
        month = int(full.group(2) or full.group(4))
        day = int(full.group(3) or full.group(5))
        year_part = full.group(1)
    else:
        month_day = MONTH_DAY_TERM_RE.match(term)
        if not month_day:
            return None
        month = int(month_day.group(1) or month_day.group(3))
        day = int(month_day.group(2) or month_day.group(4))
        year_part = '[0-9]{4}'

    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    m = f'0?{month}'
    d = f'0?{day}'
    return '|'.join([f'{year_part}[-/.]{m}[-/.]{d}', f'{m}/{d}', f'{m}月{d}日'])


@dataclass(frozen=True)
class SearchTerm:
    """検索語 1 つと、その DB 条件・Python 側の一致判定。

    日付の語は表記揺れの正規表現（:func:`date_pattern`）、それ以外は大文字小文字を
    区別しない部分一致。DB の絞り込み・関連度の計算・snippet の位置決めが同じ
    規則を使うよう、ここにまとめる。
    """

    text: str
    pattern: str | None = None

    @classmethod
    def build(cls, text: str) -> 'SearchTerm':
        return cls(text=text, pattern=date_pattern(text))

    @property
    def regex(self) -> re.Pattern:
        if self.pattern is None:
            return re.compile(re.escape(self.text), re.IGNORECASE)
        return re.compile(rf'(?<![0-9])(?:{self.pattern})(?![0-9])')

    def q(self) -> Q:
        """本文かタイトルのどちらかに一致する、という DB 条件。

        日付の語は表記揺れの OR（正規表現の選択肢）になる。
        """
        if self.pattern is None:
            return Q(content__icontains=self.text) | Q(note__title__icontains=self.text)
        # PostgreSQL 側でも前後が数字でないことを確かめる（後読みを使わない形）
        regex = rf'(^|[^0-9])({self.pattern})([^0-9]|$)'
        return Q(content__iregex=regex) | Q(note__title__iregex=regex)

    def matches(self, text: str | None) -> bool:
        return bool(text) and self.regex.search(text) is not None


def build_terms(query: str) -> list[SearchTerm]:
    """クエリを :class:`SearchTerm` のリストにする（:func:`split_terms` + 日付判定）。"""
    return [SearchTerm.build(term) for term in split_terms(query)]


def cap_per_note(chunks: Iterable[NoteChunk], limit: int) -> list[NoteChunk]:
    """ノートをまたいで順番に拾いながら、ノートごとの上限をかけて ``limit`` 件に絞る。

    入力はスコア順のチャンク列。まず各ノートの 1 番目のチャンクをノートの登場順に
    拾い、次に各ノートの 2 番目、…と進める（round-robin）。1 つの台帳 CSV が
    何十行も一致したときに、それだけで上位を埋めて他のノートを押し出さない
    ようにするため。

    - ``.csv`` はノートごとの上限なし（行チャンクごとに別の結果）
    - それ以外（``.md``）は同じノートから :data:`MAX_CHUNKS_PER_NOTE` 件まで

    キーワード検索・意味検索・融合後の最終結果のすべてで同じ規則を使う。
    """
    groups: dict[int, list[NoteChunk]] = {}
    for chunk in chunks:
        groups.setdefault(chunk.note_id, []).append(chunk)

    picked: list[NoteChunk] = []
    depth = 0
    while len(picked) < limit:
        took = False
        for note_chunks in groups.values():
            if depth >= len(note_chunks):
                continue
            is_csv = indexable_suffix(note_chunks[0].note.path) == '.csv'
            if depth >= MAX_CHUNKS_PER_NOTE and not is_csv:
                continue
            picked.append(note_chunks[depth])
            took = True
            if len(picked) >= limit:
                break
        if not took:
            break
        depth += 1
    return picked


def _ranked(chunks: list[NoteChunk]) -> list[dict]:
    return [{'chunk': chunk, 'rank': rank} for rank, chunk in enumerate(chunks)]


def keyword_search(user, q: str, limit: int = 20) -> list[dict]:
    """本文チャンクとタイトルの部分一致（語ごとの AND）で検索し、関連度順に返す。

    チャンクは「すべての語が、本文かタイトルのどちらかに一致する」ものを拾う。
    ノートの並びは次の順で決める（パスの順ではない）。

    1. 本文だけで全語に一致したチャンクの数（多いほど上）
    2. タイトルがどれかの語に一致するか（一致する方が上）
    3. ``modified_at``（新しい方が上。不明は最後）
    4. パス（同点の安定化）

    1 ノートから返すチャンクは、本文で一致したチャンク（無ければタイトル一致で
    拾った先頭チャンク 1 つ）を ordinal 順に並べ、:func:`cap_per_note` の上限を
    かける。タイトル一致だけで全チャンクが数えられて上位に来ないよう、1. は
    本文での一致だけを数える。

    :param user: 検索対象のユーザー。このユーザーのノートだけを見る。
    :param q: 検索クエリ。空なら空リスト。
    :param limit: 返すチャンク数の上限。
    :return: ``{'chunk': NoteChunk, 'rank': int}`` のリスト（順位は 0 始まり）。
    """
    terms = build_terms(q)
    if not terms:
        return []

    queryset = NoteChunk.objects.select_related('note').filter(note__user=user)
    for term in terms:
        queryset = queryset.filter(term.q())
    rows = list(
        queryset.order_by(
            F('note__modified_at').desc(nulls_last=True), 'note__path', 'ordinal'
        )[:KEYWORD_CHUNK_CAP]
    )
    if len(rows) >= KEYWORD_CHUNK_CAP:
        logger.info('keyword search reached the chunk cap (%s)', KEYWORD_CHUNK_CAP)

    by_note: dict[int, list[NoteChunk]] = {}
    for chunk in rows:
        by_note.setdefault(chunk.note_id, []).append(chunk)

    scored = []
    for note_chunks in by_note.values():
        note = note_chunks[0].note
        content_hits = [c for c in note_chunks if all(t.matches(c.content) for t in terms)]
        title_bonus = any(t.matches(note.title) for t in terms)
        modified = note.modified_at.timestamp() if note.modified_at else float('-inf')
        key = (-len(content_hits), not title_bonus, -modified, note.path)
        scored.append((key, content_hits or note_chunks[:1]))
    scored.sort(key=lambda item: item[0])

    ordered = [chunk for _, chunks in scored for chunk in chunks]
    return _ranked(cap_per_note(ordered, limit))


def semantic_search(user, q: str, limit: int = 20) -> list[dict]:
    """埋め込みの cosine 距離でチャンクを意味検索する。

    チャンク単位で近い順に並べ、:func:`cap_per_note` のノートごとの上限をかける。
    embedding を作れない（キー未設定・API 失敗）場合や、インデックスに
    embedding 済みチャンクが無い場合は空リストを返す。

    :param user: 検索対象のユーザー。このユーザーのノートだけを見る。
    :param limit: 返すチャンク数の上限。
    :return: ``{'chunk': NoteChunk, 'rank': int}`` のリスト。
    """
    if not q or not q.strip():
        return []

    vectors = embed_texts([q])
    if not vectors or vectors[0] is None:
        return []

    queryset = (
        NoteChunk.objects.select_related('note')
        .filter(note__user=user)
        .exclude(embedding=None)
        .order_by(CosineDistance('embedding', vectors[0]))[: limit * 3]
    )
    return _ranked(cap_per_note(queryset, limit))


def hybrid_search(service, q: str, limit: int = 20) -> list[dict]:
    """キーワード検索と意味検索をチャンク単位の RRF で融合して返す。

    RRF を使う理由は、キーワードのヒット数と cosine 距離という尺度の違う 2 つを
    正規化なしに合成できるため。ただし並びは **キーワードに一致したチャンクを
    先に** し、意味検索だけで拾ったチャンクはその後ろに置く（それぞれの中では
    RRF の得点順）。日付や固有名詞の質問では意味検索側に無関係なノートが
    並びやすく、素の RRF だと両者が交互に出て、台帳の一致行が上位から押し出された
    ため（2026-10-12 の実例）。キーワードの一致が ``limit`` に満たないときだけ
    意味検索だけの結果が埋める。融合はチャンク id で行い、並べたあとに
    :func:`cap_per_note` でノートごとの上限（CSV は無制限、Markdown は
    :data:`MAX_CHUNKS_PER_NOTE`）をかける。同じ ``path`` が見出し違いで複数回
    現れうる。``score`` は表示用に最大値 1.0 へ正規化する。

    ``user`` ではなく :class:`~vault.services.VaultService` を受け取るのは、
    結果に載せる ``github_url`` がそのユーザーの ``VaultConfig``（repo と
    branch）に依存するため。

    :param limit: 返す結果（チャンク）の数の上限。
    :return: 各要素は ``path`` / ``title`` / ``heading`` / ``snippet`` / ``score``
        / ``modified_at`` / ``github_url`` / ``content``（RAG 用）を持つ dict。
    """
    if not q or not q.strip():
        return []

    candidates = limit * CANDIDATE_FACTOR
    keyword = keyword_search(service.user, q, limit=candidates)
    semantic = semantic_search(service.user, q, limit=candidates)

    scores: dict[int, float] = {}
    chunks: dict[int, NoteChunk] = {}

    for ranked in (keyword, semantic):
        for item in ranked:
            chunk = item['chunk']
            scores[chunk.id] = scores.get(chunk.id, 0.0) + 1.0 / (RRF_K + item['rank'] + 1)
            chunks.setdefault(chunk.id, chunk)

    if not scores:
        return []

    keyword_ids = {item['chunk'].id for item in keyword}
    ordered = sorted(
        chunks.values(),
        key=lambda c: (c.id not in keyword_ids, -scores[c.id], c.note.path, c.ordinal),
    )
    top = max(scores.values())

    terms = build_terms(q)
    results = []
    for chunk in cap_per_note(ordered, limit):
        note = chunk.note
        results.append(
            {
                'path': note.path,
                'title': note.title,
                'heading': chunk.heading,
                'snippet': build_snippet(chunk.content, terms),
                'score': round(scores[chunk.id] / top, 4) if top else 0.0,
                'modified_at': note.modified_at,
                'github_url': service.github_url(note.path),
                'content': chunk.content,
            }
        )
    return results


def build_snippet(content: str, terms: list) -> str:
    """チャンク本文から表示用のプレーンテキスト断片を作る。

    最初にヒットした語の周辺を切り出し、見つからなければ先頭を返す。
    日付の語は表記揺れのどれに一致した位置でもよい（``2026-10-12`` で検索して
    本文が ``10/12`` でも、その位置を中心にする）。
    Markdown の装飾記号は落とす（frontend でそのまま表示するため）。

    :param terms: 検索語（文字列）か :class:`SearchTerm` のリスト。
    """
    text = WHITESPACE_RE.sub(' ', MARKDOWN_NOISE_RE.sub('', content or '')).strip()
    if not text:
        return ''

    position = -1
    for term in terms:
        search_term = term if isinstance(term, SearchTerm) else SearchTerm.build(term)
        found = search_term.regex.search(text)
        if found:
            position = found.start()
            break

    if position == -1:
        snippet = text[:SNIPPET_FALLBACK]
        return snippet + ('…' if len(text) > SNIPPET_FALLBACK else '')

    start = max(0, position - SNIPPET_WINDOW)
    end = min(len(text), position + SNIPPET_WINDOW)
    snippet = text[start:end]
    if start > 0:
        snippet = '…' + snippet
    if end < len(text):
        snippet = snippet + '…'
    return snippet

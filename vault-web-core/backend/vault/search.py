"""キーワード検索・意味検索と、その RRF 融合。

検索結果は**ノート単位**に重複排除して返す（同じノートの複数チャンクが
ヒットしても 1 件）。embedding が無い環境（``OPENAI_API_KEY`` 未設定）でも
キーワード側だけで結果が返ることを前提にしている。

**どの入口も必ず ``note__user`` で絞る。** 他ユーザーのチャンクが検索結果や
AI の根拠に混ざらないことは、この 1 点で担保している。
"""

import logging
import re
import unicodedata

from django.db.models import Q
from pgvector.django import CosineDistance

from .embeddings import embed_texts
from .models import NoteChunk

logger = logging.getLogger('vault')

#: Reciprocal Rank Fusion の平滑化定数。順位差を穏やかにする慣用値。
RRF_K = 60

#: snippet の前後に含める文字数と、クエリ語が見つからない場合の先頭文字数。
SNIPPET_WINDOW = 80
SNIPPET_FALLBACK = 160

#: Markdown の装飾記号（snippet をプレーンテキストにするために落とす）。
MARKDOWN_NOISE_RE = re.compile(r'(```+|~~~+|[*_`>#\[\]])')
WHITESPACE_RE = re.compile(r'\s+')


def split_terms(query: str) -> list[str]:
    """検索クエリを AND 条件の語に分解する。

    全角スペースも区切りとして扱う（日本語入力でそのまま打たれるため）。
    """
    if not query:
        return []
    normalized = unicodedata.normalize('NFKC', query)
    return [term for term in normalized.split() if term]


def keyword_search(user, q: str, limit: int = 20) -> list[dict]:
    """本文チャンクとタイトルの部分一致（語ごとの AND）で検索する。

    :param user: 検索対象のユーザー。このユーザーのノートだけを見る。
    :param q: 検索クエリ。空なら空リスト。
    :param limit: 返すノート数の上限。
    :return: ``{'chunk': NoteChunk, 'rank': int}`` のリスト（順位は 0 始まり）。
    """
    terms = split_terms(q)
    if not terms:
        return []

    queryset = NoteChunk.objects.select_related('note').filter(note__user=user)
    for term in terms:
        queryset = queryset.filter(Q(content__icontains=term) | Q(note__title__icontains=term))

    results: list[dict] = []
    seen_notes: set[int] = set()
    for chunk in queryset.order_by('note__path', 'ordinal')[: limit * 5]:
        if chunk.note_id in seen_notes:
            continue
        seen_notes.add(chunk.note_id)
        results.append({'chunk': chunk, 'rank': len(results)})
        if len(results) >= limit:
            break
    return results


def semantic_search(user, q: str, limit: int = 20) -> list[dict]:
    """埋め込みの cosine 距離で意味検索する。

    embedding を作れない（キー未設定・API 失敗）場合や、インデックスに
    embedding 済みチャンクが無い場合は空リストを返す。

    :param user: 検索対象のユーザー。このユーザーのノートだけを見る。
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

    results: list[dict] = []
    seen_notes: set[int] = set()
    for chunk in queryset:
        if chunk.note_id in seen_notes:
            continue
        seen_notes.add(chunk.note_id)
        results.append({'chunk': chunk, 'rank': len(results)})
        if len(results) >= limit:
            break
    return results


def hybrid_search(service, q: str, limit: int = 20) -> list[dict]:
    """キーワード検索と意味検索を RRF で融合し、ノート単位で返す。

    RRF を使う理由は、キーワードのヒット数と cosine 距離という尺度の違う 2 つを
    正規化なしに合成できるため。``score`` は表示用に最大値 1.0 へ正規化する。

    ``user`` ではなく :class:`~vault.services.VaultService` を受け取るのは、
    結果に載せる ``github_url`` がそのユーザーの ``VaultConfig``（repo と
    branch）に依存するため。

    :return: 各要素は ``path`` / ``title`` / ``heading`` / ``snippet`` / ``score``
        / ``modified_at`` / ``github_url`` / ``content``（RAG 用）を持つ dict。
    """
    if not q or not q.strip():
        return []

    keyword = keyword_search(service.user, q, limit=limit)
    semantic = semantic_search(service.user, q, limit=limit)

    scores: dict[int, float] = {}
    chunks: dict[int, NoteChunk] = {}

    for ranked in (keyword, semantic):
        for item in ranked:
            chunk = item['chunk']
            note_id = chunk.note_id
            scores[note_id] = scores.get(note_id, 0.0) + 1.0 / (RRF_K + item['rank'] + 1)
            chunks.setdefault(note_id, chunk)

    if not scores:
        return []

    top = max(scores.values())
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], chunks[kv[0]].note.path))

    terms = split_terms(q)
    results = []
    for note_id, score in ordered[:limit]:
        chunk = chunks[note_id]
        note = chunk.note
        results.append(
            {
                'path': note.path,
                'title': note.title,
                'heading': chunk.heading,
                'snippet': build_snippet(chunk.content, terms),
                'score': round(score / top, 4) if top else 0.0,
                'modified_at': note.modified_at,
                'github_url': service.github_url(note.path),
                'content': chunk.content,
            }
        )
    return results


def build_snippet(content: str, terms: list[str]) -> str:
    """チャンク本文から表示用のプレーンテキスト断片を作る。

    最初にヒットした語の周辺を切り出し、見つからなければ先頭を返す。
    Markdown の装飾記号は落とす（frontend でそのまま表示するため）。
    """
    text = WHITESPACE_RE.sub(' ', MARKDOWN_NOISE_RE.sub('', content or '')).strip()
    if not text:
        return ''

    lowered = text.lower()
    position = -1
    for term in terms:
        found = lowered.find(term.lower())
        if found != -1:
            position = found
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

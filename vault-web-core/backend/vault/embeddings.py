"""OpenAI の埋め込み生成（意味検索・RAG 用）。

埋め込みは**あってもなくても動く**前提にしている。``OPENAI_API_KEY`` が空、
あるいは API 呼び出しが失敗した場合は例外にせず ``None`` を返し、検索は
キーワード側だけで成立させる。インデックス処理を API 障害で止めないための
責務境界であり、呼び出し側で try/except を書かなくて済むようにしている。
"""

import logging

from django.conf import settings
from openai import OpenAI

logger = logging.getLogger('vault')

#: 1 リクエストにまとめる入力数。
BATCH_SIZE = 100

#: 1 入力あたりの最大文字数（モデルのトークン上限に対する保守的な切り詰め）。
MAX_INPUT_CHARS = 8000


def embedding_enabled() -> bool:
    """埋め込みを生成できる設定になっているか。"""
    return bool(settings.OPENAI_API_KEY)


def embed_texts(texts: list[str]) -> list[list[float] | None]:
    """テキスト列を埋め込みベクトルに変換する。

    :param texts: 埋め込み対象。空リストなら空リストを返す。
    :return: ``texts`` と同じ長さのリスト。生成できなかった要素は ``None``。
    """
    if not texts:
        return []
    if not embedding_enabled():
        return [None] * len(texts)

    client = OpenAI(api_key=settings.OPENAI_API_KEY)
    results: list[list[float] | None] = []

    for start in range(0, len(texts), BATCH_SIZE):
        batch = [(t or '')[:MAX_INPUT_CHARS] or ' ' for t in texts[start : start + BATCH_SIZE]]
        try:
            response = client.embeddings.create(
                model=settings.OPENAI_EMBEDDING_MODEL,
                input=batch,
                dimensions=settings.OPENAI_EMBEDDING_DIMENSIONS,
            )
        except Exception as exc:
            logger.warning('embedding request failed for %d inputs: %s', len(batch), exc)
            results.extend([None] * len(batch))
            continue

        ordered = sorted(response.data, key=lambda item: item.index)
        if len(ordered) != len(batch):
            logger.warning('embedding response size mismatch (%d != %d)', len(ordered), len(batch))
            results.extend([None] * len(batch))
            continue
        results.extend([list(item.embedding) for item in ordered])

    return results

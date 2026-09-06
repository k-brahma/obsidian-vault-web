"""``embed_texts`` のバッチ処理と失敗時のフォールバックを検証する。

OpenAI の HTTP 呼び出しはせず、``OpenAI`` クライアントを差し替える。
"""

from unittest.mock import MagicMock

import pytest

from vault import embeddings
from vault.embeddings import BATCH_SIZE, MAX_INPUT_CHARS, embed_texts, embedding_enabled


class _FakeItem:
    def __init__(self, index, vector):
        self.index = index
        self.embedding = vector


@pytest.fixture
def fake_openai(monkeypatch, settings):
    """``OpenAI`` を差し替え、送られた入力を記録する fake を返す。"""
    settings.OPENAI_API_KEY = 'test-key'
    settings.OPENAI_EMBEDDING_DIMENSIONS = 4
    calls = []

    def _create(model, input, dimensions):
        calls.append(list(input))
        response = MagicMock()
        # 応答順を入れ替えて返し、index で並べ直せることを確かめられるようにする
        response.data = [_FakeItem(i, [float(i)] * dimensions) for i in range(len(input))][::-1]
        return response

    client = MagicMock()
    client.embeddings.create.side_effect = _create
    monkeypatch.setattr(embeddings, 'OpenAI', lambda api_key: client)
    return {'calls': calls, 'client': client}


class TestEmbeddingsEmbeddingEnabled:
    def test_true_when_api_key_is_set(self, settings):
        """API キーがあれば有効と判定することを確認する。"""
        settings.OPENAI_API_KEY = 'k'

        assert embedding_enabled() is True

    def test_false_when_api_key_is_empty(self, settings):
        """API キーが空なら無効と判定することを確認する。"""
        settings.OPENAI_API_KEY = ''

        assert embedding_enabled() is False


class TestEmbeddingsEmbedTexts:
    def test_empty_input_returns_empty_list(self):
        """入力が空なら API を呼ばず空リストを返すことを確認する。"""
        assert embed_texts([]) == []

    def test_returns_all_none_without_api_key(self, settings):
        """API キーが無ければ全要素 None を返すことを確認する。"""
        settings.OPENAI_API_KEY = ''

        assert embed_texts(['a', 'b']) == [None, None]

    def test_returns_vectors_in_input_order(self, fake_openai):
        """応答が順不同でも入力順に並べ直すことを確認する。"""
        result = embed_texts(['a', 'b', 'c'])

        assert result == [[0.0] * 4, [1.0] * 4, [2.0] * 4]

    def test_truncates_long_input(self, fake_openai):
        """長すぎる入力を切り詰めてから送ることを確認する。"""
        embed_texts(['あ' * (MAX_INPUT_CHARS + 500)])

        assert len(fake_openai['calls'][0][0]) == MAX_INPUT_CHARS

    def test_replaces_empty_string_with_space(self, fake_openai):
        """空文字はそのまま送らず空白に置き換えることを確認する。"""
        embed_texts([''])

        assert fake_openai['calls'][0] == [' ']

    def test_splits_into_batches(self, fake_openai):
        """BATCH_SIZE ごとに分割して呼ぶことを確認する。"""
        result = embed_texts(['x'] * (BATCH_SIZE + 5))

        assert len(fake_openai['calls']) == 2
        assert len(fake_openai['calls'][0]) == BATCH_SIZE
        assert len(fake_openai['calls'][1]) == 5
        assert len(result) == BATCH_SIZE + 5

    def test_api_failure_yields_none_without_raising(self, monkeypatch, settings):
        """API が例外を投げても落とさず None を返すことを確認する。"""
        settings.OPENAI_API_KEY = 'test-key'
        client = MagicMock()
        client.embeddings.create.side_effect = RuntimeError('service unavailable')
        monkeypatch.setattr(embeddings, 'OpenAI', lambda api_key: client)

        assert embed_texts(['a', 'b']) == [None, None]

    def test_size_mismatch_yields_none(self, monkeypatch, settings):
        """応答件数が入力と合わなければ None を返すことを確認する。"""
        settings.OPENAI_API_KEY = 'test-key'
        response = MagicMock()
        response.data = [_FakeItem(0, [0.1, 0.2])]
        client = MagicMock()
        client.embeddings.create.return_value = response
        monkeypatch.setattr(embeddings, 'OpenAI', lambda api_key: client)

        assert embed_texts(['a', 'b']) == [None, None]

    def test_one_failing_batch_does_not_lose_the_others(self, monkeypatch, settings):
        """1 バッチ失敗しても他のバッチの結果は保持することを確認する。"""
        settings.OPENAI_API_KEY = 'test-key'
        settings.OPENAI_EMBEDDING_DIMENSIONS = 2
        calls = {'n': 0}

        def _create(model, input, dimensions):
            calls['n'] += 1
            if calls['n'] == 1:
                raise RuntimeError('first batch failed')
            response = MagicMock()
            response.data = [_FakeItem(i, [1.0, 1.0]) for i in range(len(input))]
            return response

        client = MagicMock()
        client.embeddings.create.side_effect = _create
        monkeypatch.setattr(embeddings, 'OpenAI', lambda api_key: client)

        result = embed_texts(['x'] * (BATCH_SIZE + 2))

        assert result[:BATCH_SIZE] == [None] * BATCH_SIZE
        assert result[BATCH_SIZE:] == [[1.0, 1.0], [1.0, 1.0]]

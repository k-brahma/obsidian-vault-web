"""読み上げ（ElevenLabs）のテキスト整形と HTTP 呼び出しを検証する。

ElevenLabs には接続しない（``httpx.MockTransport`` で応答を差し替える）。
"""

import json
import logging

import httpx
import pytest

from vault import speech_service
from vault.speech_service import (
    CODE_BLOCK_PLACEHOLDER,
    SpeechNotConfiguredError,
    SpeechSynthesisError,
    speech_enabled,
    speech_text,
    synthesize_speech,
)


class TestSpeechServiceSpeechEnabled:
    def test_is_false_without_api_key(self, settings):
        """API キーが空なら読み上げ機能は無効になることを確認する。"""
        settings.ELEVENLABS_API_KEY = ''

        assert speech_enabled() is False

    def test_is_true_with_api_key(self, settings):
        """API キーがあれば読み上げ機能は有効になることを確認する。"""
        settings.ELEVENLABS_API_KEY = 'xi-test'

        assert speech_enabled() is True


class TestSpeechServiceSpeechText:
    def test_reads_wikilink_as_note_name_only(self):
        """出典の [[ノート名#見出し]] はノート名だけにすることを確認する。"""
        assert speech_text('根拠は [[読書メモ#要点]] です。') == '根拠は 読書メモ です。'

    def test_prefers_wikilink_alias(self):
        """[[ノート名|表示名]] は表示名を読むことを確認する。"""
        assert speech_text('[[a/b#c|そのノート]] を参照') == 'そのノート を参照'

    def test_replaces_fenced_code_block(self):
        """コードブロックは読まずに定型句へ置き換えることを確認する。"""
        text = speech_text('手順です。\n\n```python\nprint(1)\n```\n\n以上。')

        assert 'print' not in text
        assert CODE_BLOCK_PLACEHOLDER in text

    def test_strips_markdown_decorations(self):
        """見出し・箇条書き・強調・インラインコード・リンクの記号を落とすことを確認する。"""
        markdown = (
            '## まとめ\n'
            '- **重要** な点は `config` です\n'
            '1. [公式](https://example.com) を見る\n'
            '> 引用も *そのまま* 読む\n'
            '---\n'
        )

        text = speech_text(markdown)

        assert text == 'まとめ\n重要 な点は config です\n公式 を見る\n引用も そのまま 読む'

    def test_flattens_tables(self):
        """表は罫線を捨て、セルを読点でつないで読むことを確認する。"""
        markdown = '| 項目 | 値 |\n|---|---|\n| 速度 | 速い |\n'

        assert speech_text(markdown) == '項目、値\n速度、速い'

    def test_returns_empty_for_symbols_only(self):
        """記号だけの本文は空文字になることを確認する。"""
        assert speech_text('---\n\n***\n') == ''

    def test_truncates_at_sentence_boundary(self):
        """上限を超える本文は直前の文末で切ることを確認する。"""
        markdown = '一文目です。二文目です。三文目です。'

        assert speech_text(markdown, max_chars=13) == '一文目です。二文目です。'

    def test_truncates_hard_when_no_sentence_boundary(self):
        """前半に文末が無い長文は上限でそのまま切ることを確認する。"""
        assert speech_text('あ' * 50, max_chars=10) == 'あ' * 10

    def test_uses_settings_limit_by_default(self, settings):
        """max_chars 省略時は ELEVENLABS_MAX_CHARS を使うことを確認する。"""
        settings.ELEVENLABS_MAX_CHARS = 6

        assert speech_text('短い文。長い長い文。') == '短い文。'


@pytest.fixture
def elevenlabs(settings, monkeypatch):
    """ElevenLabs 向けの HTTP を捕まえて、指定した応答を返す。

    戻り値の ``calls`` に送られたリクエストが溜まる。``respond`` を差し替えると
    応答を変えられる。
    """
    settings.ELEVENLABS_API_KEY = 'xi-test'
    settings.ELEVENLABS_VOICE_ID = 'voice-1'
    settings.ELEVENLABS_MODEL_ID = 'model-1'

    class Recorder:
        calls: list[httpx.Request] = []

        @staticmethod
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b'ID3audio', headers={'content-type': 'audio/mpeg'})

    def handler(request: httpx.Request) -> httpx.Response:
        Recorder.calls.append(request)
        return Recorder.respond(request)

    original = httpx.Client

    def client_factory(**kwargs):
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(speech_service.httpx, 'Client', client_factory)
    return Recorder


@pytest.fixture
def vault_log(caplog, monkeypatch):
    """``vault`` ロガーの INFO を caplog で拾えるようにする。

    settings の LOGGING で ``propagate`` を切っているので、テストの間だけ戻す。
    """
    monkeypatch.setattr(logging.getLogger('vault'), 'propagate', True)
    caplog.set_level(logging.INFO, logger='vault')
    return caplog


class TestSpeechServiceSynthesizeSpeech:
    def test_raises_when_not_configured(self, settings):
        """API キーが無ければ HTTP を送らずに例外にすることを確認する。"""
        settings.ELEVENLABS_API_KEY = ''

        with pytest.raises(SpeechNotConfiguredError):
            synthesize_speech('こんにちは')

    def test_sends_text_to_the_configured_voice(self, elevenlabs):
        """voice / model / API キーを使って text-to-speech を叩き、音声を返すことを確認する。"""
        audio = synthesize_speech('こんにちは')

        assert audio == b'ID3audio'
        request = elevenlabs.calls[-1]
        assert request.method == 'POST'
        assert request.url.path == '/v1/text-to-speech/voice-1'
        assert request.url.params['output_format'] == 'mp3_44100_128'
        assert request.headers['xi-api-key'] == 'xi-test'
        assert json.loads(request.content) == {'text': 'こんにちは', 'model_id': 'model-1'}

    def test_logs_credit_cost_from_response_header(self, elevenlabs, vault_log):
        """消費クレジット（``character-cost``）をモデル・文字数と一緒にログへ残すことを確認する。"""
        elevenlabs.respond = staticmethod(
            lambda request: httpx.Response(
                200,
                content=b'ID3audio',
                headers={'character-cost': '101', 'request-id': 'req-1'},
            )
        )

        synthesize_speech('こんにちは')

        assert (
            'elevenlabs tts: credits=101 model=model-1 voice=voice-1 '
            'chars=5 bytes=8 request_id=req-1'
        ) in vault_log.text

    def test_logs_unknown_credit_cost_without_header(self, elevenlabs, vault_log):
        """ヘッダが無くても合成は成功し、ログには unknown と残すことを確認する。"""
        audio = synthesize_speech('こんにちは')

        assert audio == b'ID3audio'
        assert 'credits=unknown' in vault_log.text

    def test_raises_on_http_error(self, elevenlabs):
        """ElevenLabs が 4xx / 5xx を返したら例外にすることを確認する。"""
        elevenlabs.respond = staticmethod(
            lambda request: httpx.Response(401, json={'detail': 'invalid api key'})
        )

        with pytest.raises(SpeechSynthesisError):
            synthesize_speech('こんにちは')

    def test_raises_on_empty_audio(self, elevenlabs):
        """2xx でも本文が空なら例外にすることを確認する。"""
        elevenlabs.respond = staticmethod(lambda request: httpx.Response(200, content=b''))

        with pytest.raises(SpeechSynthesisError):
            synthesize_speech('こんにちは')

    def test_raises_on_connection_error(self, elevenlabs):
        """接続できなければ例外にすることを確認する。"""

        def _fail(request):
            raise httpx.ConnectError('boom', request=request)

        elevenlabs.respond = staticmethod(_fail)

        with pytest.raises(SpeechSynthesisError):
            synthesize_speech('こんにちは')

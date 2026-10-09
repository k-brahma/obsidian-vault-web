"""AI コンシェルジュの読み上げ（ElevenLabs Text to Speech）。

assistant 発言の Markdown を読み上げ向けの平文に整え、ElevenLabs に送って
音声（MPEG）を受け取る。合成は発言ごとに 1 回だけで、結果は
``ChatMessage.audio`` に保存して以後はそれを返す（API 層の責務）。
ここは「テキストを整える」「ElevenLabs を呼ぶ」の 2 つだけを担う。
"""

import logging
import re

import httpx
from django.conf import settings

logger = logging.getLogger('vault')

ELEVENLABS_BASE_URL = 'https://api.elevenlabs.io/v1'

#: ブラウザの ``<audio>`` がそのまま再生できる形式。
OUTPUT_FORMAT = 'mp3_44100_128'
AUDIO_CONTENT_TYPE = 'audio/mpeg'
AUDIO_SUFFIX = '.mp3'

#: ElevenLabs がその合成で消費したクレジットを返す応答ヘッダ。
CREDIT_COST_HEADER = 'character-cost'

#: ElevenLabs の問い合わせ用 ID を返す応答ヘッダ。
REQUEST_ID_HEADER = 'request-id'

#: 接続 / 読み出しのタイムアウト（秒）。読み出しは合成全体に掛かる。
REQUEST_TIMEOUT = httpx.Timeout(10.0, read=120.0)

#: コードブロックを読み上げる代わりに置く言葉。
CODE_BLOCK_PLACEHOLDER = '（コードは省略します）'

#: 文字数上限で切るときに文末とみなす文字。
SENTENCE_ENDINGS = '。．.!?！？\n'


class SpeechNotConfiguredError(RuntimeError):
    """ElevenLabs の API キーが設定されていない。"""


class SpeechSynthesisError(RuntimeError):
    """ElevenLabs が音声を返さなかった（HTTP エラー・接続失敗・空の応答）。"""


def speech_enabled() -> bool:
    """読み上げ機能が使えるか（API キーの有無）。"""
    return bool(settings.ELEVENLABS_API_KEY)


_FENCED_CODE = re.compile(r'```.*?```', re.DOTALL)
_INLINE_CODE = re.compile(r'`([^`]*)`')
_HTML_TAG = re.compile(r'<[^>\n]+>')
_WIKILINK = re.compile(r'\[\[([^\]|#]*)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]')
_MD_IMAGE = re.compile(r'!\[[^\]]*\]\([^)]*\)')
_MD_LINK = re.compile(r'\[([^\]]+)\]\([^)]*\)')
_HEADING = re.compile(r'^\s{0,3}#{1,6}\s+', re.MULTILINE)
_BLOCKQUOTE = re.compile(r'^\s{0,3}>\s?', re.MULTILINE)
_LIST_MARKER = re.compile(r'^\s*(?:[-*+]|\d+[.)])\s+', re.MULTILINE)
# 表の罫線行（|---|:--:|）は行ごと消す（改行も含めて、空行を残さない）
_TABLE_RULE = re.compile(
    r'^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(?:\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*(?:\n|$)', re.MULTILINE
)
_HORIZONTAL_RULE = re.compile(r'^\s*(?:-{3,}|\*{3,}|_{3,})\s*$', re.MULTILINE)
_EMPHASIS = re.compile(r'(\*{1,3}|_{1,3}|~~)(?=\S)(.+?)(?<=\S)\1')
_TABLE_PIPE = re.compile(r'[ \t]*\|[ \t]*')
_SPACES = re.compile(r'[ \t　]+')
_BLANK_LINES = re.compile(r'\n{3,}')


def speech_text(markdown: str, max_chars: int | None = None) -> str:
    """Markdown の返答を読み上げ用の平文にする。

    出典の ``[[ノート名#見出し]]`` はノート名だけ読む、コードブロックは
    読まない、記号（見出し・箇条書き・強調・表の罫線）は落とす、といった
    「聞いて自然か」の観点で整える。文字数が ``max_chars``（既定は
    ``ELEVENLABS_MAX_CHARS``）を超えるぶんは文末で切り捨てる。

    :param markdown: assistant 発言の本文。
    :param max_chars: 上限文字数。``None`` なら settings の値。
    :return: 読み上げ用テキスト（空なら読むものがない）。
    """
    limit = settings.ELEVENLABS_MAX_CHARS if max_chars is None else max_chars
    text = markdown.replace('\r\n', '\n')
    text = _FENCED_CODE.sub(CODE_BLOCK_PLACEHOLDER, text)
    text = _INLINE_CODE.sub(r'\1', text)
    text = _HTML_TAG.sub('', text)
    text = _MD_IMAGE.sub('', text)
    text = _WIKILINK.sub(lambda m: (m.group(2) or m.group(1)).strip(), text)
    text = _MD_LINK.sub(r'\1', text)
    text = _TABLE_RULE.sub('', text)
    text = _HORIZONTAL_RULE.sub('', text)
    text = _HEADING.sub('', text)
    text = _BLOCKQUOTE.sub('', text)
    text = _LIST_MARKER.sub('', text)
    # 強調は入れ子（***x***）があるので収束するまで剥がす
    while True:
        stripped = _EMPHASIS.sub(r'\2', text)
        if stripped == text:
            break
        text = stripped
    text = _TABLE_PIPE.sub('、', text)
    text = _SPACES.sub(' ', text)
    text = '\n'.join(line.strip(' 、') for line in text.split('\n'))
    text = _BLANK_LINES.sub('\n\n', text).strip()
    return _truncate_at_sentence(text, limit)


def _truncate_at_sentence(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(ch) for ch in SENTENCE_ENDINGS)
    # 文末が見つからない（前半に句点が全く無い）ときは上限でそのまま切る
    if cut < limit // 2:
        return head.rstrip()
    return head[: cut + 1].rstrip()


def synthesize_speech(text: str) -> bytes:
    """読み上げテキストを ElevenLabs に送り、音声（MPEG）を丸ごと受け取る。

    :param text: :func:`speech_text` で整えた平文。
    :raises SpeechNotConfiguredError: API キーが未設定。
    :raises SpeechSynthesisError: ElevenLabs が 2xx 以外を返した、接続に失敗した、
        または空の音声を返した。
    """
    if not speech_enabled():
        raise SpeechNotConfiguredError('ELEVENLABS_API_KEY is not set')

    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
            response = client.post(
                f'{ELEVENLABS_BASE_URL}/text-to-speech/{settings.ELEVENLABS_VOICE_ID}',
                params={'output_format': OUTPUT_FORMAT},
                headers={'xi-api-key': settings.ELEVENLABS_API_KEY, 'accept': AUDIO_CONTENT_TYPE},
                json={'text': text, 'model_id': settings.ELEVENLABS_MODEL_ID},
            )
    except httpx.HTTPError as exc:
        logger.exception('elevenlabs request failed')
        raise SpeechSynthesisError('could not reach ElevenLabs') from exc

    if response.status_code >= 400:
        detail = response.text[:500]
        logger.error('elevenlabs returned %s: %s', response.status_code, detail)
        raise SpeechSynthesisError(f'ElevenLabs returned HTTP {response.status_code}')
    if not response.content:
        logger.error('elevenlabs returned an empty body')
        raise SpeechSynthesisError('ElevenLabs returned no audio')
    logger.info(
        'elevenlabs tts: credits=%s model=%s voice=%s chars=%d bytes=%d request_id=%s',
        response.headers.get(CREDIT_COST_HEADER, 'unknown'),
        settings.ELEVENLABS_MODEL_ID,
        settings.ELEVENLABS_VOICE_ID,
        len(text),
        len(response.content),
        response.headers.get(REQUEST_ID_HEADER, '-'),
    )
    return response.content

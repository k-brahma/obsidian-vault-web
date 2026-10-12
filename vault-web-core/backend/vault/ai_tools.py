"""AI コンシェルジュに渡す読み取り専用ツール（Anthropic tool use）。

コンシェルジュは最初の検索結果（warm start）だけでは足りないとき、ここで
定義するツールで vault を追加で調べる。

- ``search_vault`` … ハイブリッド検索（本文は返さず、断片だけ）
- ``read_note`` … ノート / CSV の本文を区切って読む
- ``list_dir`` … ディレクトリ直下の一覧

**すべて利用者の** :class:`~vault.services.VaultService` **を通す**。パスの検証
（``..``・絶対パス・除外ディレクトリ）と利用者ごとの隔離はサービス側の規則が
そのまま効き、ここで別の規則を作らない。書き込み系のツールは持たせない。

ツールの失敗（不正なパス・存在しないノート）は例外にせず、``is_error`` 付きの
ツール結果として AI に返す。AI が言い直して続けられるようにするため。
"""

import json
import logging
from dataclasses import dataclass, field

from .search import hybrid_search
from .services import VaultPathError

logger = logging.getLogger('vault')

#: ``read_note`` が 1 回に返す本文の文字数。長いノートは ``offset`` で続きを読ませる。
READ_NOTE_CHARS = 8000

#: ``search_vault`` の既定件数と上限。
SEARCH_LIMIT_DEFAULT = 8
SEARCH_LIMIT_MAX = 20

#: ``list_dir`` が返すエントリ数の上限。
LIST_DIR_MAX_ENTRIES = 200

#: 1 回の質問でツールが AI に返せる出力の合計文字数。超えたら以後のツールは
#: 「上限に達した」とだけ返し、手元の情報で答えさせる（トークンと応答時間の上限）。
TOOL_OUTPUT_BUDGET_CHARS = 60_000

#: 出力上限に達したときにツール結果として返す文言。
BUDGET_EXHAUSTED_MESSAGE = (
    'ツール出力の上限に達したため、これ以上は調べられません。'
    'ここまでに得た情報だけで回答してください。'
)

#: 想定外の失敗で返す文言（内部情報は AI にも渡さない）。
TOOL_FAILED_MESSAGE = 'ツールの実行に失敗しました。'

TOOL_SEARCH_VAULT = 'search_vault'
TOOL_READ_NOTE = 'read_note'
TOOL_LIST_DIR = 'list_dir'

#: Anthropic Messages API の ``tools`` に渡す定義。
TOOLS = [
    {
        'name': TOOL_SEARCH_VAULT,
        'description': (
            '利用者の vault（Markdown ノートと CSV）をキーワードと意味の両方で検索する。'
            '結果はヒットしたチャンク（見出しの節、CSV なら数行）ごとに path / title / heading'
            ' / snippet / score を返す（本文全体は返さない）。同じ path が heading 違いで'
            '複数回返ることがある（CSV はヒットした行ごと、Markdown は 1 ノート 2 件まで）。'
            'スペース区切りの語は AND。日付は 2026-10-12 / 10/12 / 10月12日 などどの表記でも'
            '一致する。見つからないときは言い換え・別の語・固有名詞の一部・別の日付表記で'
            '検索し直す。中身を確かめるには read_note を使う。'
        ),
        'input_schema': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string', 'description': '検索語（自然文でもよい）'},
                'limit': {
                    'type': 'integer',
                    'description': (
                        f'返す件数（既定 {SEARCH_LIMIT_DEFAULT}、最大 {SEARCH_LIMIT_MAX}）'
                    ),
                    'minimum': 1,
                    'maximum': SEARCH_LIMIT_MAX,
                },
            },
            'required': ['query'],
        },
    },
    {
        'name': TOOL_READ_NOTE,
        'description': (
            'ノート（.md）または CSV（.csv）の本文を読む。path は search_vault や list_dir が'
            f'返した vault ルートからの相対パス。1 回に最大 {READ_NOTE_CHARS} 字を返し、'
            'truncated が true なら offset に続きの位置を渡して読み進める。'
        ),
        'input_schema': {
            'type': 'object',
            'properties': {
                'path': {'type': 'string', 'description': '例: 40_Knowledge/sample.md'},
                'offset': {
                    'type': 'integer',
                    'description': '読み始める文字位置（既定 0）',
                    'minimum': 0,
                },
            },
            'required': ['path'],
        },
    },
    {
        'name': TOOL_LIST_DIR,
        'description': (
            'vault のディレクトリ直下にあるサブディレクトリとノート / CSV の名前を一覧する。'
            'path を省略するとルート。ノートの置き場所の見当を付けるときに使う。'
        ),
        'input_schema': {
            'type': 'object',
            'properties': {
                'path': {
                    'type': 'string',
                    'description': 'vault ルートからのディレクトリの相対パス（省略でルート）',
                },
            },
        },
    },
]


@dataclass
class ToolOutcome:
    """1 回のツール実行の結果。

    :ivar content: AI に ``tool_result`` として返す文字列（JSON かエラー文）。
    :ivar is_error: ``tool_result`` の ``is_error`` に載せる値。
    :ivar detail: 画面の手順表示に出す短い補足（``5件`` など）。
    :ivar sources: AI が実際に受け取った根拠（:func:`~vault.ai_service.public_sources`
        と同じ形）。最後の ``sources`` イベントへ合流させる。
    """

    content: str
    is_error: bool = False
    detail: str = ''
    sources: list[dict] = field(default_factory=list)


def tool_label(name: str, tool_input) -> str:
    """ツール呼び出しを画面の手順表示用の日本語 1 行にする。

    ``tool`` イベントの ``label`` に使う。実行前に出すので結果には依存しない。
    """
    args = tool_input if isinstance(tool_input, dict) else {}
    if name == TOOL_SEARCH_VAULT:
        return f'検索: {str(args.get("query") or "").strip()}'
    if name == TOOL_READ_NOTE:
        return f'読む: {str(args.get("path") or "").strip()}'
    if name == TOOL_LIST_DIR:
        path = str(args.get('path') or '').strip()
        return f'一覧: {path or "ルート"}'
    return name


def _to_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _dumps(data) -> str:
    return json.dumps(data, ensure_ascii=False)


class ConciergeToolbox:
    """1 回の質問ぶんのツール実行器（出力の合計文字数もここで数える）。

    ツールの実装と出力上限の管理だけを担い、Anthropic API の呼び出しや会話の
    組み立ては :func:`vault.ai_service.run_concierge` が持つ。質問ごとに作り直す
    （上限は質問単位）。
    """

    def __init__(self, service, budget_chars: int = TOOL_OUTPUT_BUDGET_CHARS):
        self.service = service
        self.budget_chars = budget_chars
        self.used_chars = 0
        self.budget_exhausted = False

    def execute(self, name: str, tool_input) -> ToolOutcome:
        """ツールを 1 回実行し、AI に返す結果を作る。例外は投げない。

        - 不正なパス・存在しないノートは ``is_error`` の結果にする
        - 成功した出力が残りの上限を超えるなら、本文の代わりに上限到達を返す
        - 想定外の例外はログに残し、汎用の失敗文言だけを返す
        """
        if self.budget_exhausted:
            return self._exhausted()

        args = tool_input if isinstance(tool_input, dict) else {}
        try:
            if name == TOOL_SEARCH_VAULT:
                outcome = self._search_vault(args)
            elif name == TOOL_READ_NOTE:
                outcome = self._read_note(args)
            elif name == TOOL_LIST_DIR:
                outcome = self._list_dir(args)
            else:
                return ToolOutcome(
                    f'未知のツールです: {name}', is_error=True, detail='未知のツール'
                )
        except Exception:
            logger.exception('concierge tool failed (tool=%s)', name)
            return ToolOutcome(TOOL_FAILED_MESSAGE, is_error=True, detail='失敗')

        if outcome.is_error:
            return outcome
        if self.used_chars + len(outcome.content) > self.budget_chars:
            return self._exhausted()
        self.used_chars += len(outcome.content)
        return outcome

    def _exhausted(self) -> ToolOutcome:
        self.budget_exhausted = True
        return ToolOutcome(BUDGET_EXHAUSTED_MESSAGE, is_error=True, detail='出力の上限に到達')

    def _search_vault(self, args: dict) -> ToolOutcome:
        query = str(args.get('query') or '').strip()
        if not query:
            return ToolOutcome('query が空です。', is_error=True, detail='検索語が空')
        limit = max(1, min(_to_int(args.get('limit'), SEARCH_LIMIT_DEFAULT), SEARCH_LIMIT_MAX))

        hits = hybrid_search(self.service, query, limit=limit)
        compact = [
            {
                'path': hit['path'],
                'title': hit['title'],
                'heading': hit.get('heading'),
                'snippet': hit.get('snippet', ''),
                'score': hit.get('score'),
            }
            for hit in hits
        ]
        sources = [
            {
                'path': hit['path'],
                'title': hit['title'],
                'heading': hit.get('heading'),
                'github_url': hit.get('github_url'),
            }
            for hit in hits
        ]
        return ToolOutcome(_dumps(compact), detail=f'{len(hits)}件', sources=sources)

    def _read_note(self, args: dict) -> ToolOutcome:
        path = str(args.get('path') or '').strip()
        offset = max(0, _to_int(args.get('offset'), 0))
        try:
            note = self.service.read_note(path)
        except VaultPathError as exc:
            return ToolOutcome(f'読めないパスです: {exc}', is_error=True, detail='不正なパス')
        except FileNotFoundError:
            return ToolOutcome(
                f'ノートが見つかりません: {path}', is_error=True, detail='見つかりません'
            )

        body = note['body']
        total = len(body)
        text = body[offset : offset + READ_NOTE_CHARS]
        end = offset + len(text)
        result = {
            'path': note['path'],
            'title': note['title'],
            'total_chars': total,
            'offset': offset,
            'text': text,
            'truncated': end < total,
        }
        detail = f'{total}字中 {offset + 1}-{end}字' if text else f'{total}字中 0字'
        source = {
            'path': note['path'],
            'title': note['title'],
            'heading': None,
            'github_url': note.get('github_url'),
        }
        return ToolOutcome(_dumps(result), detail=detail, sources=[source])

    def _list_dir(self, args: dict) -> ToolOutcome:
        path = str(args.get('path') or '').strip()
        try:
            entries = self.service.list_dir(path)
        except VaultPathError as exc:
            return ToolOutcome(f'一覧できないパスです: {exc}', is_error=True, detail='不正なパス')
        except FileNotFoundError:
            return ToolOutcome(
                f'ディレクトリが見つかりません: {path}', is_error=True, detail='見つかりません'
            )

        shown = entries[:LIST_DIR_MAX_ENTRIES]
        result = {
            'path': path.strip('/'),
            'entries': [{'name': e['name'], 'type': e['type']} for e in shown],
            'truncated': len(entries) > len(shown),
        }
        return ToolOutcome(_dumps(result), detail=f'{len(entries)}件')

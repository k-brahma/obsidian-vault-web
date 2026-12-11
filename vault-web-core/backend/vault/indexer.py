"""vault のノート（``.md``）と台帳（``.csv``）を検索インデックスへ取り込む処理。

取り込み先は ``Note`` / ``NoteChunk``。

チャンク分割（Markdown は見出し単位、CSV はヘッダ付きの行のまとまり）・
wikilink 抽出・差分判定をここに置き、``VaultService``（git と
ファイル）と ``embeddings``（OpenAI）を組み合わせる。API と管理コマンドの
どちらからも同じ関数を呼ぶ。
"""

import csv
import io
import logging
import re
import time

from django.db import transaction
from django.utils import timezone

from .embeddings import embed_texts, embedding_enabled
from .models import Note, NoteChunk, SyncState
from .services import VaultBusyError, indexable_suffix, sweep_user_trash

logger = logging.getLogger('vault')

#: 1 チャンクの目安上限（文字数）。超えたら段落境界で分割する。
MAX_CHUNK_CHARS = 1500

#: 1 回の sync で埋め直す embedding 未設定チャンクの上限（同期を長引かせないため）。
MAX_BACKFILL_CHUNKS = 500

HEADING_RE = re.compile(r'^(#{1,6})\s+(.*)$')
WIKILINK_RE = re.compile(r'\[\[([^\[\]]+?)\]\]')
FENCE_RE = re.compile(r'^\s*(```|~~~)')


def chunk_note(body: str) -> list[tuple[str | None, str]]:
    """本文を見出し単位のチャンクへ分割する。

    見出し行そのものはチャンクの ``heading`` に持たせ、本文側には含めない。
    1 チャンクが :data:`MAX_CHUNK_CHARS` を超える場合は段落（空行）境界で
    さらに分割する。空チャンクは捨てる。

    :param body: frontmatter を除いた本文。
    :return: ``(heading or None, content)`` のリスト。
    """
    if not body:
        return []

    sections: list[tuple[str | None, list[str]]] = [(None, [])]
    in_fence = False

    for line in body.splitlines():
        if FENCE_RE.match(line):
            in_fence = not in_fence
            sections[-1][1].append(line)
            continue

        match = None if in_fence else HEADING_RE.match(line)
        if match:
            heading = f'{match.group(1)} {match.group(2).strip()}'.strip()
            sections.append((heading, []))
        else:
            sections[-1][1].append(line)

    chunks: list[tuple[str | None, str]] = []
    for heading, lines in sections:
        content = '\n'.join(lines).strip()
        if not content:
            continue
        for piece in _split_long(content):
            chunks.append((heading, piece))
    return chunks


def _split_long(content: str) -> list[str]:
    """長すぎるチャンクを段落境界で分割する。"""
    if len(content) <= MAX_CHUNK_CHARS:
        return [content]

    pieces: list[str] = []
    current: list[str] = []
    current_len = 0

    for paragraph in content.split('\n\n'):
        para = paragraph.strip()
        if not para:
            continue
        if current and current_len + len(para) + 2 > MAX_CHUNK_CHARS:
            pieces.append('\n\n'.join(current))
            current = []
            current_len = 0
        if len(para) > MAX_CHUNK_CHARS:
            # 段落単体が上限を超える場合は文字数で機械的に切る
            for start in range(0, len(para), MAX_CHUNK_CHARS):
                pieces.append(para[start : start + MAX_CHUNK_CHARS])
            continue
        current.append(para)
        current_len += len(para) + 2

    if current:
        pieces.append('\n\n'.join(current))
    return [p for p in pieces if p.strip()]


def chunk_csv(body: str) -> list[tuple[str | None, str]]:
    """CSV 本文を「ヘッダ行 + 連続するデータ行」のチャンクへ分割する。

    台帳類の CSV は 1 行が 1 件のレコードなので、見出し単位の
    :func:`chunk_note` ではなく行のまとまりで切る。どのチャンクにも先頭の
    ヘッダ行を付け、列名が分かる状態で検索・引用できるようにする。

    - 1 チャンクはヘッダ込みで :data:`MAX_CHUNK_CHARS` 以内に収める。
      ただし 1 行だけで上限を超える場合も行の途中では切らず、その行単独
      （+ ヘッダ）で 1 チャンクにする。
    - ``heading`` は ``rows 2-15`` / ``row 7`` の形で、ヘッダを 1 行目とした
      1 始まりのレコード番号を持たせる（引用で行範囲を示すため）。セル内改行が
      あるとファイル上の行番号とはずれる。
    - 空行は捨てる（番号は数える）。
    - ``csv`` モジュールで解析できない場合は、改行区切りの単純な分割に落とす。

    :param body: CSV の全文。
    :return: ``(heading, content)`` のリスト。ヘッダだけの CSV は 1 チャンク。
    """
    if not body or not body.strip():
        return []

    try:
        records = list(csv.reader(io.StringIO(body)))
        lines = [_csv_line(row) if row else '' for row in records]
    except csv.Error:
        lines = body.splitlines()

    numbered = [(number, line) for number, line in enumerate(lines, start=1) if line.strip()]
    if not numbered:
        return []

    header_number, header = numbered[0]
    data_rows = numbered[1:]
    if not data_rows:
        return [(_row_label(header_number, header_number), header)]

    groups: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    current_len = len(header)

    for number, line in data_rows:
        if current and current_len + 1 + len(line) > MAX_CHUNK_CHARS:
            groups.append(current)
            current = []
            current_len = len(header)
        current.append((number, line))
        current_len += 1 + len(line)
    if current:
        groups.append(current)

    return [
        (
            _row_label(group[0][0], group[-1][0]),
            '\n'.join([header, *(line for _, line in group)]),
        )
        for group in groups
    ]


def _csv_line(row: list[str]) -> str:
    """1 レコードを CSV テキスト 1 件（末尾改行なし）へ書き戻す。"""
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator='\n').writerow(row)
    return buffer.getvalue().rstrip('\n')


def _row_label(first: int, last: int) -> str:
    return f'row {first}' if first == last else f'rows {first}-{last}'


def chunk_for_path(path: str, body: str) -> list[tuple[str | None, str]]:
    """パスの拡張子に応じて :func:`chunk_csv` か :func:`chunk_note` を選ぶ。"""
    if indexable_suffix(path) == '.csv':
        return chunk_csv(body)
    return chunk_note(body)


def extract_wikilinks(body: str) -> list[str]:
    """``[[…]]`` のリンク先ノート名を出現順・重複なしで取り出す。

    ``[[name|alias]]`` と ``[[name#heading]]`` は ``name`` 部分だけを返す。
    コードブロック内の記述は無視する。
    """
    if not body:
        return []

    names: list[str] = []
    seen: set[str] = set()
    in_fence = False

    for line in body.splitlines():
        if FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for raw in WIKILINK_RE.findall(line):
            name = raw.split('|', 1)[0].split('#', 1)[0].strip()
            if name and name not in seen:
                seen.add(name)
                names.append(name)
    return names


@transaction.atomic
def _upsert_note(user, path: str, data: dict) -> Note:
    """ノート本体とチャンクを作り直す（embedding は後段でまとめて入れる）。

    CSV は wikilink を持たない扱いにし、チャンク分割は拡張子で切り替える。
    """
    is_csv = indexable_suffix(path) == '.csv'
    note, _ = Note.objects.update_or_create(
        user=user,
        path=path,
        defaults={
            'title': data['title'],
            'frontmatter': data['frontmatter'],
            'body': data['body'],
            'content_hash': data['content_hash'],
            'size': data['size'],
            'modified_at': data['modified_at'],
            'wikilinks': [] if is_csv else extract_wikilinks(data['body']),
        },
    )
    note.chunks.all().delete()
    NoteChunk.objects.bulk_create(
        [
            NoteChunk(note=note, ordinal=ordinal, heading=heading, content=content)
            for ordinal, (heading, content) in enumerate(chunk_for_path(path, data['body']))
        ]
    )
    return note


def _embed_pending(note_ids: list[int]) -> int:
    """embedding が未設定のチャンクをまとめて埋める。

    :return: 実際に embedding を書き込んだチャンク数。
    """
    if not note_ids or not embedding_enabled():
        return 0

    pending = list(
        NoteChunk.objects.filter(note_id__in=note_ids, embedding__isnull=True).order_by('id')
    )
    return _embed_chunks(pending)


def _embed_missing(user, limit: int = MAX_BACKFILL_CHUNKS) -> int:
    """そのユーザーの embedding 未設定チャンクを、古い順に ``limit`` 件まで埋める。

    以前の実行で embedding を作れなかったチャンク（API 障害・キー未設定・
    ``--no-embed``）は本文が変わらない限り差分に乗らないため、sync のたびに
    ここで少しずつ補う。

    :return: 実際に embedding を書き込んだチャンク数。
    """
    if not embedding_enabled():
        return 0
    pending = list(
        NoteChunk.objects.filter(note__user=user, embedding__isnull=True).order_by('id')[:limit]
    )
    return _embed_chunks(pending)


def _embed_chunks(pending: list[NoteChunk]) -> int:
    """渡されたチャンクに embedding を書き込み、書けた件数を返す。"""
    if not pending:
        return 0

    vectors = embed_texts([chunk.content for chunk in pending])
    updated = []
    for chunk, vector in zip(pending, vectors):
        if vector is None:
            continue
        chunk.embedding = vector
        updated.append(chunk)

    if updated:
        NoteChunk.objects.bulk_update(updated, ['embedding'])
    return len(updated)


def index_paths(service, paths, *, embed: bool = True) -> dict:
    """指定パスを読み込んで、そのユーザーのインデックスを更新する。

    ``content_hash`` が既存の ``Note`` と同じものはチャンクを作り直さずスキップする
    （差分同期を安価にするため）。ただし embedding が欠けているチャンクがあれば
    それだけは埋める。読めなくなったパスは ``Note`` ごと削除する。

    :param service: 対象ユーザーの :class:`~vault.services.VaultService`。
        ``Note`` の絞り込みはすべて ``service.user`` で行う。
    :param paths: vault ルートからの相対パスの列。
    :param embed: ``False`` なら embedding を作らない（``--no-embed``）。
    :return: ``{'indexed': int, 'skipped': int, 'removed': int, 'embedded_chunks': int}``
    """
    user = service.user
    paths = list(paths)
    existing = {
        path: (content_hash, note_id)
        for path, content_hash, note_id in Note.objects.filter(
            user=user, path__in=paths
        ).values_list('path', 'content_hash', 'id')
    }

    indexed = 0
    skipped = 0
    removed = 0
    touched_note_ids: list[int] = []

    for path in paths:
        try:
            data = service.read_note(path)
        except (FileNotFoundError, OSError):
            # git 上は変更扱いでも実体が消えている（削除・除外への移動）
            removed += remove_paths(user, [path])
            continue
        except Exception:
            logger.warning('failed to read note during indexing (path=%s)', path)
            continue

        known = existing.get(path)
        if known and known[0] == data['content_hash']:
            skipped += 1
            # 本文は同じでも、前回 embedding を作れなかったチャンクは埋め直す
            touched_note_ids.append(known[1])
            continue

        note = _upsert_note(user, path, data)
        touched_note_ids.append(note.id)
        indexed += 1

    embedded = _embed_pending(touched_note_ids) if embed else 0
    return {
        'indexed': indexed,
        'skipped': skipped,
        'removed': removed,
        'embedded_chunks': embedded,
    }


def remove_paths(user, paths) -> int:
    """そのユーザーのインデックスからノートを削除する。

    チャンクは cascade で消えるため、戻り値は ``Note`` の削除件数だけを数える
    （``delete()`` の第 1 要素は関連行を含む合計で、API の ``removed`` とは意味が
    違う）。

    :return: 削除した ``Note`` の件数。
    """
    paths = list(paths)
    if not paths:
        return 0
    _, per_model = Note.objects.filter(user=user, path__in=paths).delete()
    return per_model.get('vault.Note', 0)


def full_reindex(service, *, embed: bool = True) -> dict:
    """そのユーザーの vault 全体を走査してインデックスを作り直す。

    vault から消えたノートも取り除くため、初回構築と整合性回復の両方に使える。
    """
    user = service.user
    paths = list(service.iter_note_paths())
    result = index_paths(service, paths, embed=embed)

    stale = list(
        Note.objects.filter(user=user).exclude(path__in=paths).values_list('path', flat=True)
    )
    result['removed'] += remove_paths(user, stale)

    state = SyncState.load(user)
    state.last_indexed_at = timezone.now()
    state.save()
    return result


def incremental_reindex(service, changed_paths, removed_paths, *, embed: bool = True) -> dict:
    """変更・削除されたパスだけを反映する。"""
    result = index_paths(service, changed_paths, embed=embed)
    result['removed'] += remove_paths(service.user, removed_paths)

    state = SyncState.load(service.user)
    state.last_indexed_at = timezone.now()
    state.save()
    return result


def sync_and_index(service, *, embed: bool = True) -> dict:
    """git から取り込み、差分だけ再インデックスして状態を更新する。

    sync と capture は同時に 1 本だけ動かす（ロックを取れなければ
    :class:`~vault.services.VaultBusyError`）。ロックはユーザー専用なので、
    他の利用者の同期を待たされることはない。ローカルに未 push の commit が
    残っていれば、ここで push を再試行する。

    :return: API_CONTRACT §1 の ``POST /api/vault/sync/`` 応答に対応する dict。
    :raises VaultBusyError: 同じユーザーの sync / capture が実行中の場合。
    """
    started = time.monotonic()
    user = service.user

    with service.lock():
        # ロックを取るまでに設定が消えている / 変わっている可能性がある
        service.reload_config()
        # 前回の削除で消し損ねた**自分の**退避物をここで回収する。他人の分に
        # 触らないのは、まだ commit していない退避物を横から奪わないため。
        sweep_user_trash(user.id)
        service.ensure_repo()
        pull_result = service.pull()
        service.push_if_ahead()

        # 差分の起点は「前回インデックスした commit」。pull 前の HEAD を使うと、
        # その間に capture が積んだ commit（と capture 前の pull で取り込んだ
        # 変更）が差分から漏れて索引に入らない。起点が clone に無ければ
        # （repo の付け替え・履歴の書き換え）フルインデックスで追いつく。
        state = SyncState.load(user)
        before = state.head_commit if service.has_commit(state.head_commit) else None

        if not before:
            result = full_reindex(service, embed=embed)
            changed_count = result['indexed'] + result['skipped']
        else:
            changed, removed = service.changed_note_paths(before, pull_result['after'])
            result = incremental_reindex(service, changed, removed, embed=embed)
            changed_count = len(changed) + len(removed)
            # 差分に乗らない既存ノートの embedding 欠けを補う（フルインデックスは
            # index_paths が全ノート分を補うので不要）
            if embed:
                result['embedded_chunks'] += _embed_missing(user)

        head_commit, head_committed_at = service.head_info()
        now = timezone.now()
        state = SyncState.load(user)
        state.head_commit = head_commit
        state.head_committed_at = head_committed_at
        state.last_synced_at = now
        state.last_indexed_at = now
        state.save()

    return {
        'pulled': pull_result['pulled'],
        'head_commit': head_commit,
        'changed': changed_count,
        'indexed': result['indexed'],
        'removed': result['removed'],
        'embedded_chunks': result['embedded_chunks'],
        'duration_ms': int((time.monotonic() - started) * 1000),
    }


__all__ = [
    'VaultBusyError',
    'chunk_csv',
    'chunk_for_path',
    'chunk_note',
    'extract_wikilinks',
    'full_reindex',
    'incremental_reindex',
    'index_paths',
    'remove_paths',
    'sync_and_index',
]

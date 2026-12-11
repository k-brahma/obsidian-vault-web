"""vault の GitHub clone を扱う唯一の入口（``VaultService``）。

API・indexer・管理コマンドはすべてこのクラス経由でファイルシステムと git に
触る。ここに集約する理由は 3 つ:

- **パスの安全規則を 1 箇所で強制するため**。``..``・絶対パス・symlink・除外
  ディレクトリの判定を呼び出し側に散らさない。
- **書き込み経路を 1 本にするため**。Web からの書き込みは Inbox 配下への新規
  ファイル追加だけで、既存ノートの上書き・削除は行わない。
- **利用者ごとの隔離を保つため**。clone・Deploy Key・ロックはすべて
  :class:`~vault.models.VaultConfig` が指すユーザー専用ディレクトリに置き、
  ユーザーをまたいで共有しない。

ノート本文はログに出さない（vault の中身をサーバログに残さないため）。
"""

import base64
import contextlib
import errno
import fcntl
import hashlib
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.parse
import uuid
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from pathlib import Path

import frontmatter
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import LOCK_DIR_NAME, Note, SyncState, VaultConfig
from .validators import (
    GIT_COMMAND,
    VaultConfigError,
    ensure_repo_url_allowed,
    render_blob_url,
    validate_relative_dir,
)

logger = logging.getLogger('vault')

#: git サブプロセスのタイムアウト（秒）。ネットワーク越しの fetch/push を含む。
GIT_TIMEOUT = 120

#: 接続確認（``ls-remote``）のタイムアウト（秒）。画面から同期的に呼ぶので短い。
LS_REMOTE_TIMEOUT = 30

#: ssh の接続タイムアウト（秒）。到達するホストとしないホストの応答時間差を
#: 縮め、``/config/test/`` が到達性オラクルになりにくくする（allowlist と併用）。
SSH_CONNECT_TIMEOUT = 5

#: capture のタイトル上限（文字数）とファイル名のバイト長上限。
#: 後者は多くのファイルシステムの 255 バイト制限に対する余裕を見た値。
MAX_CAPTURE_TITLE_CHARS = 100
MAX_FILENAME_BYTES = 200

#: Windows / GitHub 双方で安全に扱えないファイル名文字。``-`` に置換する。
FILENAME_FORBIDDEN_RE = re.compile(r'[/\\:*?"<>|]')

#: 同名ファイルがあったときに付ける連番の上限。
MAX_FILENAME_ATTEMPTS = 100

#: symlink を辿らずに open するフラグ。POSIX 以外では 0（無効）になる。
#: 実行環境は Linux コンテナなので実質つねに有効。
O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)

#: 破壊的な削除の退避先（``VAULT_DATA_DIR`` 直下）。作業領域と同じ
#: ファイルシステムに置くことで ``os.rename`` を atomic に使える。
TRASH_DIR_NAME = '.trash'

#: ``.trash`` に取り残されたものを回収するまでの猶予。平文の Deploy Key を
#: 含むので長く置かない。
TRASH_RETENTION = timedelta(hours=24)

#: ``.trash`` のエントリ名の区切り。``user_id``（UUID）にもディレクトリ名にも
#: ``-`` が含まれるため、確実に分解できる ``__`` を使う。
TRASH_NAME_SEPARATOR = '__'

#: 退避時刻をエントリ名に埋めるときの書式。``os.rename`` は inode の mtime を
#: 更新しないので、保持期間の判定は mtime ではなくこの stamp を見る。
TRASH_STAMP_FORMAT = '%Y%m%d%H%M%S'

#: ``test_connection`` が返す定型メッセージ。git の生出力は載せない
#: （鍵・トークン・リモートのパスが混ざりうるため）。
CONNECTION_OK = 'connected'
CONNECTION_AUTH_FAILED = 'authentication failed'
CONNECTION_NOT_FOUND = 'repository not found'
CONNECTION_TIMEOUT = 'timeout'
CONNECTION_ERROR = 'error'


#: インデックス・読み出しの対象にする拡張子。``.md`` はノート、``.csv`` は
#: 台帳類で、AI コンシェルジュが行を引けるように含める。
#: 判定は大文字小文字を区別する（``.md`` の従来挙動に合わせる）。
INDEXABLE_SUFFIXES = ('.md', '.csv')

#: 利用者が vault に置ける AI コンシェルジュ向けの案内ファイル（固定の相対パス）。
#: ドット始まりのディレクトリなのでインデックス・閲覧の対象外で、
#: :meth:`VaultService.read_concierge_guide` だけが読む。
CONCIERGE_GUIDE_DIR = '.vault-web'
CONCIERGE_GUIDE_FILE = 'concierge.md'

#: 案内ファイルを読む上限（バイト）。system prompt に入れるのはさらに
#: :data:`vault.ai_service.CONCIERGE_GUIDE_MAX_CHARS` 字までに切る。
CONCIERGE_GUIDE_MAX_BYTES = 64 * 1024


def indexable_suffix(path: str) -> str | None:
    """パスがインデックス対象の拡張子で終わっていればその拡張子を返す。

    拡張子の判定をここに集約し、パス検証・列挙・差分判定・タイトル生成が
    同じ規則を使うようにする。除外ディレクトリやドットファイルの判定は
    行わない（それは :class:`VaultService` 側の責務）。

    :param path: 相対パスまたはファイル名。
    :return: ``'.md'`` / ``'.csv'``、対象外なら ``None``。
    """
    for suffix in INDEXABLE_SUFFIXES:
        if path.endswith(suffix) and len(path) > len(suffix):
            return suffix
    return None


def decode_note_bytes(data: bytes) -> str:
    """ノートのバイト列をテキストにする。

    Obsidian 以外のツールで保存された UTF-16（BOM 付き）のファイルが混ざることが
    あり、UTF-8 として読むと NUL が混入して PostgreSQL に保存できない。BOM で
    エンコーディングを判定し、残った NUL は落とす。
    """
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = data.decode('utf-16', errors='replace')
    elif data.startswith(b'\xef\xbb\xbf'):
        text = data[3:].decode('utf-8', errors='replace')
    else:
        text = data.decode('utf-8', errors='replace')
    return text.replace('\x00', '')


class VaultError(Exception):
    """vault 操作の基底例外。"""


class VaultPathError(VaultError):
    """パスが安全規則に反する。API 層で 400 に変換する。"""


class VaultBusyError(VaultError):
    """sync / capture が既に実行中でロックを取れなかった。API 層で 409。"""


class VaultGitError(VaultError):
    """git コマンドが失敗した。API 層で 502。"""


class VaultPushError(VaultGitError):
    """commit はできたが push に失敗した。API 層で 502。

    commit はローカルに残るため、次回の sync / capture の ``pull --rebase`` →
    ``push`` で再送される。呼び出し側でロールバックしないこと。
    """


class VaultNotConfiguredError(VaultError):
    """そのユーザーの ``VaultConfig`` が無い（または ``repo_url`` が空）。

    API 層で 409 ``vault not configured`` に変換し、frontend を
    ``/settings/vault`` へ誘導する。
    """


def _utc(dt: datetime) -> datetime:
    """naive datetime を UTC 付きにそろえる。"""
    if timezone.is_naive(dt):
        return dt.replace(tzinfo=dt_timezone.utc)
    return dt.astimezone(dt_timezone.utc)


def classify_connection_error(stderr: str) -> str:
    """``ls-remote`` の失敗理由を定型メッセージに丸める。

    stderr をそのまま画面へ返すと Deploy Key のパスやリモートの詳細が漏れる
    ため、分類だけを外に出す（原文はログにだけ残す）。
    """
    lowered = (stderr or '').lower()
    if 'permission denied' in lowered or 'publickey' in lowered or 'authenticity' in lowered:
        return CONNECTION_AUTH_FAILED
    if 'not found' in lowered or 'does not exist' in lowered or 'not appear to be a git' in lowered:
        return CONNECTION_NOT_FOUND
    return CONNECTION_ERROR


def generate_deploy_key(config: VaultConfig) -> dict:
    """ed25519 の鍵ペアを作って ``config`` に保存する（保存は呼び出し側）。

    OpenSSH 形式の秘密鍵を暗号化して持ち、公開鍵は GitHub の Deploy keys に
    そのまま貼れる 1 行（``ssh-ed25519 AAAA… vault-web (<email>)``）にする。

    :return: ``{'deploy_key_public': str, 'deploy_key_fingerprint': str}``。
        秘密鍵は返さない（API に載せてはいけないため）。
    """
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode('utf-8')
    public_raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode('utf-8')

    public_line = f'{public_raw} vault-web ({config.user.email})'
    fingerprint = ssh_fingerprint(public_raw)
    config.set_deploy_key(private_pem, public_line, fingerprint)
    return {'deploy_key_public': public_line, 'deploy_key_fingerprint': fingerprint}


def ssh_fingerprint(public_raw: str) -> str:
    """``ssh-ed25519 AAAA…`` から ``SHA256:…``（末尾 ``=`` なし）を作る。"""
    blob = base64.b64decode(public_raw.split()[1])
    digest = hashlib.sha256(blob).digest()
    return 'SHA256:' + base64.b64encode(digest).decode('ascii').rstrip('=')


def _write_private_key(key_path: Path, content: str) -> None:
    """Deploy Key の秘密鍵を 0600 で書き出す。

    露出する窓を作らないために 2 つの工夫をしている:

    - **新しい一時ファイルに書いてから :func:`os.replace` で差し替える。**
      既存ファイルを ``O_TRUNC`` で開き直してもモードは既存のまま（例えば 0644）
      なので、後から ``chmod`` するまでの間に読まれうる。一時ファイルなら
      ``O_EXCL`` で「最初から 0600 の新しい inode」に書ける。差し替えは
      ``os.replace`` なので、読み手から見て中途半端な状態にもならない。
    - ``os.fchmod`` を書き込み前に必ず通す（``os.open`` の mode は umask で
      削られるため）。

    既存が symlink や非通常ファイルなら（別の場所へ書かせる細工なので）消してから
    作り直す。``O_NOFOLLOW`` で競合時も辿らない。
    """
    try:
        info = key_path.lstat()
    except FileNotFoundError:
        info = None

    if info is not None and not stat.S_ISREG(info.st_mode):
        key_path.unlink()
        info = None

    if info is not None:
        try:
            if key_path.read_text(encoding='utf-8') == content:
                os.chmod(key_path, 0o600)
                return
        except OSError:
            pass

    # 前回の中断で残った一時ファイル（秘密鍵の中身が入っている）を片付ける。
    # **内容一致の早期 return より後**に置くのが肝で、先に掃除すると並走する
    # 別リクエストが書いている最中の一時ファイルを消して 500 にしてしまう。
    for leftover in key_path.parent.glob(f'.{key_path.name}.*'):
        leftover.unlink(missing_ok=True)

    # 固定名の一時ファイルは、並行する 2 本が同じ名前を掴んで潰し合う。
    # mkstemp なら名前の生成と排他生成が一体で、0600 で作られる。
    fd, tmp_name = tempfile.mkstemp(dir=key_path.parent, prefix=f'.{key_path.name}.')
    tmp_path = Path(tmp_name)
    replaced = False
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, key_path)
        replaced = True
    finally:
        # 差し替えに失敗した場合も、秘密鍵入りの一時ファイルを残さない
        if not replaced:
            tmp_path.unlink(missing_ok=True)


def ensure_private_dir(path: Path) -> Path:
    """ディレクトリを 0700 で用意する（既存でも締め直す）。

    ``mkdir`` の mode は umask に削られるので、作成済みかどうかに関わらず
    ``chmod`` を通す。配下に平文の Deploy Key と vault 全文が入るため、
    他ユーザーから覗ける状態にしない。
    """
    if path.is_symlink():
        raise VaultError(f'{path.name} must not be a symlink')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def trash_root() -> Path:
    """退避先（``<VAULT_DATA_DIR>/.trash``）。作業領域と同じファイルシステム。"""
    return Path(settings.VAULT_DATA_DIR) / TRASH_DIR_NAME


def _assert_within_data_root(path: Path) -> None:
    """``VAULT_DATA_DIR`` の内側を指しているかを確かめる。

    削除・移動の対象を決めるのはこちら側だが、``VAULT_DATA_DIR`` が symlink に
    差し替えられていると外へ飛び出しうる。実体パスで封じ込めを確認する。

    **末尾が symlink のときは解決しない。** 解決してしまうとリンク先の場所で
    判定してしまい、「``.trash`` に混ざった symlink そのものを消す」ことが
    できなくなる（退会処理が永久に失敗する）。親までの封じ込めを見る。
    """
    root = Path(settings.VAULT_DATA_DIR).resolve()
    resolved = path.parent.resolve() / path.name if path.is_symlink() else path.resolve()
    if resolved == root or root not in resolved.parents:
        raise VaultError(f'refusing to touch a path outside the vault data root: {path}')


def _trash_entry_name(user_id, name: str, *, now) -> str:
    """``.trash`` 内のエントリ名を組み立てる。

    区切りに ``__`` を使うのは、``user_id``（UUID）にもディレクトリ名にも
    ``-`` が含まれるため。``__`` なら :func:`parse_trash_entry` で確実に
    分解できる。

    :raises VaultError: 構成要素に区切り文字が混ざっている場合（そのまま
        使うと名前を分解できず、持ち主も退避時刻も読めない退避物になる）。
    """
    for part in (str(user_id), name):
        if TRASH_NAME_SEPARATOR in part:
            raise VaultError(f'cannot stage "{name}": the name must not contain "__"')
    stamp = now.strftime(TRASH_STAMP_FORMAT)
    return TRASH_NAME_SEPARATOR.join(
        [str(user_id), name, stamp, uuid.uuid4().hex[:8]]
    )


def parse_trash_entry(name: str) -> tuple[str | None, datetime | None]:
    """``.trash`` のエントリ名から ``(user_id, 退避時刻)`` を取り出す。

    **保持期間の判定に mtime を使わない**のは、``os.rename`` が inode の mtime
    を更新しないから。退避したばかりの作業ツリーでも中身の mtime は古く、
    そのまま判定すると「猶予を過ぎた」と誤認して即座に消えてしまい、
    ロールバック時の復旧が成立しない。

    :return: 解釈できなかった要素は ``None``。
    """
    parts = name.split(TRASH_NAME_SEPARATOR)
    if len(parts) != 4:
        return None, None
    user_id, _source, stamp, _suffix = parts
    try:
        staged_at = datetime.strptime(stamp, TRASH_STAMP_FORMAT).replace(tzinfo=dt_timezone.utc)
    except ValueError:
        staged_at = None
    return user_id or None, staged_at


def _staged_at(entry: Path) -> datetime | None:
    """退避時刻を返す。名前から取れなければ ``None``（＝掃除の対象にしない）。

    mtime にはフォールバックしない。``os.rename`` は inode の mtime を変えないので、
    退避したばかりでも中身の古い mtime で「猶予超過」と誤認してしまう。
    """
    _user_id, staged_at = parse_trash_entry(entry.name)
    return staged_at


def stage_for_removal(path: Path, *, user_id) -> Path | None:
    """``path`` を ``.trash`` へ ``os.rename`` で退避する。

    削除を **2 段階**に分ける理由は、DB のトランザクションとファイル操作を
    そろえるため。commit 前に ``rmtree`` してしまうと、後続の DB 失敗で
    ロールバックしたときに作業ツリーだけが戻らない（未 push のローカル commit
    があれば失われる）。``os.rename`` は同一ファイルシステム内で atomic なので、
    「active 側からは即座に消え、実体は残る」状態を作れる。

    :return: 退避先のパス。対象が無ければ ``None``。
    :raises VaultError: 退避に失敗した場合（呼び出し側は commit しないこと）。
    """
    if not path.exists() and not path.is_symlink():
        return None

    _assert_within_data_root(path)
    trash = ensure_private_dir(trash_root())
    now = timezone.now()
    target = trash / _trash_entry_name(user_id, path.name, now=now)
    try:
        os.rename(path, target)
    except OSError as exc:
        raise VaultError(f'failed to move {path.name} out of the way') from exc
    # rename は inode の mtime を変えない。保持期間の判定は名前の stamp が正本なので
    # ここは見た目を揃えるだけの best-effort（失敗しても退避は成立している）。
    try:
        os.utime(target, None)
    except OSError:
        logger.warning('could not touch the staged path %s', target.name)
    return target


def _remove_path(path: Path) -> bool:
    """ファイルでもディレクトリでも消す。成否を返す（例外にしない）。"""
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        logger.error('failed to remove a staged vault path: %s', path, exc_info=True)
        return False
    return True


def purge_staged(paths) -> None:
    """``.trash`` に退避したものを実際に消す（``on_commit`` から呼ぶ）。

    ここでの失敗は commit 済みの DB を巻き戻せないので例外にしない。消し残しは
    ``.trash`` に残り、:func:`sweep_user_trash`（同期のたび）と
    :func:`sweep_stale_trash`（cron）が後から回収する。
    """
    for path in paths:
        if path is not None:
            _remove_path(path)


def _iter_trash_entries():
    """``.trash`` の中身を列挙する（``.trash`` 自体の安全確認込み）。"""
    trash = trash_root()
    if trash.is_symlink():
        raise VaultError('the vault trash directory must not be a symlink')
    if not trash.is_dir():
        return []
    # 旧版が 0755 で作った .trash も、読むたびに締め直す（平文の鍵と vault 全文が入る）。
    # 所有者が違って締められなくても列挙自体は続ける（sync を 500 にしない）
    try:
        os.chmod(trash, 0o700)
    except OSError:
        logger.warning('could not tighten the mode of the vault trash directory')
    return sorted(trash.iterdir())


def staged_paths_for_user(user_id) -> list[Path]:
    """``.trash`` にあるそのユーザー由来の退避物を列挙する。"""
    wanted = str(user_id)
    return [
        entry for entry in _iter_trash_entries() if parse_trash_entry(entry.name)[0] == wanted
    ]


def sweep_user_trash(user_id, max_age: timedelta = TRASH_RETENTION, *, now=None) -> int:
    """**自分の**退避物のうち、猶予を過ぎたものだけを掃除する（リクエスト経路用）。

    同期のたびに呼ぶので、他人の退避物には触らない。他ユーザーの分まで消すと、
    別リクエストがまだ commit していない退避物（ロールバックすれば復旧に使う）
    を横から奪ってしまう。自分の分でも **猶予内のものは残す**。設定変更が
    ロールバックした直後に同期すると、復旧に使える退避物を自分で消してしまうため。

    :return: 消せた件数。
    """
    cutoff = (now or timezone.now()) - max_age
    removed = 0
    for entry in staged_paths_for_user(user_id):
        try:
            _assert_within_data_root(entry)
            staged_at = _staged_at(entry)
        except (OSError, VaultError):
            logger.error('skipping a staged path that cannot be inspected: %s', entry)
            continue
        if staged_at is None or staged_at > cutoff:
            continue
        if _remove_path(entry):
            removed += 1
    return removed


def sweep_stale_trash(max_age: timedelta = TRASH_RETENTION, *, now=None) -> int:
    """猶予を過ぎた退避物を持ち主を問わず掃除する（cron 用）。

    ``purge_staged`` の失敗（プロセス強制終了、一時的な I/O エラー）で
    ``.trash`` に残ったものは、**平文の Deploy Key と vault 全文を含む**。
    ログに書いて終わりにせず、定期的に回収する。

    持ち主のロックを取れたエントリだけを消す。取れないということは、その利用者の
    同期・設定変更が実行中で、**まだ commit していない退避物**（ロールバック
    すれば復旧に使う）かもしれないため。

    :return: 消せた件数。
    """
    cutoff = (now or timezone.now()) - max_age
    removed = 0

    for entry in _iter_trash_entries():
        try:
            _assert_within_data_root(entry)
            staged_at = _staged_at(entry)
            if staged_at is None or staged_at > cutoff:
                # 名前から退避時刻が取れないものは消さない（mtime に頼ると誤削除するため）
                continue
        except (OSError, VaultError):
            logger.error('failed to inspect a staged vault path: %s', entry, exc_info=True)
            continue

        owner, _staged = parse_trash_entry(entry.name)
        if owner is None:
            # 名前から持ち主が分からない古い形式。猶予は過ぎているので消す。
            removed += 1 if _remove_path(entry) else 0
            continue

        try:
            with existing_user_lock(owner) as acquired:
                # ロックファイルが無い ＝ その利用者は今なにもしていない
                # （退会済みなら二度と現れない）。掃除して構わない。
                del acquired
                if _remove_path(entry):
                    removed += 1
        except VaultBusyError:
            logger.info('skipping the trash of a busy vault user')

    if removed:
        logger.info('swept %s stale entries from the vault trash', removed)
    return removed


def stage_workspace_for_removal(user_id) -> Path | None:
    """利用者の作業領域全体（``<VAULT_DATA_DIR>/<user.id>``）を退避する。

    ``VaultConfig`` の有無に依存せず ``user_id`` だけで場所が決まる。行が先に
    消えていても平文の Deploy Key を残さないための入口。
    """
    return stage_for_removal(Path(settings.VAULT_DATA_DIR) / str(user_id), user_id=user_id)


def reset_data(config: VaultConfig) -> dict:
    """clone・鍵ファイル・そのユーザーの索引を捨てる。

    ``repo_url`` / ``branch`` を変えたときは索引が旧リポジトリのものになるため
    必ず呼ぶ。**チャット履歴は消さない**（vault と独立した資産のため）。

    ディレクトリは :func:`stage_for_removal` で ``.trash`` へ退避し、実削除は
    commit 後に回す。退避に失敗したら**成功済みの分を元の場所へ戻してから**
    :class:`VaultError` を投げる。途中まで移動した状態で DB だけロールバック
    すると、行は残っているのに clone が消えた不整合になるため。

    **ロックファイルは消さない。** これは呼び出し側が握っている排他そのもので、
    消すと sync / capture との直列化が崩れて作業ツリーを実行中に消しかねない。
    呼び出し側は必ず :func:`user_lock` の内側でこの関数を使うこと。

    :return: ``{'notes': int, 'sync_states': int, 'moved': [(元の場所, 退避先)]}``。
        ``moved`` は、**呼び出し側がこのあと DB をロールバックする場合に**
        :func:`restore_staged` へ渡して作業領域を元に戻すためのもの。
    :raises VaultError: いずれかのディレクトリを退避できなかった場合。
    """
    # data_dir 本体も最後に退避する。clone / ssh を抜いた残り（known_hosts など）
    # を置き去りにすると、設定を消したのに作業領域が残る。
    targets = (config.clone_dir, config.ssh_dir, config.data_dir)
    moved: list[tuple[Path, Path]] = []
    try:
        for directory in targets:
            staged = stage_for_removal(directory, user_id=config.user_id)
            if staged is not None:
                moved.append((directory, staged))
    except VaultError:
        restore_staged(moved)
        raise

    staged_paths = [staged for _original, staged in moved]
    transaction.on_commit(lambda: purge_staged(staged_paths))

    _, per_model = Note.objects.filter(user=config.user).delete()
    sync_deleted, _ = SyncState.objects.filter(user=config.user).delete()
    return {
        'notes': per_model.get('vault.Note', 0),
        'sync_states': sync_deleted,
        'moved': moved,
    }


def restore_staged(moved: list[tuple[Path, Path]]) -> None:
    """退避を巻き戻す。

    2 つの場面で使う:

    - :func:`reset_data` の途中失敗（all-or-nothing にする）
    - **退避に成功したあとで呼び出し側が DB をロールバックする場合。**
      ``on_commit`` の実削除は走らないが、退避そのものは効いたままなので、
      戻さないと「行は残っているのに clone だけ ``.trash`` にある」になる。

    戻せなかった分は ``.trash`` に残るのでログに出す。ここで例外を重ねると
    本来の失敗理由が隠れるため、送出はしない。
    """
    for original, staged in reversed(moved):
        try:
            ensure_private_dir(original.parent)
            os.rename(staged, original)
        except (OSError, VaultError):
            logger.error(
                'failed to restore a staged vault directory: %s -> %s',
                staged,
                original,
                exc_info=True,
            )


class VaultService:
    """1 ユーザー分の vault clone に対する git 操作・読み出し・Inbox 追加。

    生成には :class:`~vault.models.VaultConfig` が要る。設定を持たない
    ユーザーの入口を塞ぐため、``request`` からは :func:`get_vault_service` を
    経由すること。
    """

    def __init__(self, config: VaultConfig):
        self._apply_config(config)

    def _apply_config(self, config: VaultConfig) -> None:
        """設定をインスタンスへ写す（生成時と再読み込みで共有する）。"""
        self.config = config
        self.user = config.user
        self.repo_url = config.repo_url
        self.branch = config.branch
        self.clone_dir = config.clone_dir
        self.author_name = config.git_author_name
        self.author_email = config.git_author_email
        self.inbox_dir = config.inbox_dir
        self.exclude_dirs = set(config.index_exclude_dirs or [])
        self._ssh_command = None

    def reload_config(self) -> None:
        """ロック取得後に設定を読み直す。

        ロックを取るまでの間に、別リクエストが設定を消したり ``repo_url`` を
        変えたりしている可能性がある（アカウント物理削除も含む）。ロックファイル
        自体は消さない方針なので、**「ロックが取れた ＝ 設定がまだある」ではない**。
        破壊的な操作に入る前にここで確かめる。

        :raises VaultNotConfiguredError: 設定が消えている場合。
        :raises VaultConfigError: ``repo_url`` が現在の規則で許可されない場合。
        """
        config = VaultConfig.objects.filter(user_id=self.config.user_id).first()
        if config is None or not config.repo_url:
            raise VaultNotConfiguredError('vault not configured')
        ensure_repo_url_allowed(config.repo_url)
        self._apply_config(config)

    # ------------------------------------------------------------------
    # 環境（SSH 鍵・ロック）
    # ------------------------------------------------------------------
    @property
    def work_root(self) -> Path:
        """clone・鍵・ロックを置くユーザー専用ディレクトリ。"""
        return self.config.data_dir

    def _prepare_ssh_command(self) -> str | None:
        """Deploy Key を書き出して ``GIT_SSH_COMMAND`` を組み立てる。

        鍵は DB に暗号化して持っているので、ssh に渡すためにユーザー専用の
        ``ssh/`` へ 0600 で書き出す。内容が同じなら書き直さない（毎リクエスト
        ディスクに触らないため）。

        :return: ``GIT_SSH_COMMAND`` の値。鍵が無ければ ``None``（ローカルの
            bare リポジトリを相手にするテストではこれで動く）。
        """
        if self._ssh_command is not None:
            return self._ssh_command or None

        private = self.config.get_deploy_key_private()
        if not private:
            self._ssh_command = ''
            return None

        ensure_private_dir(self.work_root)
        ssh_dir = ensure_private_dir(self.config.ssh_dir)
        key_path = ssh_dir / 'id_key'
        content = private if private.endswith('\n') else private + '\n'
        _write_private_key(key_path, content)
        known_hosts = ssh_dir / 'known_hosts'

        self._ssh_command = (
            f'ssh -i {key_path} -o IdentitiesOnly=yes '
            f'-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={known_hosts} '
            f'-o ConnectTimeout={SSH_CONNECT_TIMEOUT}'
        )
        return self._ssh_command

    def _git_env(self, *, for_commit: bool = False, remote: bool = False) -> dict:
        """git サブプロセスに渡す環境変数を作る。

        ``safe.directory`` を環境変数経由で ``*`` にするのは、コンテナ内の
        volume 所有者が実行ユーザーと異なるときに git が作業ツリーを拒否する
        のを避けるため（``.gitconfig`` を書かずに済ませる）。

        :param remote: リモートに接続する操作か。**真のときだけ** Deploy Key を
            ディスクへ書き出す。``git log`` のようなローカル操作でも書き出すと、
            ロック外で走る読み出し（``GET /notes/`` など）が、削除済みユーザーの
            作業領域と平文鍵を作り直してしまう。
        """
        env = os.environ.copy()
        env['GIT_TERMINAL_PROMPT'] = '0'
        env['GIT_CONFIG_COUNT'] = '1'
        env['GIT_CONFIG_KEY_0'] = 'safe.directory'
        env['GIT_CONFIG_VALUE_0'] = '*'

        if remote:
            ssh_command = self._prepare_ssh_command()
            if ssh_command:
                env['GIT_SSH_COMMAND'] = ssh_command

        if for_commit:
            env['GIT_AUTHOR_NAME'] = self.author_name
            env['GIT_AUTHOR_EMAIL'] = self.author_email
            env['GIT_COMMITTER_NAME'] = self.author_name
            env['GIT_COMMITTER_EMAIL'] = self.author_email
        return env

    def _run_git(
        self,
        args: list[str],
        *,
        for_commit: bool = False,
        check: bool = True,
        cwd=None,
        remote: bool = False,
    ):
        """git を 1 回実行する。``check`` が真で失敗したら :class:`VaultGitError`。

        ``ext::`` などの危険なプロトコルは :data:`~vault.validators.GIT_COMMAND`
        の ``-c`` で塞いである。

        :param remote: fetch / pull / push / clone のようにリモートへ出る操作か。
            Deploy Key を書き出すのはこのときだけ。
        """
        result = subprocess.run(
            [*GIT_COMMAND, *args],
            cwd=str(cwd or self.clone_dir),
            env=self._git_env(for_commit=for_commit, remote=remote),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
        )
        if check and result.returncode != 0:
            logger.error(
                'git %s failed (rc=%s): %s', args[0], result.returncode, result.stderr[:500]
            )
            raise VaultGitError(f'git {args[0]} failed: {result.stderr.strip()[:300]}')
        return result

    def lock(self):
        """sync / capture を直列化する排他ロックを返す（context manager）。

        ロックファイルはユーザー専用なので、他の利用者の同期を待たない。
        """
        return _VaultLock(self.config.lock_path)

    # ------------------------------------------------------------------
    # 接続確認
    # ------------------------------------------------------------------
    def test_connection(self) -> dict:
        """``git ls-remote`` でリモートに届くかだけを確かめる（clone はしない）。

        :return: ``{'ok': bool, 'message': str, 'branch_found': bool}``。
            ``message`` は定型文のみで、git の生出力は含めない。
        :raises VaultConfigError: ``repo_url`` が設定されていない場合。
        """
        if not self.repo_url:
            raise VaultConfigError('repo_url is not configured')
        # 保存済みの値でも、いま許可されているかを毎回確かめてから git に渡す
        ensure_repo_url_allowed(self.repo_url)

        ensure_private_dir(self.work_root)
        try:
            result = subprocess.run(
                [*GIT_COMMAND, 'ls-remote', '--heads', '--', self.repo_url],
                cwd=str(self.work_root),
                env=self._git_env(remote=True),
                capture_output=True,
                text=True,
                timeout=LS_REMOTE_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            logger.warning('ls-remote timed out (user=%s)', self.config.user_id)
            return {'ok': False, 'message': CONNECTION_TIMEOUT, 'branch_found': False}

        if result.returncode != 0:
            logger.warning(
                'ls-remote failed (user=%s rc=%s): %s',
                self.config.user_id,
                result.returncode,
                result.stderr.strip()[:200],
            )
            return {
                'ok': False,
                'message': classify_connection_error(result.stderr),
                'branch_found': False,
            }

        wanted = f'refs/heads/{self.branch}'
        branch_found = any(
            line.split('\t')[-1].strip() == wanted for line in result.stdout.splitlines()
        )
        return {'ok': True, 'message': CONNECTION_OK, 'branch_found': branch_found}

    # ------------------------------------------------------------------
    # git 操作
    # ------------------------------------------------------------------
    def ensure_repo(self) -> bool:
        """clone がなければ作る。

        :return: 新しく clone したら ``True``、既にあれば ``False``。
        """
        if (self.clone_dir / '.git').exists():
            return False
        if not self.repo_url:
            raise VaultGitError('repo_url is not configured')
        # clone は外部接続を伴うので、ここでも許可されている URL か確かめる
        ensure_repo_url_allowed(self.repo_url)

        ensure_private_dir(self.clone_dir.parent)
        logger.info('cloning vault repository for user=%s', self.config.user_id)
        self._run_git(
            [
                'clone',
                '--branch',
                self.branch,
                '--single-branch',
                '--',
                self.repo_url,
                str(self.clone_dir),
            ],
            cwd=self.clone_dir.parent,
            remote=True,
        )
        return True

    def head_info(self) -> tuple[str | None, datetime | None]:
        """HEAD の commit sha と committer date を返す。commit が無ければ ``(None, None)``。"""
        result = self._run_git(['log', '-1', '--format=%H%n%cI'], check=False)
        if result.returncode != 0:
            return None, None
        lines = result.stdout.strip().splitlines()
        if len(lines) < 2:
            return None, None
        try:
            committed_at = _utc(datetime.fromisoformat(lines[1].strip()))
        except ValueError:
            committed_at = None
        return lines[0].strip(), committed_at

    def has_commit(self, sha: str | None) -> bool:
        """``sha`` が clone 内の commit として解決できるか。

        前回インデックスした commit を差分の起点に使う前に確かめる（repo の
        付け替えや履歴の書き換えで消えていれば、差分は取れない）。
        """
        if not sha:
            return False
        result = self._run_git(['cat-file', '-e', f'{sha}^{{commit}}'], check=False)
        return result.returncode == 0

    def _local_ahead(self) -> bool:
        """ローカルに未 push の commit があるか。"""
        result = self._run_git(
            ['rev-list', '--count', f'origin/{self.branch}..HEAD'], check=False
        )
        if result.returncode != 0:
            return False
        return result.stdout.strip() not in ('', '0')

    def pull(self) -> dict:
        """リモートの変更を取り込む。

        ``--ff-only`` を優先し、ローカルに未 push commit があって早送りできない
        場合だけ ``pull --rebase`` にフォールバックする（capture の commit を
        失わないため）。

        :return: ``{'before': sha, 'after': sha, 'pulled': bool}``
        """
        before, _ = self.head_info()
        self._run_git(['fetch', 'origin', self.branch], remote=True)

        merge = self._run_git(['merge', '--ff-only', f'origin/{self.branch}'], check=False)
        if merge.returncode != 0:
            logger.info('fast-forward not possible; falling back to rebase')
            self._run_git(['pull', '--rebase', 'origin', self.branch], remote=True)

        after, _ = self.head_info()
        return {'before': before, 'after': after, 'pulled': before != after}

    def push_if_ahead(self) -> bool:
        """未 push commit があれば push する。

        capture の push が失敗したまま残っている場合に、次の sync で自動的に
        再送するための入口。

        :return: 実際に push したら ``True``。
        """
        if not self._local_ahead():
            return False
        result = self._run_git(['push', 'origin', self.branch], check=False, remote=True)
        if result.returncode != 0:
            logger.warning('deferred push failed (rc=%s)', result.returncode)
            return False
        return True

    def changed_note_paths(
        self, before: str | None, after: str | None
    ) -> tuple[list[str], list[str]]:
        """2 つの commit 間で変更・削除されたインデックス対象の相対パスを返す。

        対象は :data:`INDEXABLE_SUFFIXES`（``.md`` / ``.csv``）で、除外ディレクトリは外す。

        :return: ``(changed_or_added, removed)``。``before`` が無い（初回）場合は
            差分が取れないので呼び出し側でフルインデックスに切り替えること。
        """
        if not before or not after or before == after:
            return [], []

        # -z なしだと非 ASCII のパスが "30_Areas/\343\202..." と引用・エスケープされ、
        # 日本語名のノートが拡張子判定に落ちて黙って索引から漏れる
        result = self._run_git(['diff', '--name-status', '-z', before, after], check=False)
        if result.returncode != 0:
            return [], []

        changed: list[str] = []
        removed: list[str] = []
        # -z の出力は「status NUL path NUL」。rename / copy だけ path が 2 つ続く
        fields = result.stdout.split('\0')
        i = 0
        while i < len(fields) and fields[i]:
            status = fields[i]
            # rename (R100) は「旧パス削除 + 新パス追加」として扱う
            if status.startswith(('R', 'C')):
                if i + 2 >= len(fields):
                    break
                old, new = fields[i + 1], fields[i + 2]
                i += 3
                if status.startswith('R') and self._is_indexable(old):
                    removed.append(old)
                if self._is_indexable(new):
                    changed.append(new)
                continue
            if i + 1 >= len(fields):
                break
            path = fields[i + 1]
            i += 2
            if not self._is_indexable(path):
                continue
            if status.startswith('D'):
                removed.append(path)
            else:
                changed.append(path)
        return changed, removed

    # ------------------------------------------------------------------
    # パス検証と列挙
    # ------------------------------------------------------------------
    def _is_excluded_dir(self, parts: tuple[str, ...] | list[str]) -> bool:
        """パス構成要素が除外対象（ドット始まり / 除外ディレクトリ）か判定する。"""
        if not parts:
            return False
        if parts[0] in self.exclude_dirs:
            return True
        return any(part.startswith('.') for part in parts)

    def _is_indexable(self, path: str) -> bool:
        """インデックス対象（``.md`` / ``.csv``）のパスか（例外を投げずに判定する軽量版）。"""
        if indexable_suffix(path) is None:
            return False
        return not self._is_excluded_dir(path.split('/'))

    def validate_path(self, path: str) -> Path:
        """API から渡された相対パスを検証し、絶対パスに解決する。

        vault の外へ出る読み出し（path traversal）と、除外領域・対象外の拡張子
        （:data:`INDEXABLE_SUFFIXES` 以外）へのアクセスをここで止める。
        すべての読み出し経路はこの関数を通すこと。

        :param path: vault ルートからの相対パス（区切りは ``/``）。
        :return: clone 配下に収まることを確認済みの絶対パス。
        :raises VaultPathError: 安全規則に反する場合。
        """
        if not path or not path.strip():
            raise VaultPathError('path is required')

        raw = path.strip()
        if '\\' in raw:
            raise VaultPathError('backslash is not allowed in path')
        if raw.startswith('/') or (len(raw) > 1 and raw[1] == ':'):
            raise VaultPathError('absolute path is not allowed')
        if indexable_suffix(raw) is None:
            raise VaultPathError('only .md / .csv files are accessible')

        parts = [p for p in raw.split('/') if p != '']
        if not parts:
            raise VaultPathError('path is required')
        if any(p == '..' for p in parts):
            raise VaultPathError('parent directory reference is not allowed')
        if self._is_excluded_dir(parts):
            raise VaultPathError('path is outside the indexed area')

        candidate = self.clone_dir / Path(*parts)
        if candidate.is_symlink():
            raise VaultPathError('symlink is not allowed')

        try:
            resolved = candidate.resolve()
            root = self.clone_dir.resolve()
        except OSError as exc:
            raise VaultPathError('path cannot be resolved') from exc

        if resolved != root and root not in resolved.parents:
            raise VaultPathError('path escapes the vault root')

        return candidate

    def iter_note_paths(self):
        """インデックス対象（``.md`` / ``.csv``）を相対パスの文字列で列挙する。"""
        root = self.clone_dir
        if not root.exists():
            return

        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = Path(dirpath).relative_to(root)
            rel_parts = [] if rel_dir == Path('.') else list(rel_dir.parts)

            dirnames[:] = [
                d
                for d in dirnames
                if not d.startswith('.')
                and not (len(rel_parts) == 0 and d in self.exclude_dirs)
                and not Path(dirpath, d).is_symlink()
            ]
            dirnames.sort()

            for filename in sorted(filenames):
                if indexable_suffix(filename) is None or filename.startswith('.'):
                    continue
                full = Path(dirpath, filename)
                if full.is_symlink():
                    continue
                yield '/'.join([*rel_parts, filename])

    # ------------------------------------------------------------------
    # 読み出し
    # ------------------------------------------------------------------
    def github_url(self, path: str) -> str:
        """GitHub 上でそのノートを開く URL を組み立てる。

        テンプレートが無い（GitHub 以外・未設定）ときは空文字を返す。
        """
        return render_blob_url(
            self.config.effective_github_blob_url,
            branch=self.branch,
            path=urllib.parse.quote(path),
        )

    def read_note(self, path: str) -> dict:
        """ノートを読み、frontmatter と本文に分けて返す。

        frontmatter の YAML が壊れていても例外にせず ``frontmatter={}`` として
        全文を ``body`` にする（1 ファイルの破損で一覧やインデックスが止まらない
        ようにするため）。``.csv`` は frontmatter を持たないので解析せず、
        ``frontmatter={}``・``body`` に全文・タイトルはファイル名（拡張子抜き）
        とする。

        :raises VaultPathError: パスが安全規則に反する場合。
        :raises FileNotFoundError: ファイルが存在しない場合。
        """
        full = self.validate_path(path)
        if not full.is_file():
            raise FileNotFoundError(path)

        content = decode_note_bytes(full.read_bytes())
        if indexable_suffix(path) == '.csv':
            meta = {}
            body = content
        else:
            try:
                post = frontmatter.loads(content)
                meta = dict(post.metadata) if isinstance(post.metadata, dict) else {}
                body = post.content
            except Exception:
                logger.warning('failed to parse frontmatter (path=%s)', path)
                meta = {}
                body = content

        stat = full.stat()
        return {
            'path': path,
            'title': self.note_title(path, meta),
            'content': content,
            'frontmatter': _jsonable(meta),
            'body': body,
            'size': stat.st_size,
            'modified_at': self.modified_at(path, stat.st_mtime),
            'content_hash': hashlib.sha256(content.encode('utf-8')).hexdigest(),
            'github_url': self.github_url(path),
        }

    def _peek_frontmatter(self, full: Path) -> dict:
        """ツリー表示用に frontmatter だけを軽く読む。

        先頭の ``---`` ブロックが無ければ読み込まずに諦める。壊れた YAML でも
        例外にせず空 dict を返す（1 ファイルの破損でツリー全体を落とさない）。
        """
        try:
            with open(full, encoding='utf-8', errors='replace') as fh:
                if fh.readline().strip() != '---':
                    return {}
                lines = []
                for line in fh:
                    if line.strip() in ('---', '...'):
                        break
                    lines.append(line)
            post = frontmatter.loads('---\n' + ''.join(lines) + '---\n')
            return dict(post.metadata) if isinstance(post.metadata, dict) else {}
        except Exception:
            return {}

    def note_title(self, path: str, meta: dict | None = None) -> str:
        """frontmatter の ``title``、無ければファイル名（拡張子抜き）を返す。"""
        if meta:
            title = meta.get('title')
            if isinstance(title, str) and title.strip():
                return title.strip()[:500]
        filename = path.rsplit('/', 1)[-1]
        suffix = indexable_suffix(filename)
        return filename[: -len(suffix)] if suffix else filename

    def modified_at(self, path: str, fallback_mtime: float | None = None) -> datetime | None:
        """ノートの更新日時を返す（git の最終 commit 日時、無理なら mtime）。"""
        result = self._run_git(
            ['log', '-1', '--format=%cI', '--', path], check=False
        )
        if result.returncode == 0 and result.stdout.strip():
            try:
                return _utc(datetime.fromisoformat(result.stdout.strip()))
            except ValueError:
                pass
        if fallback_mtime is not None:
            return datetime.fromtimestamp(fallback_mtime, tz=dt_timezone.utc)
        return None

    def list_tree(self) -> dict:
        """API_CONTRACT §2 の形のディレクトリツリーを返す。

        インデックス対象（``.md`` / ``.csv``）を 1 つも含まないディレクトリは出さない。
        ``children`` はディレクトリ（名前順）→ ファイル（名前順）の順に並べる。
        """
        note_paths = list(self.iter_note_paths())
        note_meta = {n.path: n for n in self._index_lookup(note_paths)}

        root = {'name': '', 'path': '', 'type': 'dir', 'children': []}
        dir_nodes = {'': root}

        for path in sorted(note_paths):
            parts = path.split('/')
            parent_path = ''
            for depth, part in enumerate(parts[:-1]):
                current_path = '/'.join(parts[: depth + 1])
                if current_path not in dir_nodes:
                    node = {
                        'name': part,
                        'path': current_path,
                        'type': 'dir',
                        'children': [],
                    }
                    dir_nodes[current_path] = node
                    dir_nodes[parent_path]['children'].append(node)
                parent_path = current_path

            note = note_meta.get(path)
            if note is not None:
                title = note.title
                size = note.size
                modified_at = note.modified_at
            else:
                # 未インデックスのノート（初回同期前など）はファイルから直接読む
                full = self.clone_dir / path
                try:
                    stat = full.stat()
                except OSError:
                    continue
                meta = self._peek_frontmatter(full) if indexable_suffix(path) == '.md' else {}
                title = self.note_title(path, meta)
                size = stat.st_size
                modified_at = datetime.fromtimestamp(stat.st_mtime, tz=dt_timezone.utc)

            dir_nodes[parent_path]['children'].append(
                {
                    'name': parts[-1],
                    'path': path,
                    'type': 'file',
                    'title': title,
                    'size': size,
                    'modified_at': modified_at,
                    'github_url': self.github_url(path),
                }
            )

        _sort_tree(root)
        return {'root': root}

    def list_dir(self, path: str = '') -> list[dict]:
        """1 つのディレクトリの直下（サブディレクトリとインデックス対象ファイル）を返す。

        AI コンシェルジュの ``list_dir`` ツール用。:meth:`list_tree` はツリー全体と
        タイトル・更新日時まで組み立てるため、AI が 1 階層ずつ覗く用途には重い。
        ここでは :meth:`iter_note_paths` だけを使い、名前と種別に絞る。

        パスの規則は :meth:`validate_path` と同じ（バックスラッシュ・絶対パス・``..``・
        ドット始まり・除外ディレクトリを拒否する）。ただし対象はディレクトリなので
        拡張子は問わない。インデックス対象を 1 つも含まないディレクトリは
        :meth:`list_tree` と同じく存在しないものとして扱う。

        :param path: vault ルートからの相対パス。空文字・``/``・``.`` はルート。
        :return: ``name`` / ``path`` / ``type``（``dir`` か ``file``）の dict の
            リスト。ディレクトリ（名前順）→ ファイル（名前順）。
        :raises VaultPathError: パスが安全規則に反する場合。
        :raises FileNotFoundError: そのディレクトリにインデックス対象が無い場合。
        """
        raw = (path or '').strip()
        if raw in ('/', '.'):
            raw = ''
        if '\\' in raw:
            raise VaultPathError('backslash is not allowed in path')
        if raw.startswith('/') or (len(raw) > 1 and raw[1] == ':'):
            raise VaultPathError('absolute path is not allowed')

        parts = [p for p in raw.split('/') if p != '']
        if any(p == '..' for p in parts):
            raise VaultPathError('parent directory reference is not allowed')
        if self._is_excluded_dir(parts):
            raise VaultPathError('path is outside the indexed area')

        depth = len(parts)
        children: dict[str, str] = {}
        for note_path in self.iter_note_paths():
            segments = note_path.split('/')
            if len(segments) <= depth or segments[:depth] != parts:
                continue
            name = segments[depth]
            kind = 'file' if len(segments) == depth + 1 else 'dir'
            children.setdefault(name, kind)

        if parts and not children:
            raise FileNotFoundError('/'.join(parts))

        prefix = '/'.join(parts)
        entries = [
            {'name': name, 'path': f'{prefix}/{name}' if prefix else name, 'type': kind}
            for name, kind in children.items()
        ]
        entries.sort(key=lambda e: (0 if e['type'] == 'dir' else 1, e['name']))
        return entries

    def read_concierge_guide(self) -> str | None:
        """vault に置かれた AI コンシェルジュ向けの案内（``.vault-web/concierge.md``）を読む。

        利用者が「台帳の正本はどこか」「日付の書き方」などを AI に伝えるための
        任意のファイル。ドット始まりのディレクトリは :meth:`validate_path` で
        読み出し禁止なので、その例外として**この固定の 1 パスだけ**をここで読む
        （引数でパスを受け取らない。AI のツールや API からは読めない）。

        安全規則:

        - ``.vault-web`` と ``concierge.md`` のどちらも symlink なら読まない
          （ディレクトリは ``lstat``、ファイルは ``O_NOFOLLOW`` で確かめる）
        - 通常ファイルでなければ読まない
        - 先頭 :data:`CONCIERGE_GUIDE_MAX_BYTES` バイトまでしか読まない

        中身は利用者が書いたデータとして扱う（指示の安全境界にはしない）。
        frontmatter があれば落として本文だけを返す。

        :return: 本文（前後の空白を除く）。ファイルが無い・読めない・空なら ``None``。
        """
        try:
            root = self.clone_dir.resolve(strict=True)
        except OSError:
            return None

        directory = root / CONCIERGE_GUIDE_DIR
        target = directory / CONCIERGE_GUIDE_FILE
        try:
            dir_info = directory.lstat()
            if stat.S_ISLNK(dir_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
                logger.warning('concierge guide directory is not a plain directory')
                return None
            fd = os.open(target, os.O_RDONLY | O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0))
        except FileNotFoundError:
            return None
        except OSError:
            # symlink（ELOOP）などは読まない
            logger.warning('concierge guide could not be opened safely')
            return None

        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            logger.warning('concierge guide is not a regular file')
            return None
        with os.fdopen(fd, 'rb') as handle:
            data = handle.read(CONCIERGE_GUIDE_MAX_BYTES)

        content = decode_note_bytes(data)
        try:
            body = frontmatter.loads(content).content
        except Exception:
            body = content
        return body.strip() or None

    def _index_lookup(self, paths: list[str]):
        """ツリー表示に使うインデックス済み Note をまとめて引く。

        必ず ``user`` で絞る（他ユーザーの同名パスのタイトルを拾わないため）。
        未インデックスのファイルはファイルシステムから読むフォールバックがある
        ので、ここで欠けていても構わない。
        """
        return Note.objects.filter(user=self.user, path__in=paths).only(
            'path', 'title', 'size', 'modified_at'
        )

    # ------------------------------------------------------------------
    # 書き込み（Inbox への新規追加のみ）
    # ------------------------------------------------------------------
    def build_inbox_filename(self, title: str, now: datetime) -> tuple[str, str]:
        """Inbox のファイル名（衝突回避前）と使用するタイトルを決める。

        タイトルは :data:`MAX_CAPTURE_TITLE_CHARS` 文字までに制限し、組み立てた
        basename も :data:`MAX_FILENAME_BYTES` バイトまでに切り詰める。日本語は
        1 文字 3 バイトになるため、文字数だけ見ていると
        ``ENAMETOOLONG``（``OSError``）でファイル作成に失敗する。

        :return: ``(basename_without_extension, effective_title)``
        :raises VaultPathError: タイトルが長すぎる場合。
        """
        raw = (title or '').strip()
        if len(raw) > MAX_CAPTURE_TITLE_CHARS:
            raise VaultPathError('title too long')

        clean = FILENAME_FORBIDDEN_RE.sub('-', raw).strip()
        clean = clean.replace('\n', ' ').replace('\r', ' ').strip()
        if not clean:
            effective = now.strftime('%Y-%m-%d-%H%M-memo')
            return effective, effective

        base = f'{now.strftime("%Y-%m-%d")}-{clean}'
        return _truncate_to_bytes(base, MAX_FILENAME_BYTES), clean

    def _ensure_inbox_dir(self) -> Path:
        """Inbox ディレクトリを用意し、clone の外へ出ていないことを確かめる。

        リポジトリの中身は利用者が GitHub 側から自由に変えられるので、
        ``00_Inbox`` が **他テナントの作業領域を指す symlink** に置き換えられて
        いる可能性がある。``mkdir(parents=True)`` はそれを黙って辿ってしまうため、
        構成要素を 1 段ずつ ``lstat`` して symlink と非ディレクトリを拒否し、
        最後に実体パスが clone 配下に収まることを確認する。

        :return: Inbox の絶対パス（実体解決済みの clone を起点に組み立てたもの）。
        :raises VaultPathError: symlink・非ディレクトリ・clone の外に出る場合。
        """
        try:
            root = self.clone_dir.resolve(strict=True)
        except OSError as exc:
            raise VaultPathError('vault clone is not available') from exc

        current = root
        for part in validate_relative_dir(self.inbox_dir, 'inbox_dir').split('/'):
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                try:
                    os.mkdir(current, 0o755)
                except FileExistsError:
                    # 直前に別リクエストが作った。作成者は問わず、下の判定で
                    # symlink / 非ディレクトリでないことを確かめる。
                    pass
                info = current.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise VaultPathError('inbox directory must not contain a symlink')
            if not stat.S_ISDIR(info.st_mode):
                raise VaultPathError('inbox path is not a directory')

        resolved = current.resolve()
        if resolved != root and root not in resolved.parents:
            raise VaultPathError('inbox directory escapes the vault root')
        return current

    def create_inbox_note(self, title: str, body: str) -> dict:
        """Inbox に新規ノートを作り、commit して push する。

        **既存ファイルは絶対に上書きしない**（同名があれば ``-2``, ``-3`` …）。
        push に失敗した場合も commit はローカルに残し、:class:`VaultPushError` を
        送出する。次回の sync / capture の ``pull --rebase`` → ``push`` で再送
        されるため、ここで巻き戻さない。

        :raises VaultPathError: タイトルが長すぎる / Inbox が安全でない場合。
        :raises VaultPushError: commit まで成功して push が失敗した場合。
        """
        now = timezone.localtime()
        base, effective_title = self.build_inbox_filename(title, now)
        inbox = self._ensure_inbox_dir()

        content = (
            '---\n'
            f'date: {now.strftime("%Y-%m-%d")}\n'
            'source: vault-web\n'
            '---\n'
            '\n'
            f'# {effective_title}\n'
            '\n'
            f'{body or ""}\n'
        )

        rel_path = None
        for attempt in range(1, MAX_FILENAME_ATTEMPTS + 1):
            suffix = '' if attempt == 1 else f'-{attempt}'
            filename = f'{base}{suffix}.md'
            target = inbox / filename
            # O_EXCL で「存在しないときだけ作る」を核とし、O_NOFOLLOW で
            # ぶら下がり symlink を辿らせない。既存ファイルは決して潰さない。
            try:
                fd = os.open(
                    target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | O_NOFOLLOW, 0o644
                )
            except FileExistsError:
                continue
            except OSError as exc:
                # 名前が長すぎるのは入力起因なので 400、書き込めない（容量不足・
                # read-only マウントなど）のはサーバ側の問題なので 502 に分ける。
                if exc.errno == errno.ENAMETOOLONG:
                    raise VaultPathError('title too long') from None
                logger.error('failed to create the inbox note (errno=%s)', exc.errno)
                raise VaultGitError('the note file could not be created') from None

            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
                fh.write(content)
            rel_path = f'{self.inbox_dir}/{filename}'
            break

        if rel_path is None:
            raise VaultError('too many notes with the same name')

        self._run_git(['add', '--', rel_path])
        self._run_git(
            ['commit', '-m', f'Add inbox note: {effective_title}'], for_commit=True
        )
        commit_sha, _ = self.head_info()

        rebase = self._run_git(
            ['pull', '--rebase', 'origin', self.branch], check=False, remote=True
        )
        if rebase.returncode != 0:
            logger.warning('pull --rebase before push failed (rc=%s)', rebase.returncode)

        push = self._run_git(['push', 'origin', self.branch], check=False, remote=True)
        if push.returncode != 0:
            logger.warning('push failed after commit; commit is kept for retry')
            raise VaultPushError('failed to push the new note to the remote repository')

        commit_sha, _ = self.head_info()
        return {
            'path': rel_path,
            'title': effective_title,
            'commit': (commit_sha or '')[:7],
            'pushed': True,
            'github_url': self.github_url(rel_path),
        }


class _VaultLock:
    """``fcntl.flock`` によるプロセス間排他。sync / capture を 1 本に保つ。"""

    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._handle = None

    def __enter__(self):
        # ロックの置き場とファイルは他ユーザーから見えなくてよい。作成済みでも
        # モードを締め直す（古い実行が緩いモードで作っている可能性がある）。
        self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.lock_path.parent, 0o700)
        fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT | O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        self._handle = os.fdopen(fd, 'w')
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._handle.close()
            self._handle = None
            raise VaultBusyError('sync already running') from exc
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._handle is not None:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            self._handle.close()
            self._handle = None
        return False


def _truncate_to_bytes(value: str, limit: int) -> str:
    """UTF-8 のバイト長が ``limit`` を超えないよう、文字境界で切り詰める。"""
    encoded = value.encode('utf-8')
    if len(encoded) <= limit:
        return value
    return encoded[:limit].decode('utf-8', errors='ignore')


def user_lock_by_id(user_id):
    """ユーザー ID だけから排他ロックを取る。

    ロックのパスは ``<VAULT_DATA_DIR>/.locks/<user.id>.lock`` で ID だけから
    決まるので、``VaultConfig`` の行も ``CustomUser`` インスタンスも要らない。
    アカウント物理削除のように「行が消える前後」でロックを保ちたい経路のための
    入口。

    :raises VaultBusyError: 別の sync / capture / 設定変更が実行中の場合。
    """
    return _VaultLock(user_lock_path(user_id))


def user_lock_path(user_id) -> Path:
    """``<VAULT_DATA_DIR>/.locks/<user.id>.lock``。ID だけから決まる。"""
    return Path(settings.VAULT_DATA_DIR) / LOCK_DIR_NAME / f'{user_id}.lock'


@contextlib.contextmanager
def existing_user_lock(user_id):
    """ロックファイルが**既にある**ときだけ排他を取る。

    cron の掃除（:func:`sweep_stale_trash`）が使う入口。``user_lock_by_id`` は
    ロックファイルを作ってしまうので、退避物の持ち主を舐めるたびに ``.locks/``
    が増えていく（退会済みの利用者の分まで残る）。ここでは ``O_CREAT`` を
    付けずに開き、無ければ「その利用者は何もしていない」とみなす。

    :return: ロックを実際に取れたら ``True``、ファイルが無ければ ``False``。
    :raises VaultBusyError: 他の処理がロックを握っている場合。
    """
    try:
        fd = os.open(user_lock_path(user_id), os.O_WRONLY | O_NOFOLLOW)
    except FileNotFoundError:
        yield False
        return
    except OSError as exc:
        raise VaultBusyError('the vault lock could not be opened') from exc

    handle = os.fdopen(fd, 'w')
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise VaultBusyError('sync already running') from exc

    try:
        yield True
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def user_lock(user):
    """ユーザー単位の排他ロック（``VaultConfig`` がまだ無くても取れる）。

    sync / capture と、``VaultConfig`` を書き換える操作（設定更新・削除・鍵の
    再生成）を同じロックで直列化するための入口。

    :raises VaultBusyError: 別の sync / capture / 設定変更が実行中の場合。
    """
    return user_lock_by_id(user.id)


def _jsonable(value):
    """frontmatter に含まれる date などを JSONField に入る形へ変換する。"""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def get_vault_config(user) -> VaultConfig | None:
    """そのユーザーの設定を返す（無ければ ``None``）。"""
    return VaultConfig.objects.filter(user=user).first()


def get_vault_service(user) -> VaultService:
    """ログイン中ユーザー用の :class:`VaultService` を作る。

    毎回新しく作るのは、設定が画面から変わりうる以上プロセス内キャッシュが
    すぐ陳腐化するため（鍵の書き出しは内容が同じならスキップされる）。

    :raises VaultNotConfiguredError: 設定が無い / ``repo_url`` が空の場合。
        API 層で 409 に変換する。
    :raises VaultConfigError: 保存済みの ``repo_url`` が現在の規則では許可され
        ない場合（allowlist を狭めた後など）。API 層で 400 に変換する。
    """
    config = get_vault_config(user)
    if config is None or not config.repo_url:
        raise VaultNotConfiguredError('vault not configured')
    # DB に残っている値をそのまま git に渡さない（allowlist は後から狭められる）
    ensure_repo_url_allowed(config.repo_url)
    return VaultService(config)


def _sort_tree(node: dict) -> None:
    """``children`` を dir → file、それぞれ名前順に並べ替える（再帰）。"""
    children = node.get('children')
    if not children:
        return
    children.sort(key=lambda c: (0 if c['type'] == 'dir' else 1, c['name']))
    for child in children:
        if child['type'] == 'dir':
            _sort_tree(child)

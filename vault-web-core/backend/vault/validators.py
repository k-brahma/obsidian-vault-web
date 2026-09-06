"""``VaultConfig`` に入る値の検証と、GitHub URL テンプレートの導出。

設定は利用者が画面から入力するため、そのまま ``git`` の引数やファイルパスに
渡すと option 注入（``-oProxyCommand=…``）・別プロトコルへの誘導（``ext::``、
``file://``）・path traversal を許してしまう。**その境界をここ 1 箇所に置く**。

``models`` と ``services`` と ``api`` の 3 箇所から使うため、vault 内の他モジュール
には依存しない（循環 import を避ける）。テストで使うローカルの bare リポジトリは
ORM から直接 ``repo_url`` に入れるので、ここを通らないことを前提にしている。
"""

import ipaddress
import re
import subprocess
import tempfile

from django.conf import settings

#: ``git`` を呼ぶときの共通プレフィックス。
#:
#: ``protocol.ext.allow=never`` で ``ext::sh -c …`` による任意コマンド実行を塞ぎ、
#: ``protocol.file.allow=user`` は「利用者が明示した clone だけローカルパスを許す」
#: という git 既定の挙動を明示的に固定する（テストの bare リポジトリ用）。
GIT_COMMAND = ['git', '-c', 'protocol.ext.allow=never', '-c', 'protocol.file.allow=user']

#: ``git check-ref-format`` のタイムアウト（秒）。ローカル完結なので短くてよい。
CHECK_REF_TIMEOUT = 10

#: ``git@host:owner/repo(.git)`` 形式（scp ライク）。
#:
#: SSH ユーザーは ``git`` に固定し、ポート指定は許さない。任意のユーザー・ホスト・
#: ポートを通すと ``ls-remote`` / ``clone`` が内部ネットワークへの到達確認
#: （SSRF・ポート探索）に使えてしまうため。
SCP_LIKE_REPO_RE = re.compile(
    r'^git@(?P<host>[A-Za-z0-9.-]+):[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)+$'
)

#: ``ssh://git@host/owner/repo(.git)`` 形式（標準ポートのみ）。
SSH_URL_REPO_RE = re.compile(
    r'^ssh://git@(?P<host>[A-Za-z0-9.-]+)/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)+$'
)

#: GitHub のリポジトリ URL（SSH 2 形式と HTTPS）から owner / repo を取り出す。
GITHUB_REPO_RE = re.compile(
    r'^(?:git@github\.com:|ssh://git@github\.com(?::\d+)?/|https://github\.com/)'
    r'([^/]+)/([^/]+?)(?:\.git)?/?$'
)

#: 明示的に拒否するスキーム（理由を添えて 400 にするため個別に見る）。
FORBIDDEN_SCHEMES = ('ext::', 'file://', 'http://', 'https://', 'git://')

#: ``index_exclude_dirs`` の既定値。ここが `VaultConfig` の default の実体。
DEFAULT_INDEX_EXCLUDE_DIRS = ['scripts', 'tmp', 'logs', 'config', 'templates']

#: commit author の既定値。``@localhost`` はドメインにドットが無く
#: :func:`validate_git_author_email` を通らないため使わない。
DEFAULT_GIT_AUTHOR_NAME = 'vault-web'
DEFAULT_GIT_AUTHOR_EMAIL = 'vault-web@example.com'

#: 1 ユーザーが指定できる除外ディレクトリ数の上限（誤入力の歯止め）。
MAX_EXCLUDE_DIRS = 50

#: 各フィールドの長さ上限（モデルの max_length と揃える）。
MAX_REPO_URL_LENGTH = 500
MAX_BRANCH_LENGTH = 200
MAX_INBOX_DIR_LENGTH = 200
MAX_BLOB_URL_LENGTH = 500
MAX_AUTHOR_NAME_LENGTH = 100
MAX_AUTHOR_EMAIL_LENGTH = 254

#: commit author のメールアドレスの簡易形式。RFC 準拠ではなく、git の ident 行を
#: 壊さないことと明らかな誤入力を弾くことが目的。
GIT_AUTHOR_EMAIL_RE = re.compile(r'^[^@\s<>]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$')


class VaultConfigError(Exception):
    """``VaultConfig`` の値が受け入れられない。API 層で 400 に変換する。"""


def default_index_exclude_dirs() -> list[str]:
    """``index_exclude_dirs`` の default（migration に埋め込むため関数にする）。"""
    return list(DEFAULT_INDEX_EXCLUDE_DIRS)


def _reject_unsafe_characters(value: str, field: str) -> None:
    """先頭 ``-``・空白・制御文字を拒否する。

    先頭 ``-`` を通すと git の引数が option として解釈されうるため、
    パターン照合より前に落とす。
    """
    if value.startswith('-'):
        raise VaultConfigError(f'{field} must not start with "-"')
    if any(char.isspace() for char in value):
        raise VaultConfigError(f'{field} must not contain whitespace')
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise VaultConfigError(f'{field} must not contain control characters')


def allowed_git_hosts() -> set[str]:
    """clone を許可するホスト名の集合（小文字）。

    ``settings.VAULT_ALLOWED_GIT_HOSTS`` をそのまま使う。設定値なので
    テストから ``settings`` fixture で差し替えられる。
    """
    return {host.strip().lower() for host in settings.VAULT_ALLOWED_GIT_HOSTS if host.strip()}


def _is_ip_literal(host: str) -> bool:
    """ホスト部が IP アドレス表記か（IPv4 / IPv6 の両方）。"""
    try:
        ipaddress.ip_address(host.strip('[]'))
    except ValueError:
        return False
    return True


def validate_repo_url(url: str) -> str:
    """clone 元の URL を、既知のホスティングサービスへの SSH 接続に限定する。

    許すのは ``git@<allowed host>:owner/repo(.git)`` と
    ``ssh://git@<allowed host>/owner/repo(.git)`` の 2 形式だけ。制限が厳しいのは、
    この値がそのまま ``git ls-remote`` / ``git clone`` の接続先になるため:

    - ``ext::``・``file://``・``http(s)://``・ローカルパスは、任意コマンド実行や
      サーバ内ファイルの読み出しにつながる。
    - 任意のホスト・ポート・SSH ユーザーを通すと、``POST /config/test/`` や
      ``POST /sync/`` が**内部ネットワークへの到達確認（SSRF・ポート探索）**の
      道具になる。そのため SSH ユーザーは ``git`` のみ、ホストは
      :func:`allowed_git_hosts` の完全一致のみ、IP リテラルとポート指定は不可。

    :param url: 利用者が入力した文字列。
    :return: 前後の空白を落とした URL。
    :raises VaultConfigError: 形式・ホストが許可されていない場合。
    """
    raw = (url or '').strip()
    if not raw:
        raise VaultConfigError('repo_url is required')
    if len(raw) > MAX_REPO_URL_LENGTH:
        raise VaultConfigError('repo_url is too long')

    _reject_unsafe_characters(raw, 'repo_url')

    lowered = raw.lower()
    for scheme in FORBIDDEN_SCHEMES:
        if lowered.startswith(scheme):
            raise VaultConfigError(f'repo_url must be an SSH URL (got "{scheme}")')

    match = SCP_LIKE_REPO_RE.match(raw) or SSH_URL_REPO_RE.match(raw)
    if not match:
        raise VaultConfigError(
            'repo_url must look like git@host:owner/repo.git or '
            'ssh://git@host/owner/repo.git (ssh user must be "git", no port)'
        )

    if '..' in [segment for segment in re.split(r'[:/]', raw) if segment]:
        raise VaultConfigError('repo_url must not contain ".." segments')

    host = match.group('host').lower()
    if _is_ip_literal(host):
        raise VaultConfigError('repo_url must use a host name, not an IP address')

    allowed = allowed_git_hosts()
    if host not in allowed:
        raise VaultConfigError(
            f'repo_url host "{host}" is not allowed (allowed: {", ".join(sorted(allowed))})'
        )

    return raw


def _looks_like_local_path(value: str) -> bool:
    """テスト用のローカル bare リポジトリのパスか（絶対パスで scheme も ``@`` も無い）。"""
    if not value or '://' in value or '@' in value:
        return False
    return value.startswith('/')


def ensure_repo_url_allowed(url: str) -> str:
    """**保存済みの** ``repo_url`` を git に渡す直前に検証し直す。

    allowlist は後から狭められるし、DB を直接書き換えられることもある。保存時に
    通ったからといって使用時に安全とは限らないので、``git`` を起動する経路
    （:func:`~vault.services.get_vault_service`・``ensure_repo``・
    ``test_connection``）でもう一度通す。

    ``settings.VAULT_ALLOW_LOCAL_REPOS`` が真のときだけローカルパスを許す
    （``tmp_path`` の bare リポジトリを相手にするテスト専用の逃げ道）。

    :raises VaultConfigError: 現在の規則で許可されない場合。
    """
    raw = (url or '').strip()
    if settings.VAULT_ALLOW_LOCAL_REPOS and _looks_like_local_path(raw):
        return raw
    try:
        return validate_repo_url(raw)
    except VaultConfigError as exc:
        raise VaultConfigError(f'repo_url is no longer allowed: {exc}') from None


def validate_branch(name: str) -> str:
    """branch 名を ``git check-ref-format --branch`` で検証する。

    ``--branch`` は引数を option として読むため、先頭 ``-`` は subprocess に
    渡す前にここで落とす（``-x`` を渡すと git 側で不正な option になる）。

    :param name: 利用者が入力した branch 名。
    :return: 前後の空白を落とした branch 名。
    :raises VaultConfigError: git が受け付けない名前の場合。
    """
    raw = (name or '').strip()
    if not raw:
        raise VaultConfigError('branch is required')
    if len(raw) > MAX_BRANCH_LENGTH:
        raise VaultConfigError('branch is too long')

    _reject_unsafe_characters(raw, 'branch')

    try:
        result = subprocess.run(
            [*GIT_COMMAND, 'check-ref-format', '--branch', raw],
            # リポジトリの中で動かすと ``@{-1}`` のような reflog 参照が解決されて
            # しまう。リポジトリ外（一時ディレクトリ）で純粋な名前検査にする。
            cwd=tempfile.gettempdir(),
            capture_output=True,
            text=True,
            timeout=CHECK_REF_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise VaultConfigError('branch could not be validated') from exc

    if result.returncode != 0:
        raise VaultConfigError('branch is not a valid git branch name')
    return raw


def validate_relative_dir(value: str, field: str) -> str:
    """vault ルートからの相対ディレクトリ名を検証する。

    ``VaultService.validate_path`` と同じ規則（絶対パス・``..``・``\\``・ドット
    始まりを拒否）を、設定値の側でも先に適用する。

    :param value: ``00_Inbox`` のような相対パス。
    :return: 余分な区切りを落とした相対パス。
    :raises VaultConfigError: 安全規則に反する場合。
    """
    raw = (value or '').strip()
    if not raw:
        raise VaultConfigError(f'{field} is required')
    if len(raw) > MAX_INBOX_DIR_LENGTH:
        raise VaultConfigError(f'{field} is too long')
    if '\\' in raw:
        raise VaultConfigError(f'{field} must not contain a backslash')
    if raw.startswith('/') or (len(raw) > 1 and raw[1] == ':'):
        raise VaultConfigError(f'{field} must be a relative path')
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise VaultConfigError(f'{field} must not contain control characters')

    parts = [part for part in raw.split('/') if part]
    if not parts:
        raise VaultConfigError(f'{field} is required')
    for part in parts:
        if part == '..':
            raise VaultConfigError(f'{field} must not contain ".."')
        if part.startswith('.'):
            raise VaultConfigError(f'{field} must not contain dot-directories')
    return '/'.join(parts)


def validate_inbox_dir(value: str) -> str:
    """クイックメモの保存先ディレクトリを検証する。"""
    return validate_relative_dir(value, 'inbox_dir')


def validate_exclude_dirs(value) -> list[str]:
    """索引対象外にする vault 直下のディレクトリ名リストを検証する。

    ここに入るのは「vault ルート直下の 1 階層のディレクトリ名」だけで、
    ``a/b`` のようなパスは受け付けない（``VaultService`` の判定が先頭要素の
    完全一致で行われるため）。

    :raises VaultConfigError: リストでない / 名前が不正な場合。
    """
    if value is None:
        return default_index_exclude_dirs()
    if not isinstance(value, list):
        raise VaultConfigError('index_exclude_dirs must be a list of directory names')
    if len(value) > MAX_EXCLUDE_DIRS:
        raise VaultConfigError('index_exclude_dirs has too many entries')

    cleaned: list[str] = []
    for entry in value:
        if not isinstance(entry, str):
            raise VaultConfigError('index_exclude_dirs must be a list of directory names')
        name = entry.strip()
        if not name:
            continue
        if '/' in name or '\\' in name or name in ('.', '..'):
            raise VaultConfigError('index_exclude_dirs entries must be plain directory names')
        if name not in cleaned:
            cleaned.append(name)
    return cleaned


def validate_github_blob_url(value: str) -> str:
    """ノートを GitHub で開く URL テンプレートを検証する。

    空なら ``repo_url`` から導出する（= リンクを出さない場合もある）ため、
    空文字を許す。値がある場合は ``{path}`` を必ず含む https の URL に限る。

    ``{branch}`` / ``{path}`` 以外の波括弧は拒否する。テンプレートの展開は
    :func:`render_blob_url` の単純置換で行うが、``{oops}`` のような置換子を
    保存できてしまうと「どんな展開方式か」に応答が依存して壊れやすくなるため、
    入口で 1 種類に固定しておく。
    """
    raw = (value or '').strip()
    if not raw:
        return ''
    if len(raw) > MAX_BLOB_URL_LENGTH:
        raise VaultConfigError('github_blob_url is too long')

    _reject_unsafe_characters(raw, 'github_blob_url')

    if not raw.startswith('https://'):
        raise VaultConfigError('github_blob_url must start with https://')
    if '{path}' not in raw:
        raise VaultConfigError('github_blob_url must contain the {path} placeholder')

    leftover = raw.replace('{branch}', '').replace('{path}', '')
    if '{' in leftover or '}' in leftover:
        raise VaultConfigError(
            'github_blob_url may only use the {branch} and {path} placeholders'
        )
    return raw


def render_blob_url(template: str, *, branch: str, path: str) -> str:
    """blob URL テンプレートを展開する。

    ``str.format`` を使わないのは、利用者が保存した文字列に未知の置換子や裸の
    ``{`` が混ざると ``KeyError`` / ``IndexError`` で **そのユーザーの
    status・tree・notes・search・capture が丸ごと 500 になる**ため。
    単純置換なら壊れようがない。
    """
    if not template:
        return ''
    return template.replace('{branch}', branch).replace('{path}', path)


def validate_git_author_name(value: str) -> str:
    """commit author の表示名を検証する。

    ``GIT_AUTHOR_NAME`` として git に渡るので、改行や ``<`` ``>`` が入ると
    ident 行が壊れる（commit が作れない、あるいは別人の ident に見える）。
    """
    raw = (value or '').strip()
    if not raw:
        raise VaultConfigError('git_author_name is required')
    if len(raw) > MAX_AUTHOR_NAME_LENGTH:
        raise VaultConfigError('git_author_name is too long')
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise VaultConfigError('git_author_name must not contain control characters')
    if '<' in raw or '>' in raw:
        raise VaultConfigError('git_author_name must not contain "<" or ">"')
    return raw


def validate_git_author_email(value: str) -> str:
    """commit author のメールアドレスを検証する。

    厳密な RFC 準拠ではなく、git の ident 行を壊さないことと、明らかな誤入力を
    弾くことが目的（``a@b`` 形式・空白なし・``<`` ``>`` なし）。
    """
    raw = (value or '').strip()
    if not raw:
        raise VaultConfigError('git_author_email is required')
    if len(raw) > MAX_AUTHOR_EMAIL_LENGTH:
        raise VaultConfigError('git_author_email is too long')
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise VaultConfigError('git_author_email must not contain control characters')
    if any(char.isspace() for char in raw):
        raise VaultConfigError('git_author_email must not contain whitespace')
    if '<' in raw or '>' in raw:
        raise VaultConfigError('git_author_email must not contain "<" or ">"')
    if not GIT_AUTHOR_EMAIL_RE.match(raw):
        raise VaultConfigError('git_author_email is not a valid email address')
    return raw


def default_github_blob_url(repo_url: str) -> str:
    """``repo_url`` が GitHub のときだけ blob URL テンプレートを組み立てる。

    設定を二重に持たせないための導出。GitHub 以外（自前の gitolite など）は
    空文字を返し、その場合 frontend にはリンクを出さない。
    """
    match = GITHUB_REPO_RE.match((repo_url or '').strip())
    if not match:
        return ''
    owner, repo = match.groups()
    return f'https://github.com/{owner}/{repo}/blob/{{branch}}/{{path}}?plain=1'

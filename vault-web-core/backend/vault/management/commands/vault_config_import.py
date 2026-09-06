"""``.env`` + ``secrets/`` 時代の設定を ``VaultConfig`` へ移す管理コマンド。

シングルユーザー構成からマルチテナントへ移行するときに 1 回だけ使う。
既存の clone をそのままユーザー専用ディレクトリへ移せるので、
**1,000 件規模の再インデックスと再 embedding をやり直さずに済む**。

秘密鍵は暗号化して保存し、標準出力には決して出さない（出すのは fingerprint
と公開鍵だけ）。
"""

import shutil
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from vault.models import VaultConfig
from vault.services import ssh_fingerprint
from vault.validators import (
    DEFAULT_GIT_AUTHOR_EMAIL,
    DEFAULT_GIT_AUTHOR_NAME,
    VaultConfigError,
    validate_branch,
    validate_git_author_email,
    validate_git_author_name,
    validate_inbox_dir,
    validate_repo_url,
)


class Command(BaseCommand):
    help = '既存の .env / secrets 設定を、指定ユーザーの VaultConfig へ取り込む'

    def add_arguments(self, parser):
        parser.add_argument('--user', required=True, help='対象ユーザーのメールアドレス')
        parser.add_argument('--repo-url', required=True, help='clone 元（SSH 形式）')
        parser.add_argument('--branch', default='main')
        parser.add_argument('--author-name', default=DEFAULT_GIT_AUTHOR_NAME)
        parser.add_argument('--author-email', default=DEFAULT_GIT_AUTHOR_EMAIL)
        parser.add_argument('--inbox-dir', default='00_Inbox')
        parser.add_argument(
            '--deploy-key-file',
            default='',
            help='Deploy Key の秘密鍵ファイル（読み込んで暗号化保存する）',
        )
        parser.add_argument(
            '--adopt-clone',
            default='',
            help='既存の clone ディレクトリ。ユーザー専用の clone_dir へ移動する',
        )

    def handle(self, *args, **options):
        user = _get_user(options['user'])

        try:
            repo_url = validate_repo_url(options['repo_url'])
            branch = validate_branch(options['branch'])
            author_name = validate_git_author_name(options['author_name'])
            author_email = validate_git_author_email(options['author_email'])
            inbox_dir = validate_inbox_dir(options['inbox_dir'])
        except VaultConfigError as exc:
            raise CommandError(str(exc)) from exc

        config, _ = VaultConfig.objects.get_or_create(user=user)
        config.repo_url = repo_url
        config.branch = branch
        config.git_author_name = author_name
        config.git_author_email = author_email
        config.inbox_dir = inbox_dir

        if options['deploy_key_file']:
            private_pem, public_line, fingerprint = _read_deploy_key(
                Path(options['deploy_key_file']), user.email
            )
            config.set_deploy_key(private_pem, public_line, fingerprint)

        config.save()

        adopted = None
        if options['adopt_clone']:
            adopted = _adopt_clone(Path(options['adopt_clone']), config.clone_dir)

        self.stdout.write(f'user={user.email}')
        self.stdout.write(f'repo_url={config.repo_url}')
        self.stdout.write(f'branch={config.branch}')
        self.stdout.write(f'fingerprint={config.deploy_key_fingerprint or "(none)"}')
        self.stdout.write(f'clone_dir={config.clone_dir}')
        if adopted is not None:
            self.stdout.write(f'adopt_clone={adopted}')
        self.stdout.write(self.style.SUCCESS('vault config imported'))


def _get_user(email: str):
    """メールアドレスからユーザーを引く（無ければ :class:`CommandError`）。"""
    user_model = get_user_model()
    try:
        return user_model.objects.get(email=email)
    except user_model.DoesNotExist as exc:
        raise CommandError(f'user not found: {email}') from exc


def _read_deploy_key(path: Path, email: str) -> tuple[str, str, str]:
    """秘密鍵ファイルを読み、公開鍵と fingerprint を導出する。

    公開鍵は秘密鍵から作り直す（``.pub`` を別で渡さなくても済ませるため）。
    戻り値の秘密鍵は暗号化前の平文なので、**ログにも標準出力にも出さない**。

    :return: ``(private_pem, public_line, fingerprint)``
    """
    if not path.is_file():
        raise CommandError(f'deploy key file not found: {path}')

    data = path.read_bytes()
    try:
        key = serialization.load_ssh_private_key(data, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise CommandError('deploy key file is not a readable OpenSSH private key') from exc

    public_raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode('utf-8')

    private_pem = data.decode('utf-8')
    return private_pem, f'{public_raw} vault-web ({email})', ssh_fingerprint(public_raw)


def _adopt_clone(source: Path, destination: Path) -> str:
    """既存の clone をユーザー専用ディレクトリへ移す。

    移動できたか（あるいはなぜ移動しなかったか）を戻り値で説明する。既に
    ``destination`` があるときは触らない（**索引と対応する作業ツリーを
    誤って壊さないため**）。
    """
    if destination.exists():
        return 'skipped (destination already exists)'
    if not source.is_dir():
        return f'skipped (source not found: {source})'

    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(destination))
    return f'moved {source} -> {destination}'

"""指定ユーザーの vault をフルインデックスし直す管理コマンド。

初回セットアップと、差分同期がずれたときの整合性回復に使う。マルチテナント
なので対象ユーザーを ``--user`` で必ず明示させる（取り違えると他人の索引を
作り直してしまうため既定値は用意しない）。進捗は件数だけを出力する
（ノートのパスやタイトルを標準出力に大量に流さない）。
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from vault.indexer import full_reindex
from vault.models import SyncState
from vault.services import (
    VaultBusyError,
    VaultGitError,
    VaultNotConfiguredError,
    get_vault_service,
)


class Command(BaseCommand):
    help = '指定ユーザーの vault を clone / pull してフルインデックスを作り直す'

    def add_arguments(self, parser):
        parser.add_argument(
            '--user',
            required=True,
            help='対象ユーザーのメールアドレス',
        )
        parser.add_argument(
            '--no-embed',
            action='store_true',
            help='embedding を生成しない（OpenAI API を呼ばない）',
        )

    def handle(self, *args, **options):
        embed = not options['no_embed']
        user = _get_user(options['user'])

        try:
            service = get_vault_service(user)
        except VaultNotConfiguredError as exc:
            raise CommandError(
                f'vault is not configured for {user.email}; run vault_config_import first'
            ) from exc

        try:
            with service.lock():
                created = service.ensure_repo()
                self.stdout.write('cloned repository' if created else 'repository already present')

                pull_result = service.pull()
                self.stdout.write(
                    'pulled new commits' if pull_result['pulled'] else 'already up to date'
                )

                self.stdout.write(f'indexing (embed={"on" if embed else "off"}) ...')
                result = full_reindex(service, embed=embed)

                head_commit, head_committed_at = service.head_info()
                now = timezone.now()
                state = SyncState.load(user)
                state.head_commit = head_commit
                state.head_committed_at = head_committed_at
                state.last_synced_at = now
                state.last_indexed_at = now
                state.save()
        except VaultBusyError as exc:
            raise CommandError('another sync is already running') from exc
        except VaultGitError as exc:
            raise CommandError(f'git operation failed: {exc}') from exc

        self.stdout.write(
            self.style.SUCCESS(
                'indexed={indexed} skipped={skipped} removed={removed} '
                'embedded_chunks={embedded_chunks}'.format(**result)
            )
        )


def _get_user(email: str):
    """メールアドレスからユーザーを引く（無ければ :class:`CommandError`）。"""
    user_model = get_user_model()
    try:
        return user_model.objects.get(email=email)
    except user_model.DoesNotExist as exc:
        raise CommandError(f'user not found: {email}') from exc

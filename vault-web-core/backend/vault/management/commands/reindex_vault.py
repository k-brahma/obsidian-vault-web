"""vault 全体のフルインデックスを作り直す管理コマンド。

初回セットアップと、差分同期がずれたときの整合性回復に使う。進捗は件数だけを
出力する（ノートのパスやタイトルを標準出力に大量に流さない）。
"""

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from vault.indexer import full_reindex
from vault.models import SyncState
from vault.services import VaultBusyError, VaultGitError, get_vault_service


class Command(BaseCommand):
    help = 'vault を clone / pull してフルインデックスを作り直す'

    def add_arguments(self, parser):
        parser.add_argument(
            '--no-embed',
            action='store_true',
            help='embedding を生成しない（OpenAI API を呼ばない）',
        )

    def handle(self, *args, **options):
        embed = not options['no_embed']
        service = get_vault_service()

        try:
            with service.lock():
                created = service.ensure_repo()
                self.stdout.write('cloned repository' if created else 'repository already present')

                pull_result = service.pull()
                self.stdout.write(
                    'pulled new commits' if pull_result['pulled'] else 'already up to date'
                )

                self.stdout.write(f'indexing (embed={"on" if embed else "off"}) ...')
                result = full_reindex(embed=embed)

                head_commit, head_committed_at = service.head_info()
                now = timezone.now()
                state = SyncState.load()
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

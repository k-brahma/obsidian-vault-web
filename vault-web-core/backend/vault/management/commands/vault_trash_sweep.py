"""``<VAULT_DATA_DIR>/.trash`` に取り残された退避物を掃除する管理コマンド。

設定削除・アカウント削除では、作業領域をいったん ``.trash`` へ退避してから
commit 後に消す。プロセスが落ちたり I/O が一時的に失敗したりすると、そこに
**平文の Deploy Key と vault 全文**が残る。同期を回していれば
``sync_and_index`` が自分の分を回収するが、使われていないアカウントの分は
残り続けるため、cron から定期的に呼べる入口を用意する。

出力は件数だけ（どのユーザーの何が残っていたかは出さない）。
"""

from datetime import timedelta

from django.core.management.base import BaseCommand

from vault.services import TRASH_RETENTION, sweep_stale_trash


class Command(BaseCommand):
    help = 'vault の .trash に残った退避物のうち、猶予を過ぎたものを削除する'

    def add_arguments(self, parser):
        parser.add_argument(
            '--max-age-hours',
            type=float,
            default=TRASH_RETENTION.total_seconds() / 3600,
            help='この時間より古い退避物を削除する（既定 24 時間）',
        )

    def handle(self, *args, **options):
        removed = sweep_stale_trash(timedelta(hours=options['max_age_hours']))
        self.stdout.write(self.style.SUCCESS(f'removed={removed}'))

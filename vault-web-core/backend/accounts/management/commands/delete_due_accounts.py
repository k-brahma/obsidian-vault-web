"""猶予期間を過ぎた予約アカウントを物理削除する management command。

cron などから ``python manage.py delete_due_accounts`` で定期実行する想定。
削除ロジックは :mod:`accounts.account_deletion` に集約してあり、Celery タスク
``accounts.purge_due_accounts`` と同じ処理を呼ぶ。
"""

from django.core.management.base import BaseCommand

from accounts.account_deletion import perform_due_account_deletions


class Command(BaseCommand):
    help = '猶予期間を過ぎた削除予約アカウントを物理削除する'

    def handle(self, *args, **options):
        summary = perform_due_account_deletions()
        self.stdout.write(
            self.style.SUCCESS(
                'Account purge finished: '
                f'purged={summary["purged"]} '
                f'skipped={summary["skipped"]} '
                f'failed={summary["failed"]}'
            )
        )

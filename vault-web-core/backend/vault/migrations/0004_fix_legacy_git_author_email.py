"""旧既定値 ``vault-web@localhost`` を検証を通る値に置き換える。

``@localhost`` はドメインにドットが無く ``git_author_email`` の形式チェックを
通らない。frontend は ``GET /config/`` の値をそのままフォームに入れて ``PUT``
するので、旧既定値が残っている環境では**設定を触っていないのに保存が 400 に
なる**。旧既定値と完全一致する行だけを新しい既定値へ寄せる（利用者が意図して
入れた値には触らない）。
"""

from django.db import migrations

#: 置き換え対象の旧既定値。これ以外の値は触らない。
LEGACY_GIT_AUTHOR_EMAIL = 'vault-web@localhost'

#: 置き換え後の値。**アプリ側の定数を import しない**（migration は適用当時の
#: 値で固定されるべきで、後から既定値を変えても過去の移行結果は変わらない）。
NEW_GIT_AUTHOR_EMAIL = 'vault-web@example.com'


def forwards_replace_legacy_default(apps, schema_editor):
    """旧既定値のままの行を新しい既定値に更新する。"""
    apps.get_model('vault', 'VaultConfig').objects.filter(
        git_author_email=LEGACY_GIT_AUTHOR_EMAIL
    ).update(git_author_email=NEW_GIT_AUTHOR_EMAIL)


def backwards_noop(apps, schema_editor):
    """巻き戻しでは何もしない（旧既定値へ戻す意味が無い）。"""


class Migration(migrations.Migration):

    dependencies = [
        ('vault', '0003_git_author_email_default'),
    ]

    operations = [
        migrations.RunPython(forwards_replace_legacy_default, backwards_noop),
    ]

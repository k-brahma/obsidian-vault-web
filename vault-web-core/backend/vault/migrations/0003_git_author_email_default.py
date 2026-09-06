"""commit author の既定メールアドレスを検証を通る値にそろえる。

``vault-web@localhost`` はドメインにドットが無く、``git_author_email`` の
形式チェックを通らない。既定値のまま保存しようとすると 400 になっていた。
既存行の値は書き換えない（``PUT /config/`` 側で、検証を通らない既存値だけを
既定値へ置き換える）。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('vault', '0002_multitenant'),
    ]

    operations = [
        migrations.AlterField(
            model_name='vaultconfig',
            name='git_author_email',
            field=models.CharField(default='vault-web@example.com', max_length=254),
        ),
    ]

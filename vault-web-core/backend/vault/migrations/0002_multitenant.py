"""vault をマルチテナント化する。

``.env` に置いていた接続設定を :class:`~vault.models.VaultConfig` へ移し、
``Note`` と ``SyncState`` を利用者に紐づける。既存環境には embedding 済みの
索引が入っているため、**利用者が 1 人なら既存行をその人に引き継ぐ**
（再 embedding のやり直しを避ける）。持ち主を決められない場合だけ捨てる。
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import vault.validators
from vault.migration_helpers import assign_legacy_rows


def forwards_assign_owner(apps, schema_editor):
    """既存の ``Note`` / ``SyncState`` に持ち主を割り当てる。"""
    assign_legacy_rows(
        apps.get_model(settings.AUTH_USER_MODEL),
        apps.get_model('vault', 'Note'),
        apps.get_model('vault', 'SyncState'),
    )


def backwards_noop(apps, schema_editor):
    """巻き戻しでは何もしない（``user`` を nullable に戻すだけで足りる）。"""


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('vault', '0001_initial'),
    ]

    operations = [
        migrations.CreateModel(
            name='VaultConfig',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('repo_url', models.CharField(blank=True, default='', max_length=500)),
                ('branch', models.CharField(default='main', max_length=200)),
                ('git_author_name', models.CharField(default='vault-web', max_length=200)),
                ('git_author_email', models.CharField(default='vault-web@localhost', max_length=254)),
                ('inbox_dir', models.CharField(default='00_Inbox', max_length=200)),
                ('index_exclude_dirs', models.JSONField(blank=True, default=vault.validators.default_index_exclude_dirs)),
                ('github_blob_url', models.CharField(blank=True, default='', max_length=500)),
                ('deploy_key_private_encrypted', models.TextField(blank=True, default='')),
                ('deploy_key_public', models.TextField(blank=True, default='')),
                ('deploy_key_fingerprint', models.CharField(blank=True, default='', max_length=200)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('user', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='vault_config', to=settings.AUTH_USER_MODEL)),
            ],
        ),
        # path 単独の一意制約を外してから (user, path) に張り替える
        migrations.AlterField(
            model_name='note',
            name='path',
            field=models.CharField(max_length=500),
        ),
        migrations.AddField(
            model_name='note',
            name='user',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='notes', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='syncstate',
            name='user',
            field=models.OneToOneField(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='vault_sync_state', to=settings.AUTH_USER_MODEL),
        ),
        migrations.RunPython(forwards_assign_owner, backwards_noop),
        migrations.AlterField(
            model_name='note',
            name='user',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='notes', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AlterField(
            model_name='syncstate',
            name='user',
            field=models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='vault_sync_state', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddConstraint(
            model_name='note',
            constraint=models.UniqueConstraint(fields=('user', 'path'), name='vault_note_user_path'),
        ),
    ]

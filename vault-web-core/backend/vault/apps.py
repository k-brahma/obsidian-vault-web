from django.apps import AppConfig


class VaultConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'vault'

    def ready(self):
        """シグナルを登録する。

        `vault.signals` は ``VaultConfig`` モデルの削除に合わせて利用者の作業領域
        （clone と平文の Deploy Key）を消す。import しないと繋がらない。
        """
        # signal receiver の登録が目的の import（AppConfig.ready の定石）
        from . import signals  # noqa: F401, PLC0415

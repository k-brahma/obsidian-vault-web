"""``VaultConfig`` が消えるときに、その利用者の作業領域も消すシグナル。

`VaultConfig` はユーザー削除で cascade されるため、DB 行が消えたあとでは
「どのディレクトリが誰のものだったか」を辿る手段が無くなる。放置すると
``<VAULT_DATA_DIR>/<user.id>/ssh/id_key`` に **平文の Deploy Key 秘密鍵**が、
``repo/`` に vault の全文が volume 上へ残り続ける。

そこで行が消える直前（``pre_delete``）にディレクトリを消す。cascade も
``QuerySet.delete()`` もこのシグナルを通るので、``VaultConfig`` の消え方に
関わらず後始末が漏れない。
"""

import logging
import shutil

from django.db.models.signals import pre_delete
from django.dispatch import receiver

from .models import VaultConfig

logger = logging.getLogger('vault')


@receiver(pre_delete, sender=VaultConfig, dispatch_uid='vault_config_purge_data_dir')
def purge_vault_data_dir(sender, instance: VaultConfig, **kwargs):
    """設定の削除に合わせて clone・鍵・ロックを含む作業領域を消す。

    失敗しても削除処理そのものは止めない（DB 側の整合を優先し、消し残しは
    ログで拾う）。ノートのパスや本文はログに出さない。
    """
    data_dir = instance.data_dir
    shutil.rmtree(data_dir, ignore_errors=True)
    if data_dir.exists():
        logger.warning('vault data directory could not be removed (user=%s)', instance.user_id)

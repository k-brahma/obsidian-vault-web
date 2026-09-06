"""``VaultConfig`` が消えるときに、その利用者の作業領域も消すシグナル。

`VaultConfig` はユーザー削除で cascade されるため、DB 行が消えたあとでは
「どのディレクトリが誰のものだったか」を辿る手段が無くなる。放置すると
``<VAULT_DATA_DIR>/<user.id>/ssh/id_key`` に **平文の Deploy Key 秘密鍵**が、
``repo/`` に vault の全文が volume 上へ残り続ける。

``pre_delete`` では**パスを控えるだけ**にして、実際の ``rmtree`` は
:func:`django.db.transaction.on_commit` に回す。その場で消すと、外側の
transaction がロールバックしたときに「行は生きているのに clone と鍵だけ消えた」
状態になるため。ロックファイルは ``data_dir`` の外（``.locks/``）にあるので、
ここで巻き添えにはならない。
"""

import logging

from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from .models import VaultConfig
from .services import VaultError, purge_staged, stage_workspace_for_removal

logger = logging.getLogger('vault')


@receiver(pre_delete, sender=VaultConfig, dispatch_uid='vault_config_purge_data_dir')
def purge_vault_data_dir(sender, instance: VaultConfig, **kwargs):
    """設定の削除に合わせて作業領域を ``.trash`` へ退避し、commit 後に消す。

    退避（``os.rename``）は即座に効くので、この時点で active 側からは見えなく
    なる。実削除を ``on_commit`` に載せるのは、ロールバックされた削除で
    ファイルを失わないため（``.trash`` に残るので手で戻せる）。

    ここでの失敗は例外にしない。cascade 削除の後始末で例外を投げると、ユーザー
    削除そのものが巻き添えで失敗する。**アカウント物理削除の経路は
    :func:`accounts.account_deletion.purge_vault_workspace` が削除前に例外で
    止める**ので、消し残しが黙って見逃されることはない。
    """
    user_id = instance.user_id
    try:
        staged = stage_workspace_for_removal(user_id)
    except (VaultError, OSError):
        logger.error(
            'failed to stage the vault workspace for removal (user=%s)', user_id, exc_info=True
        )
        return

    if staged is not None:
        transaction.on_commit(lambda: purge_staged([staged]))

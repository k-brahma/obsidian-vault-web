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
import shutil
from pathlib import Path

from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from .models import VaultConfig

logger = logging.getLogger('vault')


def remove_data_dir(data_dir: Path, *, user_id) -> bool:
    """作業領域を消す。失敗しても例外にせず、消し残しをログに残す。

    cascade 削除の後始末で例外を投げると、既に commit された削除を巻き戻せず
    整合が取れなくなる。**アカウント物理削除の経路は
    :func:`accounts.account_deletion.purge_vault_workspace` が削除前に例外で
    止める**ので、消し残しが黙って見逃されることはない。

    :return: 消えていれば ``True``。
    """
    if not data_dir.exists():
        return True
    try:
        shutil.rmtree(data_dir)
    except OSError:
        logger.error(
            'failed to remove vault data directory (user=%s path=%s)',
            user_id,
            data_dir,
            exc_info=True,
        )
        return False
    return True


@receiver(pre_delete, sender=VaultConfig, dispatch_uid='vault_config_purge_data_dir')
def purge_vault_data_dir(sender, instance: VaultConfig, **kwargs):
    """設定の削除が **commit されたら** clone と鍵を消す。

    ``on_commit`` に載せるので、ロールバックされた削除ではファイルを消さない。
    """
    data_dir = instance.data_dir
    user_id = instance.user_id
    transaction.on_commit(lambda: remove_data_dir(data_dir, user_id=user_id))

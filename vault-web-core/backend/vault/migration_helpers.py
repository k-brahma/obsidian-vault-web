"""シングルユーザー時代の行をマルチテナントへ移す処理。

migration からしか呼ばないが、``RunPython`` の中身のままだと単体テストが
書けないため関数として切り出している。履歴モデル（``apps.get_model``）を
そのまま受け取れるよう、モデルクラスを引数で渡す形にしている。
"""


class AmbiguousVaultOwnerError(RuntimeError):
    """持ち主を決められない索引が残っており、移行を続けられない。"""


def assign_legacy_rows(user_model, note_model, sync_state_model) -> dict:
    """``user`` を持たない既存の ``Note`` / ``SyncState`` を移行する。

    利用者が 1 人だけの環境（シングルユーザー時代の構成）では、その 1 人に
    割り当てる。**索引には embedding 済みのチャンクが入っていて作り直しに
    時間がかかるので、黙って捨ててはいけない。** 持ち主を決められないときは
    例外で migration を止め、運用者に判断させる。

    :param user_model: ``AUTH_USER_MODEL`` の履歴モデル。
    :param note_model: ``vault.Note`` の履歴モデル。
    :param sync_state_model: ``vault.SyncState`` の履歴モデル。
    :return: ``{'user_id': int | None, 'notes': int, 'sync_states': int}``。
        引き継ぐ行が無ければ ``user_id`` は ``None`` で件数は 0。
    :raises AmbiguousVaultOwnerError: 孤児行があるのに利用者が 1 人でない場合。
    """
    orphan_notes = note_model.objects.filter(user__isnull=True)
    orphan_states = sync_state_model.objects.filter(user__isnull=True)

    if not orphan_notes.exists() and not orphan_states.exists():
        # 引き継ぐものが無い（新規構築・再実行）。利用者が何人でも問題ない。
        return {'user_id': None, 'notes': 0, 'sync_states': 0}

    users = list(user_model.objects.order_by('id')[:2])
    if len(users) != 1:
        raise AmbiguousVaultOwnerError(
            'vault の既存インデックスが残っていますが、利用者がちょうど 1 人では '
            f'ないため所有者を決められません (users={len(users)}). migration を '
            '中止しました。索引を引き継ぐなら利用者を 1 人にしてから、捨ててよいなら '
            'vault_note と vault_syncstate を空にしてから再実行してください。'
            '移行後の接続設定は "manage.py vault_config_import --user <email> ..." '
            'で取り込みます。'
        )

    owner = users[0]
    notes = orphan_notes.update(user=owner)
    # SyncState は移行後 OneToOne になるため、重複が残らないよう 1 行だけ残す
    keep = orphan_states.order_by('id').first()
    states = 0
    if keep is not None:
        orphan_states.exclude(pk=keep.pk).delete()
        keep.user = owner
        keep.save(update_fields=['user'])
        states = 1
    return {'user_id': owner.id, 'notes': notes, 'sync_states': states}

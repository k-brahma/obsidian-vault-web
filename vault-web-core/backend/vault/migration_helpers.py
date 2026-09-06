"""シングルユーザー時代の行をマルチテナントへ移す処理。

migration からしか呼ばないが、``RunPython`` の中身のままだと単体テストが
書けないため関数として切り出している。履歴モデル（``apps.get_model``）を
そのまま受け取れるよう、モデルクラスを引数で渡す形にしている。
"""


def assign_legacy_rows(user_model, note_model, sync_state_model) -> dict:
    """``user`` を持たない既存の ``Note`` / ``SyncState`` を移行する。

    利用者が 1 人だけの環境（このアプリの本番構成）ではその 1 人に割り当て、
    そうでなければ持ち主を決められないので削除する。**本番には embedding 済みの
    索引が入っているため、ユーザーが 1 人のケースで消してはいけない**
    （作り直しに時間がかかる）。

    :param user_model: ``AUTH_USER_MODEL`` の履歴モデル。
    :param note_model: ``vault.Note`` の履歴モデル。
    :param sync_state_model: ``vault.SyncState`` の履歴モデル。
    :return: ``{'user_id': int | None, 'notes': int, 'sync_states': int}``。
        ``user_id`` が ``None`` なら件数は削除された行数を意味する。
    """
    orphan_notes = note_model.objects.filter(user__isnull=True)
    orphan_states = sync_state_model.objects.filter(user__isnull=True)

    users = list(user_model.objects.order_by('id')[:2])
    if len(users) != 1:
        notes = orphan_notes.count()
        states = orphan_states.count()
        orphan_notes.delete()
        orphan_states.delete()
        return {'user_id': None, 'notes': notes, 'sync_states': states}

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

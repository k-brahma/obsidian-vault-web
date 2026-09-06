"""アカウント削除フローのドメインロジックを集約するモジュール。

このモジュールは API / management command / celery task の 3 経路から共通で呼ばれる。
責務境界は以下のとおり。

- 削除確認トークンの生成・保存（ハッシュのみ）・検証・無効化
- 削除予約の確定（``CustomUser`` の ``deletion_*`` フィールド更新）とキャンセル
- 猶予期間を過ぎたアカウントの物理削除（行ロック + 予約状態の再確認付き）
- 物理削除に伴うストレージファイルの削除と、vault 作業領域（clone・Deploy Key）の削除
- 監査ログ（:class:`AccountDeletionAuditLog`）の記録

仕様の正は ``docs/ACCOUNT_DELETION_SPEC.md``。即時物理削除はしない。
"""

import logging
import secrets
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

from django.conf import settings
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone

from vault.services import (
    VaultBusyError,
    VaultError,
    purge_staged,
    restore_staged,
    stage_workspace_for_removal,
    staged_paths_for_user,
    user_lock_by_id,
)

from .models import AccountDeletionAuditLog, AccountDeletionRequest, CustomUser

logger = logging.getLogger(__name__)

#: 削除予約から物理削除までの猶予期間
GRACE_PERIOD = timedelta(days=7)
#: 削除確認リンクの有効期限
TOKEN_TTL = timedelta(minutes=15)
#: 削除確認メールの再送を許可するまでの最小間隔
RESEND_INTERVAL = timedelta(minutes=5)


class AccountDeletionError(Exception):
    """削除フローの入力・状態が不正なときに送出する。API 層で 400 に変換する。"""


class DeletionResendTooSoon(AccountDeletionError):
    """再送制限中に削除確認メールを再要求したときに送出する。API 層で 429 に変換する。"""


class DeletionTokenWrongUser(AccountDeletionError):
    """削除確認トークンが現在のログインユーザー向けではない場合に送出する。"""


def hash_token(token: str) -> str:
    """確認トークンを DB 保存・照合用のハッシュへ変換する。"""
    return sha256(token.encode()).hexdigest()


def record_audit(user_id_text: str, event_type: str, detail: dict | None = None) -> None:
    """削除フローの監査ログを 1 件記録する。

    ``CustomUser`` への FK を持たないため、物理削除後でも記録・参照できる。
    生メールアドレスやトークンは ``detail`` に含めない。
    """
    AccountDeletionAuditLog.objects.create(
        user_id_text=user_id_text,
        event_type=event_type,
        detail=detail or {},
    )


def is_deletion_scheduled(user: CustomUser) -> bool:
    """ユーザーが削除予約状態かどうかを返す。"""
    return user.deletion_scheduled_for is not None


def is_account_purged(user_id) -> bool:
    """指定ユーザー ID の物理削除成功監査ログが存在するかを返す。"""
    return AccountDeletionAuditLog.objects.filter(
        user_id_text=str(user_id),
        event_type=AccountDeletionAuditLog.PURGE_SUCCEEDED,
    ).exists()


def seconds_until_resend_allowed(user: CustomUser, now=None) -> int:
    """削除確認メールの再送がまだ制限中なら残り秒数を、許可済みなら 0 を返す。

    対象は「送信済みでまだ確認待ち」のリクエスト（未使用かつ未無効化）だけにする。

    - 無効化済み: メール送信に失敗したケースなどはすぐ再試行できるようにする
    - 使用済み: 予約確定に使われた後にキャンセルした場合、再リクエストを妨げない
    """
    now = now or timezone.now()
    latest = (
        user.deletion_requests.filter(used_at__isnull=True, invalidated_at__isnull=True)
        .order_by('-created_at')
        .first()
    )
    if latest is None:
        return 0
    allowed_at = latest.created_at + RESEND_INTERVAL
    if allowed_at <= now:
        return 0
    return int((allowed_at - now).total_seconds())


def request_deletion_email(
    user: CustomUser,
    *,
    ip: str | None = None,
    user_agent: str = '',
    now=None,
) -> tuple[str, AccountDeletionRequest]:
    """削除確認メール用のトークンを発行する API 向けの入口。

    ``CustomUser`` 行を ``select_for_update`` でロックし、再送制限の判定・旧トークン無効化・
    新規発行を 1 トランザクションにまとめる。これにより並行 POST でも再送制限をすり抜けたり、
    有効トークンが複数残ったりしない。

    再送制限中は :class:`DeletionResendTooSoon` を送出する。

    :return: ``(生トークン, 作成した AccountDeletionRequest)``
    """
    now = now or timezone.now()
    token = secrets.token_urlsafe(32)

    with transaction.atomic():
        locked = CustomUser.objects.select_for_update().get(pk=user.pk)
        # 「予約中は delete-request 不可」を transaction 内で保証する。
        if locked.deletion_scheduled_for is not None:
            raise AccountDeletionError('Account is already scheduled for deletion')
        if seconds_until_resend_allowed(locked, now=now) > 0:
            raise DeletionResendTooSoon('Please wait before requesting another confirmation email')
        request = _build_request(locked, token, ip=ip, user_agent=user_agent, now=now)

    record_audit(str(user.id), AccountDeletionAuditLog.REQUESTED, _request_context(ip, user_agent))
    return token, request


def create_deletion_request(
    user: CustomUser,
    *,
    ip: str | None = None,
    user_agent: str = '',
    now=None,
) -> str:
    """削除確認トークンを発行し、生トークンを返す低レベル関数。

    再送制限やユーザー行ロックは行わない。API 経路では :func:`request_deletion_email` を使う。

    - 同じユーザーの未使用トークンはすべて無効化してから新規発行する。
    - DB にはハッシュのみ保存する。生トークンは戻り値でのみ呼び出し側に渡す。
    - 監査ログに ``requested`` を記録する。
    """
    now = now or timezone.now()
    token = secrets.token_urlsafe(32)

    with transaction.atomic():
        _build_request(user, token, ip=ip, user_agent=user_agent, now=now)

    record_audit(str(user.id), AccountDeletionAuditLog.REQUESTED, _request_context(ip, user_agent))
    return token


def _build_request(
    user: CustomUser, token: str, *, ip: str | None, user_agent: str, now
) -> AccountDeletionRequest:
    """未使用トークンを無効化し、新しい :class:`AccountDeletionRequest` を作成する。"""
    _invalidate_unused_requests(user, now=now)
    return AccountDeletionRequest.objects.create(
        user=user,
        token_hash=hash_token(token),
        created_at=now,
        expires_at=now + TOKEN_TTL,
        requested_ip=ip,
        requested_user_agent=user_agent or '',
    )


def invalidate_unused_requests(user: CustomUser, now=None) -> None:
    """ユーザーの未使用トークンをすべて無効化する。"""
    _invalidate_unused_requests(user, now=now or timezone.now())


def invalidate_request(request: AccountDeletionRequest, now=None) -> None:
    """指定の 1 リクエストだけを無効化する。

    メール送信に失敗したときのロールバック用。並行する別リクエストが作った
    新しいトークンを巻き込まないよう、対象を pk で限定する。
    """
    AccountDeletionRequest.objects.filter(
        pk=request.pk, used_at__isnull=True, invalidated_at__isnull=True
    ).update(invalidated_at=now or timezone.now())


def verify_deletion_token(token: str, user: CustomUser, now=None) -> AccountDeletionRequest:
    """確認トークンを検証し、対象の :class:`AccountDeletionRequest` を返す。

    以下をすべて満たさない場合は :class:`AccountDeletionError` を送出する。

    - トークンが存在する
    - トークンがログイン中ユーザー（``user``）に発行されたものである
    - 未使用・未無効化・期限内である
    """
    now = now or timezone.now()
    request = AccountDeletionRequest.objects.filter(token_hash=hash_token(token)).first()

    if request is None:
        raise AccountDeletionError('Invalid or expired token')
    if not request.is_consumable(now):
        raise AccountDeletionError('Invalid or expired token')
    if request.user_id != user.id:
        raise DeletionTokenWrongUser('Token does not belong to the current account')

    return request


def schedule_deletion(user: CustomUser, request: AccountDeletionRequest, *, now=None):
    """削除予約を確定させ、物理削除予定日時を返す。

    transaction 内で ``CustomUser`` 行 → トークン行 の順にロックする（ロック順は
    全経路でこの順にそろえてデッドロックを避ける）。ロック後に以下を再確認する。

    - ユーザーがまだ予約済みでない（並行確定の二重予約を防ぐ）
    - トークンが使用可能（同一トークンの並行 POST でも使用は 1 回だけ）

    その上でトークンを使用済みにし、ユーザーの未使用トークンを無効化し、
    ``deletion_requested_at`` / ``deletion_scheduled_for`` を設定する。
    監査ログに ``scheduled`` を記録する。

    予約済み / 使用済み / 期限切れ / 無効化済みでは :class:`AccountDeletionError` を送出する。

    :return: ``deletion_scheduled_for``
    """
    now = now or timezone.now()
    scheduled_for = now + GRACE_PERIOD

    with transaction.atomic():
        locked_user = CustomUser.objects.select_for_update().get(pk=user.pk)
        if locked_user.deletion_scheduled_for is not None:
            raise AccountDeletionError('Account is already scheduled for deletion')
        locked_request = AccountDeletionRequest.objects.select_for_update().get(pk=request.pk)
        # ロック獲得後に再確認。先行リクエストが使用済みにしていれば弾く。
        if not locked_request.is_consumable(now):
            raise AccountDeletionError('Invalid or expired token')
        locked_request.used_at = now
        locked_request.save(update_fields=['used_at'])
        _invalidate_unused_requests(locked_user, now=now)
        locked_user.deletion_requested_at = now
        locked_user.deletion_scheduled_for = scheduled_for
        locked_user.save(update_fields=['deletion_requested_at', 'deletion_scheduled_for'])

    # 呼び出し側が渡したインスタンスにも反映しておく
    user.deletion_requested_at = now
    user.deletion_scheduled_for = scheduled_for

    record_audit(
        str(user.id),
        AccountDeletionAuditLog.SCHEDULED,
        {'scheduled_for': scheduled_for.isoformat()},
    )
    return scheduled_for


def cancel_deletion(user: CustomUser, *, now=None) -> None:
    """削除予約をキャンセルし、予約状態と未使用トークンを解除する。

    物理削除ジョブと同じロック規律にそろえる。``CustomUser`` 行を
    ``select_for_update`` でロックし、ロック後に予約状態を再確認してから解除する。
    これにより削除予定時刻付近で purge ジョブと競合しても整合する
    （purge が先にロックを取り削除していれば、ここでは予約状態が見えず弾く）。

    監査ログに ``canceled`` を記録する。予約中でないユーザーに対しては
    :class:`AccountDeletionError` を送出する。
    """
    now = now or timezone.now()
    if not is_deletion_scheduled(user):
        raise AccountDeletionError('Account is not scheduled for deletion')

    with transaction.atomic():
        locked = CustomUser.objects.select_for_update().filter(pk=user.pk).first()
        if locked is None or locked.deletion_scheduled_for is None:
            raise AccountDeletionError('Account is not scheduled for deletion')
        locked.deletion_requested_at = None
        locked.deletion_scheduled_for = None
        locked.save(update_fields=['deletion_requested_at', 'deletion_scheduled_for'])
        _invalidate_unused_requests(locked, now=now)

    # 呼び出し側が渡したインスタンスにも反映しておく
    user.deletion_requested_at = None
    user.deletion_scheduled_for = None

    record_audit(str(user.id), AccountDeletionAuditLog.CANCELED)


def collect_account_file_names(user: CustomUser) -> list[str]:
    """物理削除時に ``default_storage`` から消すファイル名（storage key）を収集する。

    現状ユーザー紐付きのストレージファイルはアバターのみ。ファイルを持つモデルを
    追加したら、ここに収集対象を足すこと。

    DB レコード自体は ``CASCADE`` で消えるため、ここではファイル名だけを返す。

    **vault の作業領域はここには含めない。** あれは ``default_storage`` ではなく
    サーバの volume 上にあり、``vault.signals`` が ``VaultConfig`` の
    ``pre_delete`` で消す（``_purge_single_account`` も削除前に明示的に消す）。
    """
    file_names: list[str] = []

    if user.avatar:
        file_names.append(user.avatar.name)

    return file_names


class VaultWorkspacePurgeError(RuntimeError):
    """vault の作業領域を消せなかった。アカウントの物理削除を中止する。"""


def purge_vault_workspace(user: CustomUser) -> bool:
    """そのユーザーの vault 作業領域（clone と Deploy Key）を volume から消す。

    ``default_storage`` ではなくサーバのディスク上にあるため
    :func:`collect_account_file_names` の経路には乗らない。**場所は
    ``<VAULT_DATA_DIR>/<user.id>/`` と ID だけで決まる**ので、``VaultConfig`` の
    行が既に消えていても（設定を消してからアカウントを消した場合など）取り残さ
    ない。

    ディレクトリは ``.trash`` へ ``os.rename`` で退避し、実削除は commit 後に
    回す。**退避に失敗したら例外にする。** 握りつぶすと「アカウントは消えたのに
    平文の Deploy Key が volume に残る」状態を成功として記録してしまう。
    呼び出し元は purge を失敗として監査ログに残し、ユーザー行を残したまま次回に
    再試行する。

    :return: ``(退避したか, moved)``。``moved`` は ``[(元の場所, 退避先)]`` で、
        **呼び出し側がこのあと DB をロールバックする場合に**
        :func:`~vault.services.restore_staged` へ渡して作業領域を元に戻す。
    :raises VaultWorkspacePurgeError: 退避に失敗した場合。
    """
    data_dir = Path(settings.VAULT_DATA_DIR) / str(user.id)
    try:
        staged_now = stage_workspace_for_removal(user.id)
    except (VaultError, OSError) as exc:
        raise VaultWorkspacePurgeError(
            f'failed to remove the vault workspace for account {user.id}'
        ) from exc

    moved = [(data_dir, staged_now)] if staged_now is not None else []

    # 過去の削除で ``.trash`` に取り残された分もここで回収する（消し忘れると
    # 持ち主のいない平文 Deploy Key が残り続ける）。
    staged = staged_paths_for_user(user.id)
    if not staged:
        return False, moved

    # 実削除は commit 後に回す。ここで消すと、後続の DB 失敗でロールバック
    # したときに作業ツリーだけが戻らない。
    #
    # **ロックファイルは消さない。** 保持者は fd を握っているので排他自体は
    # 壊れないが、消した直後に別リクエストが同じパスへ新しい inode を作れて
    # しまい、旧ロックを持ったままの処理と並走できる。残骸として残すほうが
    # 安全で、各操作はロック取得後に設定・ユーザーの存在を確かめ直している。
    transaction.on_commit(lambda: purge_staged(staged))
    return True, moved


def delete_storage_files(file_names: list[str]) -> list[str]:
    """ストレージからファイルを削除し、削除に失敗したファイル名一覧を返す。

    一部失敗しても残りの削除は続行する。DB 物理削除の commit 後に呼ぶ前提。
    """
    failed: list[str] = []
    for file_name in file_names:
        try:
            default_storage.delete(file_name)
        except Exception:
            logger.exception('Failed to delete account file from storage: %s', file_name)
            failed.append(file_name)
    return failed


def perform_due_account_deletions(now=None) -> dict:
    """猶予期間を過ぎた予約アカウントを物理削除する。

    定期ジョブ（management command / celery task）から呼ぶ入口。
    ユーザーごとに独立した transaction で処理し、1 件の失敗が他に波及しないようにする。

    :return: ``{'purged': int, 'skipped': int, 'failed': int}``
    """
    now = now or timezone.now()
    due_ids = list(
        CustomUser.objects.filter(deletion_scheduled_for__lte=now).values_list('id', flat=True)
    )

    purged = skipped = failed = 0
    for user_id in due_ids:
        result = _purge_single_account(user_id, now)
        if result == 'purged':
            purged += 1
        elif result == 'skipped':
            skipped += 1
        else:
            failed += 1

    return {'purged': purged, 'skipped': skipped, 'failed': failed}


def _purge_single_account(user_id, now) -> str:
    """1 ユーザーを物理削除する。行ロック後に予約状態を再確認する。

    ジョブが対象を取得した直後にユーザーがキャンセル / 再スケジュールした場合に
    削除しないよう、``select_for_update`` でロックした上で
    ``deletion_scheduled_for`` を読み直して判定する。

    さらに **vault のユーザーロック**も取る。作業領域を消す処理なので、同じ
    利用者の同期・クイックメモが動いている最中に走らせない。ロックを取れなければ
    今回は ``failed`` として次回のジョブに回す。

    ロックは ``transaction.atomic()`` の**外側**で取る。内側だと commit と
    ``on_commit`` の実削除がロック解放後に走り、その隙間に別リクエストが同じ
    ロックを取れてしまう。

    :return: ``'purged'`` / ``'skipped'`` / ``'failed'``
    """
    user_id_text = str(user_id)
    try:
        with user_lock_by_id(user_id), transaction.atomic():
            user = CustomUser.objects.select_for_update().filter(id=user_id).first()
            if user is None:
                return 'skipped'
            # ロック後に再確認。キャンセル済み / 予約解除 / 未到来なら削除しない。
            if user.deletion_scheduled_for is None or user.deletion_scheduled_for > now:
                return 'skipped'

            record_audit(user_id_text, AccountDeletionAuditLog.PURGE_STARTED)
            file_names = collect_account_file_names(user)
            # vault の clone と平文の Deploy Key は volume 上にあり、行が消えると
            # 持ち主を辿れなくなる。削除前にここで退避しておく（cascade 時の
            # vault.signals と二重だが、どちらが先でも消え残らないようにする）。
            _staged, staged_moves = purge_vault_workspace(user)
            try:
                user.delete()
            except Exception:
                # DB はロールバックされるが退避（os.rename）は戻らない。
                # 作業領域を元の場所へ戻してから失敗として扱う。
                restore_staged(staged_moves)
                raise
            record_audit(user_id_text, AccountDeletionAuditLog.PURGE_SUCCEEDED)
            transaction.on_commit(
                lambda: _safe_post_commit_cleanup(user_id_text, file_names)
            )
        return 'purged'
    except VaultBusyError:
        # 同期 / クイックメモの実行中。ユーザー行は残し、次回のジョブで再試行する。
        logger.info('Account %s is busy syncing its vault; retrying next run', user_id_text)
        record_audit(
            user_id_text,
            AccountDeletionAuditLog.PURGE_FAILED,
            {'error': 'vault is busy'},
        )
        return 'failed'
    except Exception as exc:
        logger.exception('Failed to purge account %s', user_id_text)
        record_audit(
            user_id_text,
            AccountDeletionAuditLog.PURGE_FAILED,
            {'error': str(exc)},
        )
        return 'failed'


def _safe_post_commit_cleanup(user_id_text: str, file_names: list[str]) -> None:
    """commit 後の後始末を、絶対に例外を出さない形で実行する。

    ``on_commit`` の中で例外が出ると ``transaction.atomic()`` の ``__exit__``
    から送出され、外側の ``except`` が **既に commit 済みの削除**を
    ``PURGE_FAILED`` として記録してしまう（実際には成功している）。
    ファイル削除の失敗はログに残し、``.trash`` の sweep に委ねる。
    """
    try:
        _post_commit_file_cleanup(user_id_text, file_names)
    except Exception:
        logger.error(
            'post-commit cleanup failed for purged account %s', user_id_text, exc_info=True
        )


def _post_commit_file_cleanup(user_id_text: str, file_names: list[str]) -> None:
    """DB 物理削除の commit 後にストレージファイルを削除し、失敗を監査する。"""
    failed = delete_storage_files(file_names)
    if failed:
        record_audit(
            user_id_text,
            AccountDeletionAuditLog.FILE_DELETE_FAILED,
            {'files': failed},
        )


def _invalidate_unused_requests(user: CustomUser, *, now) -> None:
    """ユーザーの未使用・未無効化トークンをすべて無効化する。"""
    user.deletion_requests.filter(used_at__isnull=True, invalidated_at__isnull=True).update(
        invalidated_at=now
    )


def _request_context(ip: str | None, user_agent: str) -> dict:
    """監査ログ ``detail`` 用に IP / UA を最小情報で組み立てる。"""
    context: dict = {}
    if ip:
        context['ip'] = ip
    if user_agent:
        context['user_agent'] = user_agent[:512]
    return context

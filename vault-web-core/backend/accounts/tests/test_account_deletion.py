"""accounts.account_deletion サービスと、delete_due_accounts コマンド /
purge_due_accounts Celery タスクの両実行経路を検証する。"""

import threading
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.utils import timezone

from accounts import account_deletion
from accounts.account_deletion import (
    GRACE_PERIOD,
    TOKEN_TTL,
    AccountDeletionError,
    DeletionResendTooSoon,
    cancel_deletion,
    collect_account_file_names,
    create_deletion_request,
    delete_storage_files,
    hash_token,
    invalidate_request,
    perform_due_account_deletions,
    request_deletion_email,
    schedule_deletion,
    seconds_until_resend_allowed,
    verify_deletion_token,
)
from accounts.models import AccountDeletionAuditLog, AccountDeletionRequest
from accounts.tasks import purge_due_accounts
from vault.models import VaultConfig
from vault.services import VaultBusyError, staged_paths_for_user, user_lock, user_lock_by_id

User = get_user_model()


@pytest.fixture
def user(db):
    return User.objects.create_user(
        email='delete-me@example.com',
        password='testpass123',
        full_name='Delete Me',
        email_verified=True,
    )


class TestAccountDeletionCreateDeletionRequest:
    def test_stores_only_hash_and_returns_raw_token(self, user):
        """生トークンを返し、DB にはハッシュのみ保存することを確認する。"""
        token = create_deletion_request(user)

        request = AccountDeletionRequest.objects.get(user=user)
        assert token
        assert request.token_hash != token
        assert request.token_hash == account_deletion.hash_token(token)
        assert request.expires_at > timezone.now()

    def test_records_requested_audit(self, user):
        """削除リクエスト開始の監査ログが残ることを確認する。"""
        create_deletion_request(user, ip='203.0.113.1', user_agent='pytest-agent')

        log = AccountDeletionAuditLog.objects.get(
            user_id_text=str(user.id), event_type=AccountDeletionAuditLog.REQUESTED
        )
        assert log.detail['ip'] == '203.0.113.1'
        assert log.detail['user_agent'] == 'pytest-agent'

    def test_invalidates_previous_unused_requests(self, user):
        """再発行時に同じユーザーの未使用トークンを無効化することを確認する。"""
        first_token = create_deletion_request(user)
        create_deletion_request(user)

        first = AccountDeletionRequest.objects.get(
            token_hash=account_deletion.hash_token(first_token)
        )
        assert first.invalidated_at is not None


class TestAccountDeletionRequestDeletionEmail:
    def test_returns_token_and_request(self, user):
        """ロック付き入口がトークンと作成済みリクエストを返すことを確認する。"""
        token, request = request_deletion_email(user)

        assert request.token_hash == hash_token(token)
        assert request.user_id == user.id
        assert request.used_at is None

    def test_raises_when_resend_too_soon(self, user):
        """再送制限中は DeletionResendTooSoon を送出することを確認する（並行直列化の保証）。"""
        request_deletion_email(user)

        with pytest.raises(DeletionResendTooSoon):
            request_deletion_email(user)

    def test_rejects_when_already_scheduled(self, user):
        """予約中ユーザーの delete-request 入口は transaction 内で拒否することを確認する。"""
        now = timezone.now()
        token = create_deletion_request(user, now=now)
        schedule_deletion(user, verify_deletion_token(token, user, now=now), now=now)

        with pytest.raises(AccountDeletionError):
            request_deletion_email(user, now=now)


class TestAccountDeletionInvalidateRequest:
    def test_invalidates_only_target_request(self, user):
        """指定の1件だけを無効化し、別の未使用トークンは消費可能なまま残すことを確認する。"""
        now = timezone.now()
        token_a, request_a = request_deletion_email(user, now=now)
        # 並行で作られた別の未使用トークン B を手で用意する（create 経由だと A を無効化するため）
        token_b = 'concurrent-token-b'
        request_b = AccountDeletionRequest.objects.create(
            user=user,
            token_hash=hash_token(token_b),
            created_at=now,
            expires_at=now + TOKEN_TTL,
        )

        invalidate_request(request_a, now=now)

        request_a.refresh_from_db()
        request_b.refresh_from_db()
        assert request_a.invalidated_at is not None
        assert request_b.invalidated_at is None
        assert request_b.is_consumable(now)


class TestAccountDeletionVerifyDeletionToken:
    def test_returns_request_for_valid_token(self, user):
        """有効なトークンと一致ユーザーで対象リクエストを返すことを確認する。"""
        token = create_deletion_request(user)

        request = verify_deletion_token(token, user)

        assert request.user_id == user.id

    def test_rejects_token_issued_for_other_user(self, user, db):
        """別ユーザーのトークンでは拒否することを確認する（なりすまし防止）。"""
        other = User.objects.create_user(
            email='other@example.com', password='x', email_verified=True
        )
        token = create_deletion_request(user)

        with pytest.raises(AccountDeletionError):
            verify_deletion_token(token, other)

    def test_rejects_expired_token(self, user):
        """期限切れトークンを拒否することを確認する。"""
        token = create_deletion_request(user)
        AccountDeletionRequest.objects.filter(user=user).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )

        with pytest.raises(AccountDeletionError):
            verify_deletion_token(token, user)

    def test_rejects_used_token(self, user):
        """使用済みトークンを拒否することを確認する。"""
        token = create_deletion_request(user)
        AccountDeletionRequest.objects.filter(user=user).update(used_at=timezone.now())

        with pytest.raises(AccountDeletionError):
            verify_deletion_token(token, user)

    def test_rejects_invalidated_token(self, user):
        """無効化済みトークンを拒否することを確認する。"""
        token = create_deletion_request(user)
        AccountDeletionRequest.objects.filter(user=user).update(invalidated_at=timezone.now())

        with pytest.raises(AccountDeletionError):
            verify_deletion_token(token, user)

    def test_rejects_unknown_token(self, user):
        """存在しないトークンを拒否することを確認する。"""
        with pytest.raises(AccountDeletionError):
            verify_deletion_token('no-such-token', user)


class TestAccountDeletionScheduleDeletion:
    def test_sets_reservation_and_consumes_token(self, user):
        """予約日時の設定・トークン使用済み化・SCHEDULED 監査を確認する。"""
        now = timezone.now()
        token = create_deletion_request(user, now=now)
        request = verify_deletion_token(token, user, now=now)

        scheduled_for = schedule_deletion(user, request, now=now)

        user.refresh_from_db()
        request.refresh_from_db()
        assert scheduled_for == now + GRACE_PERIOD
        assert user.deletion_requested_at == now
        assert user.deletion_scheduled_for == scheduled_for
        assert request.used_at == now
        assert AccountDeletionAuditLog.objects.filter(
            user_id_text=str(user.id), event_type=AccountDeletionAuditLog.SCHEDULED
        ).exists()

    def test_rejects_already_consumed_request(self, user):
        """使用済みトークンでの予約確定を拒否する（並行 POST の後発を弾く）ことを確認する。"""
        now = timezone.now()
        token = create_deletion_request(user, now=now)
        request = verify_deletion_token(token, user, now=now)
        schedule_deletion(user, request, now=now)

        # 先行 POST が consume した後、同じ request で確定しようとするケースを模す
        with pytest.raises(AccountDeletionError):
            schedule_deletion(user, request, now=now)

    def test_rejects_when_user_already_scheduled(self, user):
        """予約済みユーザーは別の有効トークンでも二重に予約確定できないことを確認する。"""
        now = timezone.now()
        token = create_deletion_request(user, now=now)
        schedule_deletion(user, verify_deletion_token(token, user, now=now), now=now)

        # 予約後に別の有効トークンを用意し、もう一度確定しようとする
        token2 = create_deletion_request(user, now=now)
        request2 = verify_deletion_token(token2, user, now=now)
        with pytest.raises(AccountDeletionError):
            schedule_deletion(user, request2, now=now)


class TestAccountDeletionCancelDeletion:
    def test_clears_reservation_and_invalidates_tokens(self, user):
        """キャンセルで予約解除・未使用トークン無効化・CANCELED 監査を確認する。"""
        now = timezone.now()
        token = create_deletion_request(user, now=now)
        request = verify_deletion_token(token, user, now=now)
        schedule_deletion(user, request, now=now)
        # 予約後に新たな未使用トークンが残っていてもキャンセルで無効化されること
        create_deletion_request(user, now=now)

        cancel_deletion(user, now=now)

        user.refresh_from_db()
        assert user.deletion_requested_at is None
        assert user.deletion_scheduled_for is None
        assert not AccountDeletionRequest.objects.filter(
            user=user, used_at__isnull=True, invalidated_at__isnull=True
        ).exists()
        assert AccountDeletionAuditLog.objects.filter(
            user_id_text=str(user.id), event_type=AccountDeletionAuditLog.CANCELED
        ).exists()

    def test_rejects_when_not_scheduled(self, user):
        """予約中でないユーザーのキャンセルを拒否することを確認する。"""
        with pytest.raises(AccountDeletionError):
            cancel_deletion(user)


class TestAccountDeletionSecondsUntilResendAllowed:
    def test_returns_zero_without_prior_request(self, user):
        """過去のリクエストが無ければ 0（送信可）を返すことを確認する。"""
        assert seconds_until_resend_allowed(user) == 0

    def test_blocks_within_resend_interval(self, user):
        """直近送信から間隔内なら残り秒数（>0）を返すことを確認する。"""
        create_deletion_request(user)
        assert seconds_until_resend_allowed(user) > 0

    def test_allows_after_resend_interval(self, user):
        """送信間隔を過ぎていれば 0 を返すことを確認する。"""
        create_deletion_request(user)
        AccountDeletionRequest.objects.filter(user=user).update(
            created_at=timezone.now() - timedelta(minutes=10)
        )
        assert seconds_until_resend_allowed(user) == 0

    def test_ignores_used_token_after_cancel(self, user):
        """予約確定→キャンセル直後でも、使用済みトークンで再送制限されないことを確認する。"""
        now = timezone.now()
        token = create_deletion_request(user, now=now)
        schedule_deletion(user, verify_deletion_token(token, user, now=now), now=now)
        cancel_deletion(user, now=now)

        assert seconds_until_resend_allowed(user, now=now) == 0


class TestAccountDeletionCollectAccountFileNames:
    def test_collects_avatar_file(self, user):
        """avatar のファイル名を集めることを確認する。"""
        user.avatar.save('avatar.txt', ContentFile(b'avatar'), save=True)

        names = collect_account_file_names(user)

        assert user.avatar.name in names

    def test_returns_empty_without_avatar(self, user):
        """ユーザー紐付きファイルが無ければ空リストを返すことを確認する。"""
        assert collect_account_file_names(user) == []


def _make_scheduled_user(email, scheduled_for):
    user = User.objects.create_user(email=email, password='x', email_verified=True)
    user.deletion_requested_at = scheduled_for - GRACE_PERIOD
    user.deletion_scheduled_for = scheduled_for
    user.save(update_fields=['deletion_requested_at', 'deletion_scheduled_for'])
    return user


class TestAccountDeletionPerformDueAccountDeletions:
    def test_purges_due_user_and_deletes_files(self, db, django_capture_on_commit_callbacks):
        """期限到来ユーザーを物理削除し、commit 後のファイル削除と監査ログを確認する。"""
        now = timezone.now()
        user = _make_scheduled_user('due@example.com', now - timedelta(minutes=1))
        user.avatar.save('avatar.txt', ContentFile(b'avatar'), save=True)
        avatar_name = user.avatar.name
        assert default_storage.exists(avatar_name)

        with django_capture_on_commit_callbacks(execute=True):
            summary = perform_due_account_deletions(now=now)

        assert summary['purged'] == 1
        assert not User.objects.filter(id=user.id).exists()
        assert not default_storage.exists(avatar_name)
        assert AccountDeletionAuditLog.objects.filter(
            user_id_text=str(user.id), event_type=AccountDeletionAuditLog.PURGE_SUCCEEDED
        ).exists()

    def test_does_not_purge_user_scheduled_in_future(self, db):
        """予定日が未来のユーザーは削除対象にしないことを確認する。"""
        now = timezone.now()
        user = _make_scheduled_user('future@example.com', now + timedelta(days=3))

        summary = perform_due_account_deletions(now=now)

        assert summary['purged'] == 0
        assert User.objects.filter(id=user.id).exists()

    def test_skips_when_reservation_cleared_after_selection(self, db):
        """選択直後にキャンセルされたケースを模し、行ロック後の再確認で削除しないことを確認する。"""
        now = timezone.now()
        user = _make_scheduled_user('raced@example.com', now - timedelta(minutes=1))
        # ジョブが id を取得した後に予約解除された状態を再現する
        User.objects.filter(id=user.id).update(deletion_scheduled_for=None)

        result = account_deletion._purge_single_account(user.id, now)

        assert result == 'skipped'
        assert User.objects.filter(id=user.id).exists()

    def test_records_failure_and_keeps_user_on_error(self, db):
        """削除中にエラーが起きたら PURGE_FAILED を残し、ユーザーを消さないことを確認する。"""
        now = timezone.now()
        user = _make_scheduled_user('boom@example.com', now - timedelta(minutes=1))

        with patch.object(
            account_deletion, 'collect_account_file_names', side_effect=RuntimeError('boom')
        ):
            summary = perform_due_account_deletions(now=now)

        assert summary['failed'] == 1
        assert User.objects.filter(id=user.id).exists()
        assert AccountDeletionAuditLog.objects.filter(
            user_id_text=str(user.id), event_type=AccountDeletionAuditLog.PURGE_FAILED
        ).exists()

    def test_records_file_delete_failure_but_keeps_purge(
        self, db, django_capture_on_commit_callbacks
    ):
        """commit 後のファイル削除が失敗しても DB 削除は戻さず、FILE_DELETE_FAILED を残す。"""
        now = timezone.now()
        user = _make_scheduled_user('filefail@example.com', now - timedelta(minutes=1))
        user.avatar.save('avatar.txt', ContentFile(b'avatar'), save=True)

        with patch.object(account_deletion.default_storage, 'delete', side_effect=OSError('nope')):
            with django_capture_on_commit_callbacks(execute=True):
                summary = perform_due_account_deletions(now=now)

        assert summary['purged'] == 1
        assert not User.objects.filter(id=user.id).exists()
        assert AccountDeletionAuditLog.objects.filter(
            user_id_text=str(user.id), event_type=AccountDeletionAuditLog.FILE_DELETE_FAILED
        ).exists()


class TestAccountDeletionVaultWorkspace:
    """vault の作業領域（clone と平文の Deploy Key）の後始末を検証する。

    ここが失敗したまま purge を成功扱いにすると、**アカウントは消えたのに
    平文の秘密鍵が volume に残る**。だから握りつぶさず purge ごと失敗させる。
    """

    @pytest.fixture
    def scheduled_user_with_workspace(self, db, settings, tmp_path):
        """作業領域を持つ、削除期限の来たユーザーを作る。"""
        settings.VAULT_DATA_DIR = str(tmp_path / 'vault-data')
        now = timezone.now()
        user = _make_scheduled_user('vault-purge@example.com', now - timedelta(minutes=1))
        config = VaultConfig.objects.create(user=user, repo_url='git@github.com:o/r.git')
        (config.data_dir / 'repo').mkdir(parents=True)
        (config.data_dir / 'ssh').mkdir(parents=True)
        (config.data_dir / 'ssh' / 'id_key').write_text('PRIVATE\n', encoding='utf-8')
        return user, config, now

    def test_purges_the_workspace_with_the_account(
        self, scheduled_user_with_workspace, django_capture_on_commit_callbacks
    ):
        """物理削除で clone と鍵が消えることを確認する。"""
        user, config, now = scheduled_user_with_workspace
        data_dir = config.data_dir

        with django_capture_on_commit_callbacks(execute=True):
            summary = perform_due_account_deletions(now=now)

        assert summary['purged'] == 1
        assert not User.objects.filter(id=user.id).exists()
        assert not data_dir.exists()

    def test_keeps_the_account_when_the_workspace_cannot_be_removed(
        self, scheduled_user_with_workspace
    ):
        """作業領域を消せなければ purge を失敗にし、ユーザーを残すことを確認する。"""
        user, config, now = scheduled_user_with_workspace

        with patch.object(
            account_deletion, 'stage_workspace_for_removal', side_effect=OSError('busy')
        ):
            summary = perform_due_account_deletions(now=now)

        assert summary['failed'] == 1
        assert User.objects.filter(id=user.id).exists()
        assert config.data_dir.exists()
        assert AccountDeletionAuditLog.objects.filter(
            user_id_text=str(user.id), event_type=AccountDeletionAuditLog.PURGE_FAILED
        ).exists()

    def test_also_clears_leftovers_from_the_trash(
        self, scheduled_user_with_workspace, settings, django_capture_on_commit_callbacks
    ):
        """過去の削除で ``.trash`` に残った分も一緒に消すことを確認する。

        持ち主のいない平文 Deploy Key を残さないため、purge は作業領域だけで
        なく退避物も回収する。
        """
        user, _config, now = scheduled_user_with_workspace
        leftover = (
            Path(settings.VAULT_DATA_DIR) / '.trash' / f'{user.id}__repo__20200101000000__dead'
        )
        leftover.mkdir(parents=True)
        (leftover / 'id_key').write_text('PRIVATE\n', encoding='utf-8')

        with django_capture_on_commit_callbacks(execute=True):
            summary = perform_due_account_deletions(now=now)

        assert summary['purged'] == 1
        assert not leftover.exists()
        assert staged_paths_for_user(user.id) == []

    def test_keeps_the_lock_file(
        self, scheduled_user_with_workspace, settings, django_capture_on_commit_callbacks
    ):
        """ロックファイルは消さないことを確認する。

        保持者は fd を握っているので排他自体は壊れないが、消した直後に別
        リクエストが同じパスへ新しい inode を作れてしまい、旧ロックを持った
        処理と並走できる。空ファイルが残るだけなので残す方を選ぶ。
        """
        user, _config, now = scheduled_user_with_workspace
        lock_path = Path(settings.VAULT_DATA_DIR) / '.locks' / f'{user.id}.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.touch()

        with django_capture_on_commit_callbacks(execute=True):
            perform_due_account_deletions(now=now)

        assert lock_path.exists()


    def test_restores_the_workspace_when_the_delete_fails(
        self, scheduled_user_with_workspace, monkeypatch
    ):
        """ユーザー削除が失敗したら、退避した作業領域を元に戻すことを確認する。

        退避（``os.rename``）は DB のロールバックでは戻らない。戻さないと
        「アカウントは残っているのに clone だけ ``.trash`` にある」状態になる。
        """
        user, config, now = scheduled_user_with_workspace
        key_path = config.data_dir / 'ssh' / 'id_key'
        assert key_path.is_file()

        def _boom(self, *args, **kwargs):
            raise RuntimeError('delete failed')

        monkeypatch.setattr(User, 'delete', _boom)

        summary = perform_due_account_deletions(now=now)

        assert summary['failed'] == 1
        assert User.objects.filter(id=user.id).exists()
        assert key_path.is_file()
        assert staged_paths_for_user(user.id) == []

    def test_works_without_a_vault_config_row(
        self, db, settings, tmp_path, django_capture_on_commit_callbacks
    ):
        """設定行が無くてもディレクトリが残っていれば消すことを確認する。

        設定を消してからアカウントを消した場合 ``VaultConfig`` は既に無い。
        場所は user id だけで決まるので、行に依存せず回収できる。
        """
        settings.VAULT_DATA_DIR = str(tmp_path / 'vault-data')
        now = timezone.now()
        user = _make_scheduled_user('no-config@example.com', now - timedelta(minutes=1))
        data_dir = Path(settings.VAULT_DATA_DIR) / str(user.id)
        (data_dir / 'ssh').mkdir(parents=True)
        (data_dir / 'ssh' / 'id_key').write_text('PRIVATE\n', encoding='utf-8')
        assert not VaultConfig.objects.filter(user=user).exists()

        with django_capture_on_commit_callbacks(execute=True):
            summary = perform_due_account_deletions(now=now)

        assert summary['purged'] == 1
        assert not data_dir.exists()
        assert staged_paths_for_user(user.id) == []

    def test_is_a_no_op_without_a_workspace_directory(self, db, settings, tmp_path):
        """作業領域が無ければ何もしないことを確認する。"""
        settings.VAULT_DATA_DIR = str(tmp_path / 'vault-data')
        user = _make_scheduled_user('empty-workspace@example.com', timezone.now())

        assert account_deletion.purge_vault_workspace(user)[0] is False

    def test_defers_the_purge_while_the_vault_is_busy(self, scheduled_user_with_workspace):
        """同期 / クイックメモの実行中は purge せず次回に回すことを確認する。"""
        user, _config, now = scheduled_user_with_workspace

        with user_lock(user):
            summary = perform_due_account_deletions(now=now)

        assert summary['failed'] == 1
        assert User.objects.filter(id=user.id).exists()
        assert AccountDeletionAuditLog.objects.filter(
            user_id_text=str(user.id), event_type=AccountDeletionAuditLog.PURGE_FAILED
        ).exists()

    def test_is_a_no_op_without_a_vault_config(self, db, settings, tmp_path):
        """設定の無いユーザーでは何もしないことを確認する。"""
        settings.VAULT_DATA_DIR = str(tmp_path / 'vault-data')
        user = _make_scheduled_user('no-vault@example.com', timezone.now())

        assert account_deletion.purge_vault_workspace(user)[0] is False


class TestDeleteStorageFiles:
    def test_returns_failed_names_when_storage_raises(self, db):
        """ストレージ削除が失敗したファイル名だけを返し、残りの削除は続行することを確認する。"""
        with patch.object(account_deletion.default_storage, 'delete', side_effect=OSError('nope')):
            failed = delete_storage_files(['a.txt', 'b.txt'])

        assert failed == ['a.txt', 'b.txt']


class TestPurgeDueAccountsTask:
    def test_purges_due_accounts(self, db, django_capture_on_commit_callbacks):
        """Celery タスク経路でも期限到来アカウントを物理削除し、summary を返すことを確認する。"""
        now = timezone.now()
        user = _make_scheduled_user('celery@example.com', now - timedelta(minutes=1))

        with django_capture_on_commit_callbacks(execute=True):
            summary = purge_due_accounts()

        assert summary['purged'] == 1
        assert not User.objects.filter(id=user.id).exists()


class TestDeleteDueAccountsCommandHandle:
    def test_purges_due_accounts(self, db, django_capture_on_commit_callbacks):
        """management command が期限到来アカウントを物理削除することを確認する。"""
        now = timezone.now()
        user = _make_scheduled_user('cmd@example.com', now - timedelta(minutes=1))

        with django_capture_on_commit_callbacks(execute=True):
            call_command('delete_due_accounts')

        assert not User.objects.filter(id=user.id).exists()


@pytest.mark.django_db(transaction=True)
class TestAccountPurgeLockOrdering:
    """purge が commit と後始末までロックを握り続けることを確認する。

    ロックを ``transaction.atomic()`` の**内側**で取ると、解放後〜commit〜
    ``on_commit`` の実削除の間に別リクエストが同じロックを取れてしまう。
    ``transaction=True`` で実際に commit させ、後始末が走っている最中に別
    スレッドから取りに行って確かめる。
    """

    def test_lock_is_held_while_the_workspace_is_purged(self, settings, tmp_path, monkeypatch):
        """commit 後の実削除の最中もロックが握られていることを確認する。"""
        settings.VAULT_DATA_DIR = str(tmp_path / 'vault-data')
        now = timezone.now()
        user = _make_scheduled_user('lock-order@example.com', now - timedelta(minutes=1))
        VaultConfig.objects.create(user=user, repo_url='git@github.com:o/r.git')
        (Path(settings.VAULT_DATA_DIR) / str(user.id) / 'ssh').mkdir(parents=True)
        user_id = user.id
        observed = {}
        real_purge_staged = account_deletion.purge_staged

        def _probe(paths):
            def _try_acquire():
                try:
                    with user_lock_by_id(user_id):
                        observed['acquired'] = True
                except VaultBusyError:
                    observed['acquired'] = False

            thread = threading.Thread(target=_try_acquire)
            thread.start()
            thread.join(timeout=10)
            real_purge_staged(paths)

        monkeypatch.setattr(account_deletion, 'purge_staged', _probe)

        try:
            summary = perform_due_account_deletions(now=now)

            assert summary['purged'] == 1
            assert observed == {'acquired': False}
        finally:
            User.objects.filter(id=user_id).delete()

"""アカウント削除 API（delete-request / delete-confirm / delete-cancel）を検証する。"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from ninja.testing import TestClient

from accounts.account_deletion import (
    create_deletion_request,
    schedule_deletion,
    seconds_until_resend_allowed,
    verify_deletion_token,
)
from accounts.api.api import router
from accounts.models import AccountDeletionAuditLog, AccountDeletionRequest

User = get_user_model()

AUTH_TARGET = 'accounts.api.api.auth_bearer.authenticate'
EMAIL_TARGET = 'accounts.api.api._send_templated_email'


@pytest.fixture
def user(db):
    return User.objects.create_user(
        email='owner@example.com',
        password='testpass123',
        full_name='Owner',
        email_verified=True,
    )


@pytest.fixture
def client():
    return TestClient(router)


def _auth_headers():
    return {'Authorization': 'Bearer fake_token'}


class TestAccountDeletionApiDeleteRequest:
    def test_sends_email_without_deleting(self, client, user):
        """確認メールを送り、アカウントは即時削除せず予約もしないことを確認する。"""
        with (
            patch(AUTH_TARGET, return_value=user),
            patch(EMAIL_TARGET) as mock_send,
        ):
            response = client.post(
                '/me/delete-request',
                json={'confirmation_email': user.email},
                headers=_auth_headers(),
            )

        assert response.status_code == 200
        assert mock_send.call_args.kwargs['recipient_email'] == user.email
        assert AccountDeletionRequest.objects.filter(user=user).exists()
        user.refresh_from_db()
        assert user.deletion_scheduled_for is None
        assert User.objects.filter(id=user.id).exists()

    def test_accepts_email_case_insensitively(self, client, user):
        """確認メールアドレスは大文字小文字差を無視して一致判定することを確認する。"""
        with patch(AUTH_TARGET, return_value=user), patch(EMAIL_TARGET):
            response = client.post(
                '/me/delete-request',
                json={'confirmation_email': user.email.upper()},
                headers=_auth_headers(),
            )

        assert response.status_code == 200

    def test_rejects_mismatched_email(self, client, user):
        """確認メールアドレスが一致しなければ 400 を返すことを確認する。"""
        with patch(AUTH_TARGET, return_value=user):
            response = client.post(
                '/me/delete-request',
                json={'confirmation_email': 'wrong@example.com'},
                headers=_auth_headers(),
            )

        assert response.status_code == 400
        assert not AccountDeletionRequest.objects.filter(user=user).exists()

    def test_rejects_when_already_scheduled(self, client, user):
        """すでに削除予約中なら 400 を返すことを確認する。"""
        token = create_deletion_request(user)
        schedule_deletion(user, verify_deletion_token(token, user))

        with patch(AUTH_TARGET, return_value=user), patch(EMAIL_TARGET):
            response = client.post(
                '/me/delete-request',
                json={'confirmation_email': user.email},
                headers=_auth_headers(),
            )

        assert response.status_code == 400

    def test_throttles_rapid_resend(self, client, user):
        """直近送信から間隔内の再送は 429 を返すことを確認する。"""
        create_deletion_request(user)

        with patch(AUTH_TARGET, return_value=user), patch(EMAIL_TARGET):
            response = client.post(
                '/me/delete-request',
                json={'confirmation_email': user.email},
                headers=_auth_headers(),
            )

        assert response.status_code == 429
        assert AccountDeletionAuditLog.objects.filter(
            user_id_text=str(user.id), event_type=AccountDeletionAuditLog.RATE_LIMITED
        ).exists()

    def test_invalidates_request_when_email_fails(self, client, user):
        """メール送信に失敗したら発行トークンを無効化し、再送制限も残さないことを確認する。"""
        with (
            patch(AUTH_TARGET, return_value=user),
            patch(EMAIL_TARGET, side_effect=RuntimeError('smtp down')),
        ):
            response = client.post(
                '/me/delete-request',
                json={'confirmation_email': user.email},
                headers=_auth_headers(),
            )

        assert response.status_code == 400
        # 使用可能なトークンが残っていない
        assert not AccountDeletionRequest.objects.filter(
            user=user, used_at__isnull=True, invalidated_at__isnull=True
        ).exists()
        # 再送制限も残らず、すぐに再試行できる
        assert seconds_until_resend_allowed(user) == 0


class TestAccountDeletionApiDeleteConfirm:
    def test_validate_accepts_current_valid_token(self, client, user):
        """表示前検証で有効なトークンを受け付け、削除予約はしないことを確認する。"""
        token = create_deletion_request(user)

        with patch(AUTH_TARGET, return_value=user):
            response = client.post(
                '/me/delete-confirm/validate', json={'token': token}, headers=_auth_headers()
            )

        assert response.status_code == 200
        assert response.json()['valid'] is True
        user.refresh_from_db()
        assert user.deletion_scheduled_for is None

    def test_validate_rejects_token_issued_for_other_user(self, client, user, db):
        """表示前検証で別ユーザー向けトークンは 403 を返すことを確認する。"""
        other = User.objects.create_user(
            email='other-validate@example.com', password='x', email_verified=True
        )
        token = create_deletion_request(user)

        with patch(AUTH_TARGET, return_value=other):
            response = client.post(
                '/me/delete-confirm/validate', json={'token': token}, headers=_auth_headers()
            )

        assert response.status_code == 403
        user.refresh_from_db()
        assert user.deletion_scheduled_for is None

    def test_validate_rejects_expired_token(self, client, user):
        """表示前検証で期限切れトークンは 404 を返すことを確認する。"""
        token = create_deletion_request(user)
        AccountDeletionRequest.objects.filter(user=user).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )

        with patch(AUTH_TARGET, return_value=user):
            response = client.post(
                '/me/delete-confirm/validate', json={'token': token}, headers=_auth_headers()
            )

        assert response.status_code == 404
        user.refresh_from_db()
        assert user.deletion_scheduled_for is None

    def test_validate_rejects_used_token_before_wrong_user(self, client, user, db):
        """使用済みトークンは別ユーザーで開いても 403 ではなく 404 を返すことを確認する。"""
        other = User.objects.create_user(
            email='other-used@example.com', password='x', email_verified=True
        )
        token = create_deletion_request(user)
        AccountDeletionRequest.objects.filter(user=user).update(used_at=timezone.now())

        with patch(AUTH_TARGET, return_value=other):
            response = client.post(
                '/me/delete-confirm/validate', json={'token': token}, headers=_auth_headers()
            )

        assert response.status_code == 404
        user.refresh_from_db()
        assert user.deletion_scheduled_for is None

    def test_schedules_deletion_without_purging(self, client, user):
        """確認 POST で予約状態にし、物理削除はしないことを確認する。"""
        token = create_deletion_request(user)

        with patch(AUTH_TARGET, return_value=user), patch(EMAIL_TARGET):
            response = client.post(
                '/me/delete-confirm', json={'token': token}, headers=_auth_headers()
            )

        assert response.status_code == 200
        assert response.json()['deletion_scheduled_for']
        user.refresh_from_db()
        assert user.deletion_scheduled_for is not None
        assert User.objects.filter(id=user.id).exists()

    def test_requires_authentication(self, client, user):
        """ログインしていなければ確認 POST を拒否することを確認する。"""
        token = create_deletion_request(user)

        # authenticate を patch せず、無効トークンで未認証扱いにする
        response = client.post('/me/delete-confirm', json={'token': token}, headers=_auth_headers())

        assert response.status_code == 401
        user.refresh_from_db()
        assert user.deletion_scheduled_for is None

    def test_rejects_token_issued_for_other_user(self, client, user, db):
        """別ユーザーのトークンでログイン中ユーザーを削除予約できないことを確認する。"""
        other = User.objects.create_user(
            email='attacker@example.com', password='x', email_verified=True
        )
        token = create_deletion_request(user)

        with patch(AUTH_TARGET, return_value=other):
            response = client.post(
                '/me/delete-confirm', json={'token': token}, headers=_auth_headers()
            )

        assert response.status_code == 403
        user.refresh_from_db()
        assert user.deletion_scheduled_for is None

    def test_rejects_invalid_token(self, client, user):
        """存在しないトークンでは 400 を返すことを確認する。"""
        with patch(AUTH_TARGET, return_value=user):
            response = client.post(
                '/me/delete-confirm', json={'token': 'missing'}, headers=_auth_headers()
            )

        assert response.status_code == 400


class TestAccountDeletionApiDeleteCancel:
    def test_cancels_scheduled_deletion(self, client, user):
        """予約中ユーザーのキャンセルで予約を解除することを確認する。"""
        token = create_deletion_request(user)
        schedule_deletion(user, verify_deletion_token(token, user))

        with patch(AUTH_TARGET, return_value=user):
            response = client.post('/me/delete-cancel', json={}, headers=_auth_headers())

        assert response.status_code == 200
        user.refresh_from_db()
        assert user.deletion_scheduled_for is None

    def test_rejects_when_not_scheduled(self, client, user):
        """予約中でないユーザーのキャンセルは 400 を返すことを確認する。"""
        with patch(AUTH_TARGET, return_value=user):
            response = client.post('/me/delete-cancel', json={}, headers=_auth_headers())

        assert response.status_code == 400


class TestAccountDeletionApiGetCurrentUser:
    def test_me_exposes_scheduled_for(self, client, user):
        """/me が削除予定日時を返し、警告バーが参照できることを確認する。"""
        token = create_deletion_request(user)
        schedule_deletion(user, verify_deletion_token(token, user))

        with patch(AUTH_TARGET, return_value=user):
            response = client.get('/me', headers=_auth_headers())

        assert response.status_code == 200
        assert response.json()['deletion_scheduled_for'] is not None

    def test_patch_me_preserves_scheduled_for(self, client, user):
        """予約中にプロフィール更新しても予約日時が返り、警告バーが消えないことを確認する。"""
        token = create_deletion_request(user)
        schedule_deletion(user, verify_deletion_token(token, user))

        with patch(AUTH_TARGET, return_value=user):
            response = client.patch(
                '/me', json={'full_name': 'Renamed'}, headers=_auth_headers()
            )

        assert response.status_code == 200
        assert response.json()['deletion_scheduled_for'] is not None

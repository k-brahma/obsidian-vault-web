"""`core.settings` の vault 関連ガードを検証する。

設定ミスで気づかないまま動き続けるのが一番まずいので、起動時に落ちること
そのものを確かめる。
"""

import pytest
from django.core.exceptions import ImproperlyConfigured

from core.settings import (
    ensure_atomic_requests_is_disabled,
    ensure_local_repos_are_not_allowed_in_production,
)


class TestEnsureLocalReposAreNotAllowedInProduction:
    def test_raises_when_enabled_in_production(self):
        """本番でローカルパス許可が有効なら起動を止めることを確認する。

        有効だと ``repo_url`` にサーバ内の任意パスを入れて、git 経由で中身を
        読めてしまう。
        """
        with pytest.raises(ImproperlyConfigured, match='VAULT_ALLOW_LOCAL_REPOS'):
            ensure_local_repos_are_not_allowed_in_production('PROD', True)

    def test_is_case_insensitive_about_the_env_name(self):
        """``prod`` のような小文字表記でも止めることを確認する。"""
        with pytest.raises(ImproperlyConfigured):
            ensure_local_repos_are_not_allowed_in_production('prod', True)

    @pytest.mark.parametrize(
        'env,allow_local',
        [('PROD', False), ('DEV', True), ('DEV', False), ('', True)],
    )
    def test_allows_every_other_combination(self, env, allow_local):
        """本番以外、または無効なら起動を妨げないことを確認する。"""
        assert ensure_local_repos_are_not_allowed_in_production(env, allow_local) is None


class TestEnsureAtomicRequestsIsDisabled:
    """``ATOMIC_REQUESTS`` が vault のロック設計を壊すことを起動時に止める。"""

    def test_raises_when_enabled_on_any_connection(self):
        """1 つでも有効な接続があれば起動を止めることを確認する。

        有効だとリクエスト全体がさらに外側の transaction に包まれ、
        ``on_commit`` の実削除がユーザーロック解放後まで遅れて排他が破れる。
        """
        databases = {
            'default': {'ATOMIC_REQUESTS': False},
            'replica': {'ATOMIC_REQUESTS': True},
        }

        with pytest.raises(ImproperlyConfigured, match='replica'):
            ensure_atomic_requests_is_disabled(databases)

    @pytest.mark.parametrize(
        'databases',
        [
            {'default': {'ATOMIC_REQUESTS': False}},
            {'default': {}},
            {},
            None,
        ],
    )
    def test_allows_disabled_configurations(self, databases):
        """無効・未設定なら起動を妨げないことを確認する。"""
        assert ensure_atomic_requests_is_disabled(databases) is None

    def test_the_projects_own_settings_pass(self, settings):
        """このプロジェクトの実設定が条件を満たしていることを確認する。"""
        assert ensure_atomic_requests_is_disabled(settings.DATABASES) is None

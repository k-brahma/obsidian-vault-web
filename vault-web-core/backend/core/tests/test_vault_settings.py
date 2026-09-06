"""`core.settings` の vault 関連ガードを検証する。

設定ミスで気づかないまま動き続けるのが一番まずいので、起動時に落ちること
そのものを確かめる。
"""

import pytest
from django.core.exceptions import ImproperlyConfigured

from core.settings import ensure_local_repos_are_not_allowed_in_production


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

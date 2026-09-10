from django.conf import settings
from django.test import override_settings
from django.urls.resolvers import RegexPattern, URLResolver

from core.urls import (
    api,
    debug_media_urlpatterns,
    get_api_schema_urls,
    private_media_forbidden,
    urlpatterns,
)


class TestCoreUrlsPrivateMedia:
    def _resolve(self, path):
        """開発用の media 配信パターンだけで path を解決する。"""
        with override_settings(DEBUG=True):
            resolver = URLResolver(RegexPattern(r'^/'), debug_media_urlpatterns())
        return resolver.resolve(path)

    def test_private_media_is_not_served_in_debug(self):
        """DEBUG でも MEDIA_ROOT/private/ 配下は 404 view に落ちることを確認する。"""
        match = self._resolve('/media/private/chat_audio/1/2/3.mp3')

        assert match.func is private_media_forbidden

    def test_other_media_is_still_served_in_debug(self):
        """private/ 以外の media は従来どおり開発用 static 配信に届くことを確認する。"""
        match = self._resolve('/media/avatars/x.png')

        assert match.func is not private_media_forbidden
        assert match.func.__module__ == 'django.views.static'

    def test_private_media_view_returns_404(self, rf):
        """404 view は本文なしの 404 を返すことを確認する。"""
        response = private_media_forbidden(rf.get('/media/private/x.mp3'))

        assert response.status_code == 404

    def test_media_is_not_served_without_debug(self, client):
        """DEBUG=False（テスト既定）では media URL 自体が登録されていないことを確認する。"""
        assert client.get('/media/private/x.mp3').status_code == 404
        assert client.get('/media/avatars/x.png').status_code == 404


class TestCoreUrlsApi:
    def test_api_imports_with_current_django_ninja_signature(self):
        """現在の django-ninja で API 初期化が import できる。"""
        assert api.version == '1.0.0'

    @override_settings(DEBUG=True, ENV='DEV')
    def test_api_schema_urls_are_enabled_in_development(self):
        """開発環境では API docs と OpenAPI schema を公開する。"""
        assert get_api_schema_urls() == {
            'docs_url': '/docs',
            'openapi_url': '/openapi.json',
        }

    @override_settings(DEBUG=False, ENV='PROD')
    def test_api_schema_urls_are_disabled_in_production(self):
        """本番環境では API docs と OpenAPI schema を公開しない。"""
        assert get_api_schema_urls() == {'docs_url': None, 'openapi_url': None}

    @override_settings(DEBUG=True, ENV='PROD')
    def test_api_schema_urls_are_disabled_when_env_is_production(self):
        """DEBUG が誤って有効でも ENV=PROD なら公開しない。"""
        assert get_api_schema_urls() == {'docs_url': None, 'openapi_url': None}

    def test_health_check_returns_ok(self, client):
        """healthcheck endpoint が DB に依存せず応答する。"""
        response = client.get('/health/')

        assert response.status_code == 200
        assert response.json() == {'status': 'ok'}


class TestCoreUrlsAdmin:
    def test_admin_url_is_not_registered(self):
        """Django admin の URL を公開しない。"""
        assert all(str(pattern.pattern) != 'admin/' for pattern in urlpatterns)

    def test_admin_app_is_not_installed(self):
        """Django admin 自体を有効化しない。"""
        assert 'django.contrib.admin' not in settings.INSTALLED_APPS

    def test_admin_login_url_returns_not_found(self, client):
        """既知の admin login URL が 404 になる。"""
        response = client.get('/admin/login/?next=/admin/')

        assert response.status_code == 404

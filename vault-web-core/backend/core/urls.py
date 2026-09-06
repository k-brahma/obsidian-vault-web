"""
URL configuration for vault-web project.
"""

from django.conf import settings
from django.conf.urls.static import static
from django.http import JsonResponse
from django.urls import path
from ninja import NinjaAPI

from accounts.api.api import router as accounts_router
from accounts.api.mfa_api import router as mfa_router
from vault.api import router as vault_router


def get_api_schema_urls():
    """API docs と OpenAPI schema の公開 URL を環境から決める。"""
    if settings.DEBUG and settings.ENV.upper() != 'PROD':
        return {'docs_url': '/docs', 'openapi_url': '/openapi.json'}

    return {'docs_url': None, 'openapi_url': None}


api = NinjaAPI(
    title='VaultWeb API',
    version='1.0.0',
    description='API for VaultWeb - Obsidian vault browser, quick capture and AI concierge',
    **get_api_schema_urls(),
)


def health_check(request):
    """コンテナ healthcheck 用の軽量 endpoint を返す。"""
    return JsonResponse({'status': 'ok'})


# Register routers
api.add_router('/auth/', accounts_router)
api.add_router('/auth/mfa/', mfa_router)
api.add_router('/vault/', vault_router)

urlpatterns = [
    path('health/', health_check, name='health-check'),
    path('api/', api.urls),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)

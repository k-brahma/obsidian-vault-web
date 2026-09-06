"""
URL configuration for vault-web project.
"""

import math

from django.conf import settings
from django.conf.urls.static import static
from django.http import JsonResponse
from django.urls import path
from ninja import NinjaAPI
from ninja.errors import Throttled

from accounts.api.api import router as accounts_router
from accounts.api.mfa_api import router as mfa_router
from vault.api import router as vault_router

#: レート制限に掛かったときの定型メッセージ。
#:
#: ninja の既定は "Too many requests." のような英文で、待ち時間まで載る。
#: frontend はエラーを ``detail`` の文字列で分岐・表示するため、他のエラーと
#: 同じ形の短い定型文にそろえる（表示の日本語化は frontend 側の責務）。
THROTTLED_DETAIL = 'too many requests'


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


@api.exception_handler(Throttled)
def throttled_handler(request, exc):
    """429 の本文を ``{"detail": "too many requests"}`` にそろえ、待ち時間を返す。

    ``Retry-After``（秒）を付けるのは、クライアントが闇雲に再試行しなくて
    済むようにするため。**切り上げる**（切り捨てると、指示どおり待ったのに
    まだ 429 が返る）。
    """
    response = api.create_response(request, {'detail': THROTTLED_DETAIL}, status=429)
    wait = getattr(exc, 'wait', None)
    if wait:
        response['Retry-After'] = str(max(1, math.ceil(wait)))
    return response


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

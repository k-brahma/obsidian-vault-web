"""
Django settings for obsidian-vault-web.
"""

import re
from datetime import timedelta
from pathlib import Path

from decouple import config
from django.core.exceptions import ImproperlyConfigured

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config('SECRET_KEY')
# SECRET_KEY_FALLBACKS is intentionally unused for now.
# If key rotation becomes necessary later, re-enable this and parse the
# env var as a comma-separated list.
# SECRET_KEY_FALLBACKS = config(
#     'SECRET_KEY_FALLBACKS',
#     default='',
#     cast=lambda v: [s.strip() for s in v.split(',') if s.strip()],
# )

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = config('DEBUG', default=True, cast=bool)

FIELD_ENCRYPTION_KEY = config('FIELD_ENCRYPTION_KEY', default='')
FIELD_ENCRYPTION_KEY_FALLBACKS = config(
    'FIELD_ENCRYPTION_KEY_FALLBACKS',
    default='',
    cast=lambda v: [s.strip() for s in v.split(',') if s.strip()],
)
FIELD_ENCRYPTION_KEYS = [FIELD_ENCRYPTION_KEY, *FIELD_ENCRYPTION_KEY_FALLBACKS]
if not FIELD_ENCRYPTION_KEY:
    raise ImproperlyConfigured('FIELD_ENCRYPTION_KEY must be set')

ALLOWED_HOSTS = config(
    'ALLOWED_HOSTS', default='localhost,127.0.0.1', cast=lambda v: [s.strip() for s in v.split(',')]
)


# Application definition

INSTALLED_APPS = [
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'corsheaders',
    'ninja',
    'ninja_jwt',
    'ninja_jwt.token_blacklist',
    'accounts',
    'vault',
    'django_cleanup.apps.CleanupConfig',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'core.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'core.wsgi.application'


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

DATABASES = {
    'default': {
        'ENGINE': config('DB_ENGINE', default='django.db.backends.postgresql'),
        'NAME': config('DB_NAME', default='vaultweb_dev'),
        'USER': config('DB_USER', default='vaultwebuser'),
        'PASSWORD': config('DB_PASSWORD', default='devpassword123'),
        'HOST': config('DB_HOST', default='localhost'),
        'PORT': config('DB_PORT', default='5432'),
    }
}


# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'Asia/Tokyo'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Media files
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Custom User Model
AUTH_USER_MODEL = 'accounts.CustomUser'

# CORS settings
CORS_ALLOWED_ORIGINS = config(
    'CORS_ALLOWED_ORIGINS',
    default='http://localhost:5173',
    cast=lambda v: [s.strip() for s in v.split(',')],
)
CORS_ALLOW_CREDENTIALS = True

# CSRF settings
CSRF_TRUSTED_ORIGINS = config(
    'CORS_ALLOWED_ORIGINS',
    default='http://localhost:5173',
    cast=lambda v: [s.strip() for s in v.split(',')],
)

# JWT Settings
NINJA_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(
        minutes=config('JWT_ACCESS_TOKEN_LIFETIME_MINUTES', default=60, cast=int)
    ),
    'REFRESH_TOKEN_LIFETIME': timedelta(
        days=config('JWT_REFRESH_TOKEN_LIFETIME_DAYS', default=7, cast=int)
    ),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'AUTH_HEADER_TYPES': ('Bearer',),
}

# Web refresh tokens are issued as server-managed httpOnly cookies. Mobile
# clients keep using the response body refresh token through Capacitor storage.
REFRESH_COOKIE_NAME = config('REFRESH_COOKIE_NAME', default='refresh_token')
REFRESH_COOKIE_PATH = config('REFRESH_COOKIE_PATH', default='/api/auth/')
REFRESH_COOKIE_SAMESITE = config('REFRESH_COOKIE_SAMESITE', default='Strict')

# Celery Configuration
CELERY_BROKER_URL = config('CELERY_BROKER_URL', default='redis://localhost:6379/0')
CELERY_RESULT_BACKEND = config('CELERY_RESULT_BACKEND', default='redis://localhost:6379/0')
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE

# Email Configuration
# Use ENV variable to determine email backend
ENV = config('ENV', default='DEV')
if ENV == 'PROD':
    EMAIL_SERVICE_PROVIDER = config('EMAIL_SERVICE_PROVIDER', default='amazon_ses').lower()
else:
    EMAIL_SERVICE_PROVIDER = config('EMAIL_SERVICE_PROVIDER', default='console').lower()

# Valid anymail providers
ANYMAIL_PROVIDERS = [
    'sendgrid',
    'mailgun',
    'amazon_ses',
    'postmark',
    'mailjet',
    'mandrill',
    'sendinblue',
    'sparkpost',
]

if EMAIL_SERVICE_PROVIDER in ANYMAIL_PROVIDERS:
    # Production: Use anymail with the configured provider
    EMAIL_BACKEND = f'anymail.backends.{EMAIL_SERVICE_PROVIDER}.EmailBackend'

    # Add anymail to installed apps
    if 'anymail' not in INSTALLED_APPS:
        INSTALLED_APPS.append('anymail')

    # Anymail settings
    ANYMAIL = {}
    if EMAIL_SERVICE_PROVIDER == 'sendgrid':
        ANYMAIL['SEND_DEFAULTS'] = {
            'tags': ['vault-web'],
            'track_clicks': True,
            'track_opens': True,
        }
        ANYMAIL['SENDGRID_API_KEY'] = config('SENDGRID_API_KEY', default='')
    elif EMAIL_SERVICE_PROVIDER == 'amazon_ses':
        ses_region = (
            config('AWS_SES_REGION', default='')
            or config('AWS_REGION', default='')
            or config('AWS_DEFAULT_REGION', default='')
        )
        ses_client_params = {}
        ses_access_key_id = config('AWS_SES_ACCESS_KEY_ID', default='')
        ses_secret_access_key = config('AWS_SES_SECRET_ACCESS_KEY', default='')
        ses_session_token = config('AWS_SES_SESSION_TOKEN', default='')

        if ses_region:
            ses_client_params['region_name'] = ses_region
        if ses_access_key_id:
            ses_client_params['aws_access_key_id'] = ses_access_key_id
        if ses_secret_access_key:
            ses_client_params['aws_secret_access_key'] = ses_secret_access_key
        if ses_session_token:
            ses_client_params['aws_session_token'] = ses_session_token

        ses_configuration_set = config('AWS_SES_CONFIGURATION_SET_NAME', default='')
        if ses_client_params:
            ANYMAIL['AMAZON_SES_CLIENT_PARAMS'] = ses_client_params
        if ses_configuration_set:
            ANYMAIL['AMAZON_SES_CONFIGURATION_SET_NAME'] = ses_configuration_set
else:
    # Development: Use console or SMTP backend
    EMAIL_BACKEND = config(
        'EMAIL_BACKEND', default='django.core.mail.backends.console.EmailBackend'
    )
    EMAIL_HOST = config('EMAIL_HOST', default='')
    EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
    EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
    EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
    EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')

DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default='info@example.com')
SERVER_EMAIL = config('SERVER_EMAIL', default=DEFAULT_FROM_EMAIL)
ADMIN_NOTIFICATION_EMAIL = config('ADMIN_NOTIFICATION_EMAIL', default='')

# Google OAuth settings
GOOGLE_CLIENT_ID = config('GOOGLE_CLIENT_ID', default='')
GOOGLE_CLIENT_SECRET = config('GOOGLE_CLIENT_SECRET', default='')
GOOGLE_REDIRECT_URI = config(
    'GOOGLE_REDIRECT_URI', default='http://localhost:5173/auth/google/callback'
)
GOOGLE_ALLOWED_REDIRECT_URIS = config(
    'GOOGLE_ALLOWED_REDIRECT_URIS',
    default=GOOGLE_REDIRECT_URI,
    cast=lambda v: [s.strip() for s in v.split(',') if s.strip()],
)

# Anthropic API
# ANTHROPIC_API_KEY が未設定の場合は CLAUDE_API_KEY にフォールバックする
ANTHROPIC_API_KEY = config('ANTHROPIC_API_KEY', default='') or config('CLAUDE_API_KEY', default='')
ANTHROPIC_MODEL = config('ANTHROPIC_MODEL', default='claude-sonnet-5')
# identity-linked API key の場合に必須（Anthropic Console の workspace id）
ANTHROPIC_WORKSPACE_ID = config('ANTHROPIC_WORKSPACE_ID', default='')

# Frontend URL
FRONTEND_URL = config('FRONTEND_URL', default='http://localhost:5173')
BACKEND_PUBLIC_URL = config('BACKEND_PUBLIC_URL', default='')

# ---------------------------------------------------------------------------
# Vault（Obsidian vault の GitHub リポジトリ）
# ---------------------------------------------------------------------------
# clone 元（SSH）。Deploy Key で read/write する。必須（.env で設定する）
VAULT_REPO_URL = config('VAULT_REPO_URL', default='')
# 開発中は専用 branch、本番は main
VAULT_BRANCH = config('VAULT_BRANCH', default='main')
# コンテナ内の clone 先（compose の volume）
VAULT_CLONE_DIR = config('VAULT_CLONE_DIR', default=str(BASE_DIR / 'vault-data' / 'repo'))
# Deploy Key の秘密鍵パス（compose で read-only マウント）
VAULT_SSH_KEY_PATH = config('VAULT_SSH_KEY_PATH', default='')
# アプリからの commit の author
VAULT_GIT_AUTHOR_NAME = config('VAULT_GIT_AUTHOR_NAME', default='vault-web')
VAULT_GIT_AUTHOR_EMAIL = config('VAULT_GIT_AUTHOR_EMAIL', default='vault-web@localhost')
# GitHub 上でノートを開くためのベース URL（{branch} と {path} を埋める）。
# 未設定なら VAULT_REPO_URL が GitHub のときだけ自動で組み立てる（GitHub 以外なら空 = リンクなし）


def _default_github_blob_url(repo_url: str) -> str:
    pattern = r'^(?:git@github\.com:|https://github\.com/)([^/]+)/([^/]+?)(?:\.git)?/?$'
    match = re.match(pattern, repo_url)
    if not match:
        return ''
    owner, repo = match.groups()
    return f'https://github.com/{owner}/{repo}/blob/{{branch}}/{{path}}?plain=1'


VAULT_GITHUB_BLOB_URL = config('VAULT_GITHUB_BLOB_URL', default='') or _default_github_blob_url(
    VAULT_REPO_URL
)
# クイックメモの保存先フォルダ
VAULT_INBOX_DIR = config('VAULT_INBOX_DIR', default='00_Inbox')
# 検索インデックスの対象外（vault ルート直下のディレクトリ名、カンマ区切り）
VAULT_INDEX_EXCLUDE_DIRS = config(
    'VAULT_INDEX_EXCLUDE_DIRS',
    default='scripts,tmp,logs,config,templates',
    cast=lambda v: [s.strip() for s in v.split(',') if s.strip()],
)

# OpenAI（embedding 専用。回答生成は Anthropic）
OPENAI_API_KEY = config('OPENAI_API_KEY', default='')
OPENAI_EMBEDDING_MODEL = config('OPENAI_EMBEDDING_MODEL', default='text-embedding-3-small')
OPENAI_EMBEDDING_DIMENSIONS = config('OPENAI_EMBEDDING_DIMENSIONS', default=1536, cast=int)

# File Upload Settings
MAX_UPLOAD_SIZE = config('MAX_UPLOAD_SIZE', default=10485760, cast=int)  # 10MB default

# S3 / R2 は使わない（アップロードはアバター程度で、サーバーの volume に置く）。
# クラウドストレージが必要になったら vault-web の USE_S3 ブロックを移植する。

# Logging configuration
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {message}',
            'style': '{',
        },
        'simple': {
            'format': '{levelname} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'level': 'INFO',
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'vault': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}

# ---------------------------------------------------------------------------
# Cache
#
# Used for MFA one-time tokens and rate-limit counters. In production these
# must be shared across all gunicorn workers, so use Redis. Locally and in the
# test suite a single process is enough, so use in-process memory (no Redis
# dependency required to run tests).
# ---------------------------------------------------------------------------
if ENV == 'PROD':
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': config('CACHE_URL', default=CELERY_BROKER_URL),
        }
    }
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'vaultweb-local-cache',
        }
    }

# ---------------------------------------------------------------------------
# Rate limiting (brute-force / abuse protection)
#
# Rates are "<number>/<period>" where period is s, m, h or d, counted per
# client IP. Applied to the sensitive auth endpoints in accounts/api/api.py.
# Enabled by default only in production so local development and the test suite
# are unaffected; an empty value disables throttling for that endpoint. Set the
# env vars to enable/tune throttling in any environment.
# ---------------------------------------------------------------------------
THROTTLE_LOGIN_RATE = config('THROTTLE_LOGIN_RATE', default='10/m' if ENV == 'PROD' else '')
THROTTLE_PASSWORD_RESET_RATE = config(
    'THROTTLE_PASSWORD_RESET_RATE', default='5/h' if ENV == 'PROD' else ''
)
# refresh は正規利用でも定期的に叩かれるため login より緩めに。トークン総当たりではなく
# リプレイ・濫用の抑制が目的。
THROTTLE_REFRESH_RATE = config('THROTTLE_REFRESH_RATE', default='30/m' if ENV == 'PROD' else '')

# ---------------------------------------------------------------------------
# Production security hardening
#
# Only active when ENV=PROD, so local HTTP development and the test suite are
# unaffected. In production the app runs behind nginx, which terminates TLS;
# SECURE_PROXY_SSL_HEADER lets Django trust nginx's X-Forwarded-Proto header so
# it correctly recognises that the original request used HTTPS. Without it the
# "Secure" cookie flags below would suppress cookies and break login.
# Run `python manage.py check --deploy` to validate this section.
# ---------------------------------------------------------------------------
if ENV == 'PROD':
    # Trust the TLS-termination proxy (nginx) for the request scheme.
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

    # Redirect plain HTTP to HTTPS (nginx also does this; defence in depth).
    SECURE_SSL_REDIRECT = config('SECURE_SSL_REDIRECT', default=True, cast=bool)
    # Do not redirect the internal container health check (served over HTTP).
    SECURE_REDIRECT_EXEMPT = [r'^health/?$']

    # Send session and CSRF cookies only over HTTPS.
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    # Keep the session cookie unreadable from JavaScript (XSS mitigation).
    SESSION_COOKIE_HTTPONLY = True

    # HSTS: instruct browsers to always use HTTPS for this site.
    SECURE_HSTS_SECONDS = config('SECURE_HSTS_SECONDS', default=31536000, cast=int)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = config(
        'SECURE_HSTS_INCLUDE_SUBDOMAINS', default=True, cast=bool
    )
    SECURE_HSTS_PRELOAD = config('SECURE_HSTS_PRELOAD', default=True, cast=bool)

    # Block MIME-type sniffing (X-Content-Type-Options: nosniff).
    SECURE_CONTENT_TYPE_NOSNIFF = True

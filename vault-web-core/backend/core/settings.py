"""
Django settings for obsidian-vault-web.
"""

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
DEBUG = config('DEBUG', default=False, cast=bool)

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
# vault の接続設定（repo_url / branch / Deploy Key / 除外ディレクトリなど）は
# ユーザーごとの DB モデル vault.VaultConfig に持つ。サーバ側の設定はこの
# 作業領域だけで、配下に <user.id>/repo（clone）・<user.id>/ssh（鍵）と、
# それらとは別に .locks/<user.id>.lock（排他ロック）を作る。ロックを別階層に
# 置くのは、設定削除で <user.id>/ ごと消したときに保持中のロックファイルが
# 消えて排他が破れるのを防ぐため。
VAULT_DATA_DIR = config('VAULT_DATA_DIR', default=str(BASE_DIR / 'vault-data'))
# clone を許可する git ホスト（カンマ区切り）。repo_url はここに完全一致する
# ホストへの SSH（ユーザーは git、ポート指定なし）だけを受け付ける。任意ホストを
# 許すと POST /config/test/ や POST /sync/ が内部ネットワークへの到達確認
# （SSRF・ポート探索）の道具になるため。
VAULT_ALLOWED_GIT_HOSTS = config(
    'VAULT_ALLOWED_GIT_HOSTS',
    default='github.com,gitlab.com,bitbucket.org,codeberg.org',
    cast=lambda v: [s.strip() for s in v.split(',') if s.strip()],
)
# ローカルパスの clone 元を許すか。tmp_path の bare リポジトリを使うテストのための
# 逃げ道で、通常は False。True にすると git 経由でサーバ内の任意リポジトリを
# 読めてしまうため、本番では起動時に弾く。
VAULT_ALLOW_LOCAL_REPOS = config('VAULT_ALLOW_LOCAL_REPOS', default=False, cast=bool)


def ensure_local_repos_are_not_allowed_in_production(env: str, allow_local: bool) -> None:
    """本番で ``VAULT_ALLOW_LOCAL_REPOS`` が有効なら起動を止める。

    設定ミスで有効になると、``repo_url`` にサーバ内の任意パスを入れて git 経由で
    中身を読めてしまう。「気づかないまま動き続ける」ことを防ぐため、警告ではなく
    起動失敗にする。

    :raises ImproperlyConfigured: 本番で有効になっている場合。
    """
    if env.upper() == 'PROD' and allow_local:
        raise ImproperlyConfigured(
            'VAULT_ALLOW_LOCAL_REPOS must stay disabled in production; '
            'it lets repo_url point at local paths on the server'
        )


ensure_local_repos_are_not_allowed_in_production(ENV, VAULT_ALLOW_LOCAL_REPOS)


def ensure_atomic_requests_is_disabled(databases: dict | None) -> None:
    """``ATOMIC_REQUESTS`` が有効なら起動を止める。

    vault の破壊的な操作は「ユーザーロックを取る → ``transaction.atomic()`` →
    commit で ``on_commit`` の実削除 → ロック解放」の順で直列化している。
    ``ATOMIC_REQUESTS`` を有効にするとリクエスト全体がさらに外側の transaction に
    包まれ、**実削除がロック解放後の commit まで遅れて排他が破れる**。
    気づきにくい壊れ方なので、起動時に落とす。

    :raises ImproperlyConfigured: いずれかの接続で有効になっている場合。
    """
    enabled = sorted(
        alias
        for alias, options in (databases or {}).items()
        if (options or {}).get('ATOMIC_REQUESTS')
    )
    if enabled:
        raise ImproperlyConfigured(
            f'ATOMIC_REQUESTS must stay disabled for {", ".join(enabled)}; '
            'it delays the vault on_commit cleanup past the user lock'
        )


ensure_atomic_requests_is_disabled(DATABASES)

# OpenAI（embedding 専用。回答生成は Anthropic）
OPENAI_API_KEY = config('OPENAI_API_KEY', default='')
OPENAI_EMBEDDING_MODEL = config('OPENAI_EMBEDDING_MODEL', default='text-embedding-3-small')
OPENAI_EMBEDDING_DIMENSIONS = config('OPENAI_EMBEDDING_DIMENSIONS', default=1536, cast=int)

# ElevenLabs（AI コンシェルジュの読み上げ専用）。API キーが空なら読み上げ機能は
# 無効になり、`/api/vault/status/` の ``speech_enabled`` が False になる。
ELEVENLABS_API_KEY = config('ELEVENLABS_API_KEY', default='')
# 声（voice_id）。言語はモデル側が担うので、どの声でも日本語は読める（訛りは
# 声ごとに違う）。既定は無料プランでも API から使える premade の "Sarah"。
# 日本語ネイティブの声（ライブラリ音声。例: "Aya" MXKtCrra8fvlDUbfKUT1）は
# 有料プランでないと API から使えない（402 paid_plan_required）。
# 既定は premade の "Jessica"。無料プランでも使え、ElevenLabs 側で**日本語が検証済み**
# （`GET /v1/voices` の verified_languages）。以前の既定 "Sarah" は日本語未検証だった。
ELEVENLABS_VOICE_ID = config('ELEVENLABS_VOICE_ID', default='cgSgspJ2msm6clMCkdW9')
# 読み上げ（1 回で合成する用途）のモデル。日本語の読み違いはモデルで決まり、
# eleven_v3 は原稿との一致率 100%、eleven_multilingual_v2 は 95.2% だった
# （2026-09-11 実測。「応答」を "えいたい"、「通話」を "どうが" と読む）。
ELEVENLABS_MODEL_ID = config('ELEVENLABS_MODEL_ID', default='eleven_v3')
# 音声対話（Agent）の TTS モデル。読み上げとは**別の値**が要る。Agent が受け付ける
# のは turbo / flash / multilingual / v3_conversational で、素の eleven_v3 は入らない。
ELEVENLABS_AGENT_TTS_MODEL = config(
    'ELEVENLABS_AGENT_TTS_MODEL', default='eleven_v3_conversational'
)
# 1 発言あたりの読み上げ文字数の上限（文字数課金の暴走防止。超えた分は文末で切る）
ELEVENLABS_MAX_CHARS = config('ELEVENLABS_MAX_CHARS', default=2000, cast=int)

# ---------------------------------------------------------------------------
# 音声対話（ElevenLabs Agents / Conversational AI。API_CONTRACT §5b）
#
# 読み上げ（TTS）と違い、こちらは ElevenLabs 側の Agent が音声認識・LLM・発話を
# すべて担う。backend は「接続トークンを渡す」ことと「Agent の検索ツールの
# Webhook を受ける」ことしかしない。3 つの値（API キー・Agent ID・共有秘密）が
# そろって初めて有効になり、`/api/vault/status/` の ``voice_enabled`` が True に
# なる。Agent・ツール・secret は `manage.py setup_voice_agent` で作る。
# ---------------------------------------------------------------------------
# `manage.py setup_voice_agent` が作成した Agent の ID（agent_...）。
ELEVENLABS_AGENT_ID = config('ELEVENLABS_AGENT_ID', default='')
# Webhook の共有秘密。ElevenLabs の workspace secret に同じ値を登録し、Agent は
# これを ``X-Vault-Tool-Secret`` ヘッダで送る。JWT を持たない Webhook が
# 「呼び出し元は本当に ElevenLabs か」を確かめる唯一の材料なので、推測不能な
# 値にする。生成例:
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
VOICE_TOOL_SECRET = config('VOICE_TOOL_SECRET', default='')
# 使い捨て ``vault_session`` の有効期間（分）。Webhook はこのトークンだけで
# 「誰の vault か」を決めるので、会話 1 回分より少し長い程度に留める。
VOICE_SESSION_TTL_MINUTES = config('VOICE_SESSION_TTL_MINUTES', default=30, cast=int)
# Webhook が Agent に返すノート件数と 1 件あたりの抜粋文字数。読み上げ前提なので
# 多すぎても聞けないうえ、Agent の LLM のトークン課金にも効く。
VOICE_TOOL_RESULT_LIMIT = config('VOICE_TOOL_RESULT_LIMIT', default=5, cast=int)
VOICE_TOOL_EXCERPT_CHARS = config('VOICE_TOOL_EXCERPT_CHARS', default=400, cast=int)
# Agent が使う LLM（ElevenLabs 側の課金に乗る）。安く速いものを既定にする。
VOICE_AGENT_LLM = config('VOICE_AGENT_LLM', default='gemini-2.5-flash')
# Agent の 1 回の返答のトークン上限。本文の長さは system prompt で指示し、これは
# 暴走したときの保険（LLM のトークン課金の上限にもなる）。以前の既定 400 では、
# gemini-2.5-flash の思考トークンがこの枠を食い、話す文が 30 字ほどで切れた
# （2026-10-09 の会話記録で出力 396/400）。
VOICE_AGENT_MAX_TOKENS = config('VOICE_AGENT_MAX_TOKENS', default=1500, cast=int)
# Agent の LLM が答える前に考えるトークン数（Gemini 2.5 系の thinking）。0 で考えない。
# 思考は出力トークンの枠を使うので、短い会話の返答では切れる原因にしかならない。
VOICE_AGENT_THINKING_BUDGET = config('VOICE_AGENT_THINKING_BUDGET', default=0, cast=int)
# 利用者が黙っているときに Agent が「まだいらっしゃいますか」と呼びかけるまでの秒数。
# ElevenLabs の既定 7 秒だと、考えている間や「中断」中に何度も呼びかけてくる。
VOICE_TURN_TIMEOUT_SECONDS = config('VOICE_TURN_TIMEOUT_SECONDS', default=300, cast=int)
# 利用者の無音がこの秒数続いたら ElevenLabs 側で会話を終える（-1 で無効）。会話は
# 分単位の課金なので、タブを開いたまま席を外しても分数が減り続けないようにする。
VOICE_SILENCE_END_CALL_SECONDS = config('VOICE_SILENCE_END_CALL_SECONDS', default=90, cast=int)
# 1 回の会話の上限（秒）。ElevenLabs の会話は分単位の課金なので、切り忘れた
# タブが延々と課金され続けないように Agent 側の上限として設定する。
VOICE_MAX_DURATION_SECONDS = config('VOICE_MAX_DURATION_SECONDS', default=300, cast=int)

# File Upload Settings
MAX_UPLOAD_SIZE = config('MAX_UPLOAD_SIZE', default=10485760, cast=int)  # 10MB default

# アバター等の通常の media は S3 / R2 を使わず、サーバーの volume に置く。
#
# AI コンシェルジュの読み上げ音声（vault の内容から生成されるので非公開）は
# ``vault_audio`` エイリアス経由で保存する。既定は MEDIA_ROOT/private/ 配下の
# ローカル保存（DEBUG の media 配信からも除外する。core/urls.py 参照）。
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    'vault_audio': {'BACKEND': 'vault.storage.PrivateMediaStorage'},
}

USE_R2_MEDIA = config('USE_R2_MEDIA', default=False, cast=bool)
R2_ACCOUNT_ID = config('R2_ACCOUNT_ID', default='')
R2_ACCESS_KEY_ID = config('R2_ACCESS_KEY_ID', default='')
R2_SECRET_ACCESS_KEY = config('R2_SECRET_ACCESS_KEY', default='')
R2_ENDPOINT_URL = config('R2_ENDPOINT_URL', default='') or (
    f'https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com' if R2_ACCOUNT_ID else ''
)
R2_REGION_NAME = config('R2_REGION_NAME', default='auto')
R2_ADDRESSING_STYLE = config('R2_ADDRESSING_STYLE', default='path')
R2_MEDIA_BUCKET_NAME = config('R2_MEDIA_BUCKET_NAME', default='')
R2_VAULT_AUDIO_LOCATION = config('R2_VAULT_AUDIO_LOCATION', default='private/audio')
if USE_R2_MEDIA:
    if not (R2_MEDIA_BUCKET_NAME and R2_ENDPOINT_URL):
        raise ImproperlyConfigured(
            'USE_R2_MEDIA requires R2_MEDIA_BUCKET_NAME and R2_ACCOUNT_ID (or R2_ENDPOINT_URL)'
        )
    STORAGES['vault_audio'] = {'BACKEND': 'vault.storage.R2VaultAudioStorage'}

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
# vault の設定系のうち外部へ出ていく操作（Deploy Key 生成・接続テスト）。鍵生成の
# 連打と、ls-remote を使った到達性の総当たりを抑える。
THROTTLE_VAULT_CONFIG_RATE = config(
    'THROTTLE_VAULT_CONFIG_RATE', default='10/m' if ENV == 'PROD' else ''
)
# 同期は git fetch と再インデックスを伴い重い。正規利用でも押されるので緩め。
THROTTLE_VAULT_SYNC_RATE = config(
    'THROTTLE_VAULT_SYNC_RATE', default='6/m' if ENV == 'PROD' else ''
)
# クイックメモは commit と push を伴い、リモートに履歴を残す。
THROTTLE_VAULT_CAPTURE_RATE = config(
    'THROTTLE_VAULT_CAPTURE_RATE', default='10/m' if ENV == 'PROD' else ''
)
# チャット送信は Anthropic の課金につながるため、暴走を止める意味で上限を置く。
THROTTLE_VAULT_CHAT_RATE = config(
    'THROTTLE_VAULT_CHAT_RATE', default='20/m' if ENV == 'PROD' else ''
)
# 読み上げは ElevenLabs の文字数課金につながるため、チャットと同じ上限を置く。
THROTTLE_VAULT_SPEECH_RATE = config(
    'THROTTLE_VAULT_SPEECH_RATE', default='20/m' if ENV == 'PROD' else ''
)
# 音声対話の開始は ElevenLabs Agent の分単位課金につながる。1 回の会話ごとに
# 1 度しか呼ばれない endpoint なので、読み上げより厳しめでよい。
THROTTLE_VAULT_VOICE_RATE = config(
    'THROTTLE_VAULT_VOICE_RATE', default='10/m' if ENV == 'PROD' else ''
)
# 残クレジットの参照は ElevenLabs を読むだけで課金されないが、キャッシュしないので
# 呼ばれた回数だけ外へ出ていく。画面は会話の前後に叩くため、他より緩めにする。
THROTTLE_VAULT_CREDITS_RATE = config(
    'THROTTLE_VAULT_CREDITS_RATE', default='30/m' if ENV == 'PROD' else ''
)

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

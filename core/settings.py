import os
import sys
from datetime import timedelta

IS_PRODUCTION = os.getenv("IS_PRODUCTION", 'False').lower() in ('1', 'true', 't', 'yes', 'y')

if IS_PRODUCTION:
    from .conf.production.settings import *  # noqa: F401, F403
else:
    from .conf.development.settings import *  # noqa: F401, F403

# Application definition
INSTALLED_APPS = [
    'django.contrib.humanize',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # required by all-auth
    'django.contrib.sites',
    'allauth',
    'allauth.account',
    'allauth.socialaccount',

    # providers all-auth
    # https://django-allauth.readthedocs.io/en/latest/installation.html
    'allauth.socialaccount.providers.google',

    # Third-party apps
    'corsheaders',
    'rest_framework',
    'rest_framework_simplejwt',
    'django_filters',
    'drf_spectacular',

    # Project apps
    'apps.contas',
    'apps.arandu',
]

# Centralized middleware (dev and prod stay consistent)
# LocaleMiddleware sits after SessionMiddleware; CorsMiddleware sits before CommonMiddleware.
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

# Django REST Framework
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_PAGINATION_CLASS': 'core.pagination.AranduPagination',
    'PAGE_SIZE': 12,
    'DEFAULT_FILTER_BACKENDS': (
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
        'rest_framework.filters.OrderingFilter',
    ),
    'DEFAULT_THROTTLE_CLASSES': (
        'rest_framework.throttling.ScopedRateThrottle',
    ),
    'DEFAULT_THROTTLE_RATES': {
        'login': '10/min',
        'password_reset': '5/hour',
        'public_catalog': '60/min',
    },
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
}

# SimpleJWT
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=60),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': False,
    'BLACKLIST_AFTER_ROTATION': False,
    'AUTH_HEADER_TYPES': ('Bearer',),
}

# OpenAPI / Swagger (drf-spectacular)
SPECTACULAR_SETTINGS = {
    'TITLE': 'Arandu - Saber Digital API',
    'DESCRIPTION': (
        'API REST da Biblioteca Virtual Escolar em PDF do Colégio Estadual '
        'de Tempo Integral Paulo José de Oliveira.'
    ),
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'SERVE_PERMISSIONS': ['rest_framework.permissions.AllowAny'],
    'COMPONENT_SPLIT_REQUEST': True,
}

# CORS headers exposed to the frontend (e.g. PDF download filename and streaming progress)
CORS_EXPOSE_HEADERS = ['Content-Disposition', 'Content-Length']

# URL base do Frontend (usada para montar links nos e-mails transacionais e callback OAuth)
FRONTEND_URL = os.getenv('FRONTEND_URL', 'http://localhost:5173').rstrip('/')

# Disponibiliza URLs do frontend e nome da escola nos templates Django/allauth
_ARANDU_CTX = 'apps.contas.context_processors.arandu_template_context'
if 'TEMPLATES' in globals() and TEMPLATES:  # noqa: F405
    _ctx_list = TEMPLATES[0].setdefault('OPTIONS', {}).setdefault('context_processors', [])  # noqa: F405
    if _ARANDU_CTX not in _ctx_list:
        _ctx_list.append(_ARANDU_CTX)

# Google OAuth 2.0 via django-allauth (vinculado exclusivamente a contas escolares cadastradas)
GOOGLE_OAUTH_CLIENT_ID = os.getenv('GOOGLE_OAUTH_CLIENT_ID', '').strip()
GOOGLE_OAUTH_CLIENT_SECRET = os.getenv('GOOGLE_OAUTH_CLIENT_SECRET', '').strip()
ACCOUNT_DEFAULT_HTTP_PROTOCOL = os.getenv(
    'ACCOUNT_DEFAULT_HTTP_PROTOCOL',
    'https' if IS_PRODUCTION else 'http',
)
ACCOUNT_EMAIL_SUBJECT_PREFIX = '[Arandu Livros] '
SOCIALACCOUNT_ADAPTER = 'apps.contas.adapters.AranduSocialAccountAdapter'
SOCIALACCOUNT_LOGIN_ON_GET = True
SOCIALACCOUNT_AUTO_SIGNUP = False
LOGIN_REDIRECT_URL = '/api/auth/oauth/callback/'

SOCIALACCOUNT_PROVIDERS = {
    'google': {
        'SCOPE': ['profile', 'email'],
        'AUTH_PARAMS': {
            'access_type': 'online',
            'prompt': 'select_account',
        },
        'OAUTH_PKCE_ENABLED': True,
    }
}
if GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET:
    SOCIALACCOUNT_PROVIDERS['google']['APP'] = {
        'client_id': GOOGLE_OAUTH_CLIENT_ID,
        'secret': GOOGLE_OAUTH_CLIENT_SECRET,
        'key': '',
    }

# Validadores de senha garantidos em dev e prod
if 'AUTH_PASSWORD_VALIDATORS' not in globals():
    AUTH_PASSWORD_VALIDATORS = [
        {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
        {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 6}},
        {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
        {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
    ]

# Media & Private Media (PDFs are stored in PRIVATE_MEDIA_ROOT and NEVER exposed via MEDIA_URL)
MEDIA_URL = '/media/'
MEDIA_ROOT = os.path.join(BASE_DIR, 'media')  # noqa: F405
PRIVATE_MEDIA_ROOT = os.path.join(BASE_DIR, 'private_media')  # noqa: F405

# Object Storage S3-compatível (MinIO local ou AWS S3 em produção)
# Durante `manage.py test`, usa storage local temporário por padrão (testes S3 usam @override_settings).
RUNNING_TESTS = 'test' in sys.argv
USE_S3_STORAGE = (
    not RUNNING_TESTS
    and os.getenv('USE_S3_STORAGE', 'False').lower() in ('1', 'true', 't', 'yes', 'y')
)
AWS_ACCESS_KEY_ID = os.getenv('AWS_ACCESS_KEY_ID', '') or None
AWS_SECRET_ACCESS_KEY = os.getenv('AWS_SECRET_ACCESS_KEY', '') or None
AWS_STORAGE_BUCKET_NAME = os.getenv('AWS_STORAGE_BUCKET_NAME', 'arandu-acervo')
AWS_PRIVATE_STORAGE_BUCKET_NAME = (
    os.getenv('AWS_PRIVATE_STORAGE_BUCKET_NAME', '') or AWS_STORAGE_BUCKET_NAME
)
AWS_S3_REGION_NAME = os.getenv('AWS_S3_REGION_NAME', 'us-east-1')
AWS_S3_ENDPOINT_URL = os.getenv('AWS_S3_ENDPOINT_URL', '') or None
AWS_S3_PUBLIC_DOMAIN = os.getenv('AWS_S3_PUBLIC_DOMAIN', '') or None
AWS_S3_URL_PROTOCOL = os.getenv('AWS_S3_URL_PROTOCOL', 'https:' if IS_PRODUCTION else 'http:')
AWS_S3_ADDRESSING_STYLE = os.getenv('AWS_S3_ADDRESSING_STYLE', 'auto' if IS_PRODUCTION else 'path')
AWS_PUBLIC_MEDIA_LOCATION = os.getenv('AWS_PUBLIC_MEDIA_LOCATION', 'public').strip('/')
AWS_PRIVATE_MEDIA_LOCATION = os.getenv('AWS_PRIVATE_MEDIA_LOCATION', 'private').strip('/')
AWS_S3_SIGNATURE_VERSION = 's3v4'
AWS_DEFAULT_ACL = None
AWS_S3_FILE_OVERWRITE = False

if USE_S3_STORAGE:
    DEFAULT_FILE_STORAGE = 'apps.arandu.storage.PublicMediaStorage'

# Internationalization
# https://docs.djangoproject.com/en/3.2/topics/i18n/
LANGUAGE_CODE = 'pt-br'
LANGUAGES = [
    ('pt-br', 'Português (Brasil)'),
    ('en', 'English'),
]
LOCALE_PATHS = [
    os.path.join(BASE_DIR, 'locale'),  # noqa: F405
]

USE_I18N = True
USE_L10N = True

USE_TZ = True
TIME_ZONE = 'America/Recife'

# Política padrão de empréstimos digitais (sobrescrevível por ambiente)
ARANDU_PRAZO_EMPRESTIMO_DIAS = int(os.getenv('ARANDU_PRAZO_EMPRESTIMO_DIAS', '14'))
ARANDU_PRAZO_RENOVACAO_DIAS = int(os.getenv('ARANDU_PRAZO_RENOVACAO_DIAS', '7'))
ARANDU_MAX_RENOVACOES = int(os.getenv('ARANDU_MAX_RENOVACOES', '2'))
ARANDU_MAX_EMPRESTIMOS_ATIVOS = int(os.getenv('ARANDU_MAX_EMPRESTIMOS_ATIVOS', '5'))

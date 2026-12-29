import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Load .env file.
# Real environment variables (e.g. HIRENEST_ADMIN_API_KEY set in the server
# environment) must take precedence over the local .env file. Using
# override=False keeps the two loaders consistent (manage.py uses the same
# default) and prevents a blank .env placeholder from clearing a configured key.
load_dotenv(BASE_DIR / ".env", override=False)

SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-key-for-dev"
)

DEBUG = os.environ.get("DEBUG", "False").lower() in ("true", "1", "yes")

ALLOWED_HOSTS = [
    "localhost",
    "127.0.0.1",
    "testserver",
    "talent-vault.in",
    "www.talent-vault.in",
    ".onrender.com",
]

env_allowed_hosts = os.environ.get("ALLOWED_HOSTS")
if env_allowed_hosts:
    for host in env_allowed_hosts.split(","):
        host = host.strip()
        if host and host not in ALLOWED_HOSTS:
            ALLOWED_HOSTS.append(host)

CSRF_COOKIE_NAME = 'csrftoken'
SESSION_COOKIE_NAME = 'sessionid'
CSRF_COOKIE_HTTPONLY = False
SESSION_COOKIE_HTTPONLY = True

# Exact published Chrome Web Store extension origin. CSRF and CORS are both
# restricted to this single origin so no other extension can call the API.
TALENTVAULT_EXTENSION_ORIGIN = "chrome-extension://egcfpgbhoklbacaijdachfbemffnfejp"

CORS_ALLOW_ALL_ORIGINS = False
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOWED_ORIGIN_REGEXES = [
    r"^chrome-extension://egcfpgbhoklbacaijdachfbemffnfejp$",
]

CSRF_TRUSTED_ORIGINS = [
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "http://127.0.0.1",
    "http://localhost",
    "http://0.0.0.0:8000",
    "http://[::1]:8000",
    "https://talent-vault.in",
    "https://www.talent-vault.in",
    "https://*.onrender.com",
    "https://*.talent-vault.in",
    TALENTVAULT_EXTENSION_ORIGIN,
]

env_csrf = os.environ.get("CSRF_TRUSTED_ORIGINS")
if env_csrf:
    for origin in env_csrf.split(","):
        origin = origin.strip()
        if origin and origin not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(origin)

RENDER_EXTERNAL_HOSTNAME = os.environ.get('RENDER_EXTERNAL_HOSTNAME')
if RENDER_EXTERNAL_HOSTNAME:
    if RENDER_EXTERNAL_HOSTNAME not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)
    origin = f"https://{RENDER_EXTERNAL_HOSTNAME}"
    if origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(origin)

# Reverse proxy SSL header settings for Render / production HTTPS
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True

if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
else:
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False

# OpenAI
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
OPENAI_MODEL_NAME = os.environ.get("OPENAI_MODEL", "gpt-4.1-mini")

# ==============================================================================
# Candidate Contact Enrichment
#
# The TalentVault extension never talks to an external enrichment provider
# directly. It calls the local /api/v1/enrichment/person/ endpoint, which runs
# the native TalentVault enrichment engine against the People/Email/Phone
# database (apps.candidates.EnrichmentPerson). This is the default for LOCAL use
# and never makes outbound or recursive API calls.
#
#   ENRICHMENT_PROVIDER: "native" (default) | "mock" (tests) | "http" (optional
#                        future external adapter).
#   ENRICHMENT_BASE_URL / ENRICHMENT_API_KEY / ENRICHMENT_API_KEY_HEADER /
#   ENRICHMENT_TIMEOUT: used only by the optional "http" adapter.
# ==============================================================================
ENRICHMENT_PROVIDER = os.environ.get("ENRICHMENT_PROVIDER", "native")
ENRICHMENT_BASE_URL = os.environ.get("ENRICHMENT_BASE_URL", "").strip()
ENRICHMENT_API_KEY = os.environ.get("ENRICHMENT_API_KEY", "").strip()
ENRICHMENT_API_KEY_HEADER = os.environ.get("ENRICHMENT_API_KEY_HEADER", "X-Api-Key")
ENRICHMENT_TIMEOUT = float(os.environ.get("ENRICHMENT_TIMEOUT", "10"))

# ==============================================================================
# HireNest Australia Admin Integration (read-only proxy to HireNest)
#
# TalentVault and HireNest keep SEPARATE databases. The TalentVault Admin
# Portal reads and updates HireNest employer approval records only through the
# secure, authenticated HireNest API. The shared secret is read from the server
# environment and is never exposed to the browser.
# ==============================================================================
def _normalize_hirenest_base_url(raw):
    """
    Normalize the HireNest API base URL coming from the environment.

    Production/dashboard values are frequently pasted with surrounding
    whitespace, a missing scheme or a trailing slash. Any of those produce a
    broken request URL and a misleading "HireNest API unavailable" error, so
    strip whitespace, default the scheme and drop the trailing slash.
    """
    base = (raw or "").strip() or "https://hirenest.com.au"
    if not base.lower().startswith(("http://", "https://")):
        base = "https://" + base
    return base.rstrip("/")


HIRENEST_API_BASE_URL = _normalize_hirenest_base_url(os.environ.get("HIRENEST_API_BASE_URL"))
HIRENEST_ADMIN_API_KEY = os.environ.get("HIRENEST_ADMIN_API_KEY", "").strip()
# Public website base for HireNest Australia job share links. Defaults to the
# canonical production domain; it is only used to build public job URLs and is
# never used for the server-to-server admin API.
HIRENEST_PUBLIC_BASE_URL = _normalize_hirenest_base_url(os.environ.get("HIRENEST_PUBLIC_BASE_URL"))

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.sites',
    'django.contrib.sitemaps',
    
    # Third Party
   'rest_framework',
   'rest_framework_simplejwt',
   'corsheaders',
   'django_filters',
   'drf_spectacular',
   'django_extensions',
   'crispy_forms',
   'crispy_bootstrap5',
   'storages',
   
   # django-allauth
   'allauth',
   'allauth.account',
   'allauth.socialaccount',
   'allauth.socialaccount.providers.google',
    
    # Local Apps
    'apps.core',
    'apps.accounts',
    'apps.companies',
    'apps.jobs',
    'apps.candidates',
    'apps.taxonomy',
    'apps.applications',
    'apps.interviews',
    'apps.notifications',
    'apps.clients',
]

CRISPY_ALLOWED_TEMPLATE_PACKS = "bootstrap5"
CRISPY_TEMPLATE_PACK = "bootstrap5"

AUTH_USER_MODEL = 'accounts.User'

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.gzip.GZipMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'config.middleware.TalentVaultCsrfMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'allauth.account.middleware.AccountMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'config.middleware.RoleAccessMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, 'templates')],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'django.template.context_processors.csrf',
                'apps.notifications.context_processors.unread_notifications',
                'apps.core.context_processors.pending_intake_count',
            ],
        },
    },
]

# Database configuration
import dj_database_url
import sys

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.environ.get('DB_NAME', 'talentvault_db'),
        'USER': os.environ.get('DB_USER', 'postgres'),
        'PASSWORD': os.environ.get('DB_PASSWORD', 'password'),
        'HOST': os.environ.get('DB_HOST', 'localhost'),
        'PORT': os.environ.get('DB_PORT', '5432'),
    }
}

db_from_env = dj_database_url.config(conn_max_age=600)
if db_from_env:
    DATABASES['default'] = db_from_env

# Use SQLite when running tests or when explicitly requested
if 'test' in sys.argv or 'pytest' in sys.modules or os.environ.get('USE_SQLITE') == '1':
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }




AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATICFILES_DIRS = [os.path.join(BASE_DIR, 'static')]
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')

AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY") or os.getenv("AWS_SECRET_KEY")
AWS_STORAGE_BUCKET_NAME = (
    os.getenv("AWS_STORAGE_BUCKET_NAME")
    or os.getenv("AWS_S3_BUCKET_NAME")
    or os.getenv("AWS_S3_BUCKET")
    or os.getenv("S3_BUCKET_NAME")
    or os.getenv("AWS_BUCKET_NAME")
    or os.getenv("AWS_BUCKET")
    or "talentvault-files-india"
)
AWS_S3_REGION_NAME = os.getenv("AWS_S3_REGION_NAME") or os.getenv("AWS_REGION") or "ap-south-1"
AWS_S3_CUSTOM_DOMAIN = os.getenv("AWS_S3_CUSTOM_DOMAIN")

AWS_DEFAULT_ACL = None
AWS_QUERYSTRING_AUTH = False
AWS_S3_FILE_OVERWRITE = False
AWS_S3_SIGNATURE_VERSION = "s3v4"

if os.getenv("USE_LOCAL_STORAGE") == "1":
    DEFAULT_FILE_STORAGE = "django.core.files.storage.FileSystemStorage"
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        },
        "staticfiles": {
            "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
        },
    }
    MEDIA_URL = "/media/"
    MEDIA_ROOT = os.path.join(BASE_DIR, "media")
else:
    DEFAULT_FILE_STORAGE = "storages.backends.s3.S3Storage"
    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3.S3Storage",
        },
        "staticfiles": {
            "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
        },
    }

    if AWS_S3_CUSTOM_DOMAIN:
        MEDIA_URL = f"https://{AWS_S3_CUSTOM_DOMAIN}/"
    else:
        MEDIA_URL = (
            f"https://{AWS_STORAGE_BUCKET_NAME}.s3."
            f"{AWS_S3_REGION_NAME}.amazonaws.com/"
        )

# Cache configuration (Fast in-memory cache)
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'talentvault-locmem-cache',
    }
}

# WhiteNoise production caching
WHITENOISE_MAX_AGE = 31536000

# Safety cap on the number of candidate profiles scored per search request.
# Prevents loading the entire candidate table into memory (Render OOM / worker timeout).
CANDIDATE_SEARCH_MAX_SCORED = int(os.environ.get('CANDIDATE_SEARCH_MAX_SCORED', 1000))

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

LOGIN_URL = 'account_login'
LOGIN_REDIRECT_URL = 'frontend:login_redirect'
LOGOUT_REDIRECT_URL = '/'

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'DEFAULT_PAGINATION_CLASS': 'utils.pagination.StandardResultsSetPagination',
    'PAGE_SIZE': 20,
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle'
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '100/day',
        'user': '1000/day',
        'auth': '10/min',
        'burst': '60/min',
        'sustained': '1000/day'
    }
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'TalentVault Recruitment API',
    'DESCRIPTION': 'Production-grade Applicant Tracking System API',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'COMPONENT_SPLIT_REQUEST': True
}

X_FRAME_OPTIONS = 'SAMEORIGIN'

AUTHENTICATION_BACKENDS = [
    'django.contrib.auth.backends.ModelBackend',
    'allauth.account.auth_backends.AuthenticationBackend',
]

SITE_ID = 1

# django-allauth configurations
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_EMAIL_VERIFICATION = 'none'
ACCOUNT_LOGIN_METHODS = {'email'}
ACCOUNT_SIGNUP_FIELDS = ['email*', 'password1*', 'password2*']

SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_LOGIN_ON_GET = True
SOCIALACCOUNT_ADAPTER = 'apps.accounts.adapters.CandidateSocialAccountAdapter'

# Handle GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET with defensive cleaning
_google_client_id = os.environ.get("GOOGLE_CLIENT_ID", "")
if _google_client_id.startswith("GOOGLE_CLIENT_ID="):
    _google_client_id = _google_client_id.replace("GOOGLE_CLIENT_ID=", "", 1)

_google_client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "")
if _google_client_secret.startswith("GOOGLE_CLIENT_SECRET="):
    _google_client_secret = _google_client_secret.replace("GOOGLE_CLIENT_SECRET=", "", 1)

GOOGLE_CLIENT_ID = _google_client_id
GOOGLE_CLIENT_SECRET = _google_client_secret

# Recruiter Gmail OAuth Credentials (separate from normal Django Google Login)
_recruiter_gmail_client_id = os.environ.get("RECRUITER_GMAIL_OAUTH_CLIENT_ID", "")
if _recruiter_gmail_client_id.startswith("RECRUITER_GMAIL_OAUTH_CLIENT_ID="):
    _recruiter_gmail_client_id = _recruiter_gmail_client_id.replace("RECRUITER_GMAIL_OAUTH_CLIENT_ID=", "", 1)

_recruiter_gmail_client_secret = os.environ.get("RECRUITER_GMAIL_OAUTH_CLIENT_SECRET", "")
if _recruiter_gmail_client_secret.startswith("RECRUITER_GMAIL_OAUTH_CLIENT_SECRET="):
    _recruiter_gmail_client_secret = _recruiter_gmail_client_secret.replace("RECRUITER_GMAIL_OAUTH_CLIENT_SECRET=", "", 1)

RECRUITER_GMAIL_OAUTH_CLIENT_ID = _recruiter_gmail_client_id
RECRUITER_GMAIL_OAUTH_CLIENT_SECRET = _recruiter_gmail_client_secret
RECRUITER_GMAIL_OAUTH_CALLBACK_URL = os.environ.get(
    "RECRUITER_GMAIL_OAUTH_CALLBACK_URL",
    "https://talent-vault.in/notifications/oauth/gmail/callback/"
)

SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "SCOPE": [
            "profile",
            "email",
            "https://www.googleapis.com/auth/gmail.send",
            "https://www.googleapis.com/auth/gmail.settings.basic",
        ],
        "AUTH_PARAMS": {
            "access_type": "offline",
            "prompt": "select_account",
            "include_granted_scopes": "true",
        }
    }
}

# Recruiter-to-Client Sending Alias
RECRUITER_CLIENT_ALIAS_EMAIL = os.environ.get("RECRUITER_CLIENT_ALIAS_EMAIL", "profiles@2020technologies.in")

# Recruiter Mailbox Aliases Mapping
# Maps authenticated mailboxes to their optional Send-As alias if configured.
# By default, emails are sent directly from the authenticated mailbox address.
_raw_mailbox_aliases = os.environ.get("RECRUITER_MAILBOX_ALIASES", "")
RECRUITER_MAILBOX_ALIASES = {}
if _raw_mailbox_aliases:
    try:
        import json
        RECRUITER_MAILBOX_ALIASES.update({
            k.strip().lower(): v.strip() for k, v in json.loads(_raw_mailbox_aliases).items()
        })
    except Exception:
        for pair in _raw_mailbox_aliases.split(","):
            if ":" in pair:
                mb, al = pair.split(":", 1)
                RECRUITER_MAILBOX_ALIASES[mb.strip().lower()] = al.strip()

# ClamAV and Document Processing Security settings
CLAMAV_HOST = os.environ.get('CLAMAV_HOST', '127.0.0.1')
CLAMAV_PORT = int(os.environ.get('CLAMAV_PORT', 3310))
CLAMAV_STRICT = os.environ.get('CLAMAV_STRICT', 'False').lower() in ('true', '1', 'yes')
SOFFICE_PATH = os.environ.get('SOFFICE_PATH', 'soffice')

# Email Configuration (Provider-agnostic SMTP / API backend)
EMAIL_BACKEND = os.environ.get('EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend')
EMAIL_HOST = os.environ.get('EMAIL_HOST', 'smtp.gmail.com')
EMAIL_PORT = int(os.environ.get('EMAIL_PORT', 587))
EMAIL_USE_TLS = os.environ.get('EMAIL_USE_TLS', 'True').lower() in ('true', '1', 'yes')
EMAIL_USE_SSL = os.environ.get('EMAIL_USE_SSL', 'False').lower() in ('true', '1', 'yes')
EMAIL_TIMEOUT = int(os.environ.get('EMAIL_TIMEOUT', 15))
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', 'Support@talent-vault.in')
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')

# Sender Identity Configuration (Configurable via ENV, never hardcoded)
EMAIL_FROM_NAME = os.environ.get('EMAIL_FROM_NAME', 'TalentVault').strip()
EMAIL_FROM_ADDRESS = os.environ.get('EMAIL_FROM_ADDRESS', 'Support@talent-vault.in').strip()

_env_default_from = os.environ.get('DEFAULT_FROM_EMAIL', '').strip()
if _env_default_from:
    if '<' in _env_default_from and '>' in _env_default_from:
        DEFAULT_FROM_EMAIL = _env_default_from
    elif EMAIL_FROM_NAME:
        DEFAULT_FROM_EMAIL = f"{EMAIL_FROM_NAME} <{_env_default_from}>"
    else:
        DEFAULT_FROM_EMAIL = _env_default_from
else:
    DEFAULT_FROM_EMAIL = f"{EMAIL_FROM_NAME} <{EMAIL_FROM_ADDRESS}>"

SERVER_EMAIL = os.environ.get('SERVER_EMAIL', DEFAULT_FROM_EMAIL)
SUPPORT_EMAIL = os.environ.get('SUPPORT_EMAIL', 'support@talent-vault.in')

# Canonical support sender identity for booking confirmations. This is kept
# deliberately independent of EMAIL_HOST_USER (the SMTP authentication account,
# e.g. talentvault2020@gmail.com) so the confirmation email is always sent From
# Support@talent-vault.in and never falls back to the authenticated mailbox.
SUPPORT_EMAIL_ADDRESS = os.environ.get('SUPPORT_EMAIL_ADDRESS', 'Support@talent-vault.in')
SUPPORT_FROM_EMAIL = os.environ.get('SUPPORT_FROM_EMAIL', f'TalentVault <{SUPPORT_EMAIL_ADDRESS}>')
SUPPORT_REPLY_EMAIL = os.environ.get('SUPPORT_REPLY_EMAIL', SUPPORT_EMAIL_ADDRESS)

# Local/test fallback: without an SMTP password we use the console backend so
# emails never silently disappear during development. Django's test runner
# overrides this with the locmem backend, keeping ``mail.outbox`` populated.
if DEBUG and not EMAIL_HOST_PASSWORD:
    EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'
SITE_NAME = os.environ.get('SITE_NAME', 'TalentVault')
SITE_DOMAIN = os.environ.get('SITE_DOMAIN', 'talent-vault.in')





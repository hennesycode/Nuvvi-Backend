from __future__ import annotations

import os
from pathlib import Path

import environ
from corsheaders.defaults import default_headers

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("DJANGO_SECRET_KEY", default="change-me-insecure-default-key")
MATIAS_ENCRYPTION_KEY = env("MATIAS_ENCRYPTION_KEY", default="")
MATIAS_SANDBOX_DOCUMENT_SCHEMA_VERIFIED = env.bool(
    "MATIAS_SANDBOX_DOCUMENT_SCHEMA_VERIFIED", default=False,
)
DEBUG = env.bool("DJANGO_DEBUG", default=False)
ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=["localhost", "127.0.0.1"])
ENVIRONMENT = env("ENVIRONMENT", default="development")

INSTALLED_APPS = [
    "daphne",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third party
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "drf_spectacular",
    "django_filters",
    # Apps
    "apps.accounts",
    "apps.tenants",
    "apps.plans",
    "apps.subscriptions",
    "apps.api_keys",
    "apps.dian",
    "apps.companies",
    "apps.billing",
    "apps.contacts",
    "apps.media",
    "apps.inventory",
    "apps.invoicing",
    "apps.radian",
    "apps.suppliers",
    "apps.support_documents",
    "apps.pos",
    "apps.receivables",
    "apps.leads",
    "apps.audit",
    "apps.core",
    "apps.nuvvipay",
]

MIDDLEWARE = [
    "apps.core.middleware.HeadRequestMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "apps.media.middleware.MediaUploadLimitMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# Database
# https://docs.djangoproject.com/en/stable/ref/settings/#databases
DATABASE_URL = env.db("DATABASE_URL", default="sqlite:///db.sqlite3")
DATABASES = {"default": DATABASE_URL}

# Cache / Redis
REDIS_URL = env("REDIS_URL", default="redis://localhost:6379/0")
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
    }
}

# Django Channels / NuvviPay WebSocket (Redis channel layer)
CHANNEL_REDIS_URL = env("CHANNEL_REDIS_URL", default=REDIS_URL)
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {"hosts": [CHANNEL_REDIS_URL]},
    }
}

# Celery
CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "UTC"
CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_EAGER", default=False)
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_BEAT_SCHEDULE = {
    "recover-invoice-emissions": {
        "task": "invoicing.recover_emissions",
        "schedule": 60.0,
    },
    "monitor-fiscal-health": {
        "task": "invoicing.monitor_fiscal_health",
        "schedule": 60.0,
    },
    "process-contingency-queue": {
        "task": "invoicing.process_contingency_queue",
        "schedule": 45.0,
    },
    "sync-radian-companies": {
        "task": "apps.radian.tasks.sync_radian_companies",
        "schedule": 300.0,
    },
    "reconcile-radian-events": {
        "task": "apps.radian.tasks.reconcile_radian_events",
        "schedule": 120.0,
    },
    "refresh-radian-deadlines": {
        "task": "apps.radian.tasks.refresh_radian_deadlines",
        "schedule": 600.0,
    },
    "reconcile-support-documents": {
        "task": "apps.support_documents.tasks.reconcile_pending_support_documents",
        "schedule": 180.0,
    },
}
MATIAS_WEBHOOK_SECRET = env("MATIAS_WEBHOOK_SECRET", default="")
INVOICE_EMISSION_SIMULATOR_ENABLED = env.bool("INVOICE_EMISSION_SIMULATOR", default=False)
MATIAS_INVOICE_EMISSION_ENABLED = env.bool("MATIAS_INVOICE_EMISSION_ENABLED", default=False)
# Habilitación fiscal explícita y separada por ambiente. Producción exige ambos flags.
MATIAS_SANDBOX_EMISSION_ENABLED = env.bool("MATIAS_SANDBOX_EMISSION_ENABLED", default=False)
MATIAS_PRODUCTION_EMISSION_ENABLED = env.bool("MATIAS_PRODUCTION_EMISSION_ENABLED", default=False)
# Recuperación documental automática tras la aceptación fiscal.
INVOICE_DOCUMENT_AUTO_RECOVERY = env.bool("INVOICE_DOCUMENT_AUTO_RECOVERY", default=False)
NUVVI_PDF_ENGINE_ENABLED = env.bool("NUVVI_PDF_ENGINE_ENABLED", default=True)
NUVVI_SOFTWARE_MANUFACTURER_NAME = env("NUVVI_SOFTWARE_MANUFACTURER_NAME", default="Maria Paula Ramirez Ortegon")
NUVVI_SOFTWARE_MANUFACTURER_NIT = env("NUVVI_SOFTWARE_MANUFACTURER_NIT", default="1006116883")
INVOICE_DOCUMENT_URL_TTL = env.int("INVOICE_DOCUMENT_URL_TTL", default=300)
MATIAS_DOCUMENT_ALLOWED_HOSTS = env("MATIAS_DOCUMENT_ALLOWED_HOSTS", default="")

# Correo transaccional propio (Brevo por defecto, extensible a SMTP u otros)
EMAIL_DELIVERY_PROVIDER = env("EMAIL_DELIVERY_PROVIDER", default="brevo")
BREVO_API_KEY = env("BREVO_API_KEY", default="")
EMAIL_FROM_ADDRESS = env("EMAIL_FROM_ADDRESS", default="facturacion@nuvvi.cloud")
EMAIL_FROM_NAME = env("EMAIL_FROM_NAME", default="NUVVI Facturación Electrónica")
EMAIL_REPLY_TO = env("EMAIL_REPLY_TO", default="")
EMAIL_BRAND_NAME = env("EMAIL_BRAND_NAME", default="NUVVI")
EMAIL_BRAND_LOGO_URL = env("EMAIL_BRAND_LOGO_URL", default="https://nuvvi.cloud/logo-favicon-nuvvi.png")
FRONTEND_PUBLIC_URL = env("FRONTEND_PUBLIC_URL", default="https://nuvvi.cloud")
EMAIL_DIAN_SUBJECT_FORMAT = env.bool("EMAIL_DIAN_SUBJECT_FORMAT", default=True)
EMAIL_AUTO_SEND_ON_VALIDATION = env.bool("EMAIL_AUTO_SEND_ON_VALIDATION", default=False)
EMAIL_HOST = env("EMAIL_HOST", default="")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
EMAIL_USE_SSL = env.bool("EMAIL_USE_SSL", default=False)

# Custom User model
AUTH_USER_MODEL = "accounts.User"

# Authentication backends
AUTHENTICATION_BACKENDS = [
    "apps.accounts.backends.EmailOrUsernameBackend",
    "django.contrib.auth.backends.ModelBackend",
]

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Internationalization
LANGUAGE_CODE = "es-co"
TIME_ZONE = "America/Bogota"
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"
STATICFILES_DIRS = [BASE_DIR / "static"]

# Media files
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"
# Documentos fiscales locales (desarrollo): disco persistente compartido con el worker.
DOCUMENTS_LOCAL_ROOT = env("DOCUMENTS_LOCAL_ROOT", default=str(BASE_DIR / "media" / "fiscal-documents"))

# NUVVI Media Storage (Fase 03.3.2.1) — Cloudflare R2 y procesamiento WebP.
MEDIA_STORAGE_BACKEND = env(
    "MEDIA_STORAGE_BACKEND", default="r2" if ENVIRONMENT == "production" else "memory"
)
MEDIA_STORAGE_REQUIRED = env.bool(
    "MEDIA_STORAGE_REQUIRED", default=ENVIRONMENT == "production"
)
MEDIA_LOCAL_FALLBACK = env.bool("MEDIA_LOCAL_FALLBACK", default=False)
MEDIA_KEEP_ORIGINAL = env.bool("MEDIA_KEEP_ORIGINAL", default=False)

R2_ACCOUNT_ID = env("R2_ACCOUNT_ID", default="")
R2_ACCESS_KEY_ID = env("R2_ACCESS_KEY_ID", default="")
R2_SECRET_ACCESS_KEY = env("R2_SECRET_ACCESS_KEY", default="")
R2_ENDPOINT_URL = env("R2_ENDPOINT_URL", default="")
R2_REGION = env("R2_REGION", default="auto")
# Una sola cubeta mientras iniciamos. La separación privado/público y
# sandbox/producción es lógica, por prefijo de objeto y validada por el Worker.
R2_BUCKET = env(
    "R2_BUCKET",
    default=env("R2_BUCKET_NAME", default=env("R2_PRIVATE_BUCKET", default="nuvvi-production")),
)

MEDIA_PRIVATE_BASE_URL = env(
    "MEDIA_PRIVATE_BASE_URL", default=env("MEDIA_BASE_URL", default="")
)
MEDIA_PUBLIC_BASE_URL = env("MEDIA_PUBLIC_BASE_URL", default="")
MEDIA_URL_TTL_SECONDS = env.int("MEDIA_URL_TTL_SECONDS", default=300)
MEDIA_URL_MAX_TTL_SECONDS = env.int("MEDIA_URL_MAX_TTL_SECONDS", default=300)
MEDIA_SIGNING_SECRET = env("MEDIA_SIGNING_SECRET", default="")
MEDIA_ALLOW_PUBLIC_ASSETS = env.bool("MEDIA_ALLOW_PUBLIC_ASSETS", default=False)

# Límite de trabajos Pillow simultáneos por proceso (memoria/CPU acotadas).
MEDIA_MAX_CONCURRENT_PROCESSING = env.int("MEDIA_MAX_CONCURRENT_PROCESSING", default=2)
MEDIA_PROCESSING_QUEUE_TIMEOUT = env.int("MEDIA_PROCESSING_QUEUE_TIMEOUT", default=10)

IMAGE_OUTPUT_FORMAT = env("IMAGE_OUTPUT_FORMAT", default="WEBP")
IMAGE_MAX_UPLOAD_MB = env.int("IMAGE_MAX_UPLOAD_MB", default=15)
IMAGE_MAX_PIXELS = env.int("IMAGE_MAX_PIXELS", default=40_000_000)
IMAGE_WEBP_QUALITY = env.int("IMAGE_WEBP_QUALITY", default=90)
IMAGE_WEBP_METHOD = env.int("IMAGE_WEBP_METHOD", default=6)
IMAGE_THUMBNAIL_SIZE = env.int("IMAGE_THUMBNAIL_SIZE", default=160)
IMAGE_THUMBNAIL_QUALITY = env.int("IMAGE_THUMBNAIL_QUALITY", default=80)
IMAGE_MEDIUM_SIZE = env.int("IMAGE_MEDIUM_SIZE", default=640)
IMAGE_MEDIUM_QUALITY = env.int("IMAGE_MEDIUM_QUALITY", default=85)
IMAGE_FULL_SIZE = env.int("IMAGE_FULL_SIZE", default=1600)
IMAGE_FULL_QUALITY = env.int("IMAGE_FULL_QUALITY", default=90)
IMAGE_LOGO_SIZE = env.int("IMAGE_LOGO_SIZE", default=1024)
IMAGE_AVATAR_SIZE = env.int("IMAGE_AVATAR_SIZE", default=256)
IMAGE_AVATAR_QUALITY = env.int("IMAGE_AVATAR_QUALITY", default=85)

# Los uploads aceptados (y los que exceden el límite por poco) se procesan en
# memoria; no se persisten imágenes en disco. El validador rechaza >IMAGE_MAX_UPLOAD_MB.
FILE_UPLOAD_MAX_MEMORY_SIZE = (IMAGE_MAX_UPLOAD_MB + 2) * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = max(FILE_UPLOAD_MAX_MEMORY_SIZE, 16 * 1024 * 1024)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Django REST Framework
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    "DEFAULT_RENDERER_CLASSES": (
        "rest_framework.renderers.JSONRenderer",
    ),
    "DEFAULT_FILTER_BACKENDS": (
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ),
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 50,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

# JWT
from datetime import timedelta

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(
        minutes=env.int("JWT_ACCESS_TOKEN_LIFETIME_MINUTES", default=60)
    ),
    "REFRESH_TOKEN_LIFETIME": timedelta(
        days=env.int("JWT_REFRESH_TOKEN_LIFETIME_DAYS", default=7)
    ),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
    "AUTH_TOKEN_CLASSES": ("rest_framework_simplejwt.tokens.AccessToken",),
}

# CORS
CORS_ALLOWED_ORIGINS = env.list(
    "CORS_ALLOWED_ORIGINS",
    default=["http://localhost:5174", "http://127.0.0.1:5174"],
)
CSRF_TRUSTED_ORIGINS = env.list(
    "CSRF_TRUSTED_ORIGINS",
    default=["http://localhost:5174", "http://127.0.0.1:5174"],
)
CORS_ALLOW_CREDENTIALS = True
# NuvviPay envía X-Company-ID; Cartera exige Idempotency-Key en el registro de abonos.
CORS_ALLOW_HEADERS = (*default_headers, "x-company-id", "idempotency-key")

# Security headers
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_HSTS_SECONDS = 31536000 if ENVIRONMENT == "production" else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = ENVIRONMENT == "production"
SECURE_HSTS_PRELOAD = ENVIRONMENT == "production"

# Session security
SESSION_COOKIE_SECURE = ENVIRONMENT == "production"
CSRF_COOKIE_SECURE = ENVIRONMENT == "production"
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

# django-axes alternative: manual rate limiting via Redis (see apps/accounts/rate_limiter.py)
LOGIN_RATE_LIMIT = 5  # max attempts per window
LOGIN_RATE_WINDOW = 900  # seconds (15 min)
LOGIN_LOCKOUT = 1800  # seconds (30 min)

# drf-spectacular
SPECTACULAR_SETTINGS = {
    "TITLE": "Nuvvi API",
    "DESCRIPTION": "API de Nuvvi by Hennesy — SaaS de facturación electrónica, inventario y ventas.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "ENUM_NAME_OVERRIDES": {
        "AuditLogStatusEnum": "apps.audit.models.AuditLog.STATUS_CHOICES",
        "MediaModuleEnum": "apps.core.openapi.media_module_choices",
        "MediaVisibilityEnum": "apps.core.openapi.media_visibility_choices",
    },
}

# Default superuser
DEFAULT_SUPERUSER_EMAIL = env("DEFAULT_SUPERUSER_EMAIL", default="admin@nuvvi.local")
DEFAULT_SUPERUSER_PASSWORD = env("DEFAULT_SUPERUSER_PASSWORD", default="Admin12345*")
DEFAULT_SUPERUSER_NAME = env("DEFAULT_SUPERUSER_NAME", default="Super Admin Nuvvi")
FRONTEND_BASE_URL = env("FRONTEND_BASE_URL", default="http://localhost:5174")
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="Nuvvi <no-reply@nuvvi.local>")

# MATIAS API (placeholder)
MATIAS_API_BASE_URL = env("MATIAS_API_BASE_URL", default="")
MATIAS_API_PRODUCTION_BASE_URL = env("MATIAS_API_PRODUCTION_BASE_URL", default="")
MATIAS_API_KEY = env("MATIAS_API_KEY", default="")
MATIAS_API_SECRET = env("MATIAS_API_SECRET", default="")
DIAN_ENVIRONMENT = env("DIAN_ENVIRONMENT", default="sandbox")

# Logging
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

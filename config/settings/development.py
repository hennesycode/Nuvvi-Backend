from .base import *

DEBUG = env.bool("DJANGO_DEBUG", default=True)
ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=["*"])

REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"] += (
    "rest_framework.renderers.BrowsableAPIRenderer",
)

INSTALLED_APPS += [
    "django_extensions",
]

CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_EAGER", default=True)
INVOICE_EMISSION_SIMULATOR_ENABLED = env.bool("INVOICE_EMISSION_SIMULATOR", default=True)

CORS_ALLOW_ALL_ORIGINS = True

EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

from django.apps import AppConfig
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


class MediaConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.media"
    label = "media"
    verbose_name = "NUVVI Media Storage"

    def ready(self):
        """Falla cerrado si producción exige R2 y la configuración está incompleta."""
        backend = getattr(settings, "MEDIA_STORAGE_BACKEND", "memory")
        if getattr(settings, "ENVIRONMENT", "") == "production" and backend != "r2":
            raise ImproperlyConfigured(
                "En producción el almacenamiento de imágenes debe ser Cloudflare R2. "
                "No se permite disco ni memoria."
            )
        if not getattr(settings, "MEDIA_STORAGE_REQUIRED", False):
            return
        if backend != "r2":
            raise ImproperlyConfigured(
                "MEDIA_STORAGE_BACKEND debe ser 'r2' cuando MEDIA_STORAGE_REQUIRED=true. "
                "El almacenamiento local/en memoria no está permitido en producción."
            )
        missing = [
            name
            for name in (
                "R2_ACCOUNT_ID",
                "R2_ACCESS_KEY_ID",
                "R2_SECRET_ACCESS_KEY",
                "R2_BUCKET",
            )
            if not getattr(settings, name, "")
        ]
        if missing:
            raise ImproperlyConfigured(
                "Cloudflare R2 no está configurado; faltan: " + ", ".join(missing)
            )

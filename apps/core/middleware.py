"""Middlewares transversales de la API."""
import logging

logger = logging.getLogger("django")


class HeadRequestMiddleware:
    """Garantiza que una respuesta HEAD no envíe cuerpo.

    Gunicorn/WSGI advierte ``WSGI app sent body bytes on a no-body response``
    cuando una vista responde HEAD con bytes. Django/DRF conservan el cuerpo de la
    representación GET; este middleware lo descarta y mantiene ``Content-Length``
    con el tamaño que tendría el GET, que es el comportamiento HTTP correcto.
    Las respuestas en streaming no consumen el iterador; su cierre queda a
    cargo del ciclo de vida normal de Django.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.method != "HEAD":
            return response
        try:
            if getattr(response, "streaming", False):
                response.streaming_content = []
                return response
            length = len(response.content)
            response.content = b""
            if length:
                response["Content-Length"] = str(length)
        except (AttributeError, TypeError):
            # Un tipo de respuesta no estándar no debe romper la petición HEAD.
            logger.debug("No se pudo limpiar el cuerpo de una respuesta HEAD", exc_info=True)
        return response

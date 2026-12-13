"""Control de concurrencia del procesamiento Pillow (memoria/CPU acotadas)."""
from contextlib import contextmanager
import threading

from django.conf import settings
from rest_framework.exceptions import APIException


class MediaProcessingBusy(APIException):
    status_code = 503
    default_detail = "El procesamiento de imágenes está ocupado. Intenta de nuevo en unos segundos."
    default_code = "media_processing_busy"


_lock = threading.Lock()
_semaphore = None
_size = 0


def _get_semaphore():
    global _semaphore, _size
    size = max(1, int(getattr(settings, "MEDIA_MAX_CONCURRENT_PROCESSING", 2)))
    with _lock:
        if _semaphore is None or _size != size:
            _semaphore = threading.BoundedSemaphore(size)
            _size = size
        return _semaphore


@contextmanager
def processing_slot():
    semaphore = _get_semaphore()
    timeout = max(1, int(getattr(settings, "MEDIA_PROCESSING_QUEUE_TIMEOUT", 10)))
    if not semaphore.acquire(timeout=timeout):
        raise MediaProcessingBusy()
    try:
        yield
    finally:
        semaphore.release()

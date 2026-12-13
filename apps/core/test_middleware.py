from django.core.signals import request_finished
from django.http import HttpResponse, StreamingHttpResponse
from django.test import RequestFactory, SimpleTestCase

from .middleware import HeadRequestMiddleware


class HeadRequestMiddlewareTests(SimpleTestCase):
    def test_head_removes_body_and_preserves_length(self):
        response = HeadRequestMiddleware(lambda request: HttpResponse(b"hello"))(
            RequestFactory().head("/")
        )
        self.assertEqual(response.content, b"")
        self.assertEqual(response["Content-Length"], "5")

    def test_streaming_head_does_not_close_response_early(self):
        response = StreamingHttpResponse(iter([b"hello"]))
        finished = []

        def on_finished(sender, **kwargs):
            finished.append(sender)

        request_finished.connect(on_finished, weak=False)
        try:
            result = HeadRequestMiddleware(lambda request: response)(RequestFactory().head("/"))
            self.assertFalse(result.closed)
            self.assertEqual(list(result.streaming_content), [])
            self.assertEqual(finished, [])
            result.close()
            self.assertEqual(len(finished), 1)
        finally:
            request_finished.disconnect(on_finished)

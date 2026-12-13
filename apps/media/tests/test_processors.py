from io import BytesIO
from hashlib import sha256

from django.test import SimpleTestCase, override_settings
from PIL import Image
from rest_framework.exceptions import ValidationError

from apps.media.processors import process_image
from apps.media.validators import validate_payload


def png_bytes(width=800, height=600, *, alpha=False):
    color = (20, 40, 60, 128) if alpha else (20, 40, 60)
    mode = "RGBA" if alpha else "RGB"
    buffer = BytesIO()
    Image.new(mode, (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def jpeg_bytes(width=400, height=300, orientation=None):
    image = Image.new("RGB", (width, height), (120, 30, 90))
    buffer = BytesIO()
    kwargs = {}
    if orientation is not None:
        exif = Image.Exif()
        exif[274] = orientation
        kwargs["exif"] = exif
    image.save(buffer, format="JPEG", **kwargs)
    return buffer.getvalue()


class ValidatorTests(SimpleTestCase):
    def test_rejects_non_image_content(self):
        with self.assertRaises(ValidationError):
            validate_payload(b"<html>no soy una imagen</html>")

    def test_rejects_unsupported_format(self):
        buffer = BytesIO()
        Image.new("RGB", (20, 20)).save(buffer, format="GIF")
        with self.assertRaises(ValidationError):
            validate_payload(buffer.getvalue())

    @override_settings(IMAGE_MAX_UPLOAD_MB=0)
    def test_rejects_oversized_payload(self):
        with self.assertRaises(ValidationError):
            validate_payload(png_bytes(10, 10))

    @override_settings(IMAGE_MAX_PIXELS=100)
    def test_rejects_excessive_pixels(self):
        with self.assertRaises(ValidationError):
            validate_payload(png_bytes(50, 50))


class ProcessorTests(SimpleTestCase):
    def test_generates_webp_variants_with_max_sides(self):
        processed = process_image(png_bytes(800, 600), "product")
        names = [variant.name for variant in processed.variants]
        self.assertEqual(names, ["thumbnail", "medium", "full"])
        dims = {variant.name: (variant.width, variant.height) for variant in processed.variants}
        self.assertEqual(dims["thumbnail"], (160, 120))
        self.assertEqual(dims["medium"], (640, 480))
        self.assertEqual(dims["full"], (800, 600))
        for variant in processed.variants:
            image = Image.open(BytesIO(variant.data))
            self.assertEqual(image.format, "WEBP")
            self.assertGreater(variant.size, 0)
        self.assertEqual(processed.checksum, sha256(png_bytes(800, 600)).hexdigest())
        self.assertEqual(processed.original_size, len(png_bytes(800, 600)))

    def test_never_upscales_small_images(self):
        processed = process_image(png_bytes(100, 80), "product")
        for variant in processed.variants:
            self.assertEqual((variant.width, variant.height), (100, 80))

    def test_preserves_alpha_transparency(self):
        processed = process_image(png_bytes(320, 200, alpha=True), "product")
        full = next(variant for variant in processed.variants if variant.name == "full")
        image = Image.open(BytesIO(full.data))
        self.assertIn("A", image.getbands())

    def test_applies_exif_orientation_before_resizing(self):
        processed = process_image(jpeg_bytes(400, 300, orientation=6), "product")
        full = next(variant for variant in processed.variants if variant.name == "full")
        self.assertEqual((full.width, full.height), (300, 400))

    def test_strips_exif_metadata(self):
        source = jpeg_bytes(200, 100, orientation=6)
        self.assertTrue(Image.open(BytesIO(source)).getexif())
        processed = process_image(source, "product")
        for variant in processed.variants:
            decoded = Image.open(BytesIO(variant.data))
            self.assertFalse(dict(decoded.getexif()))

    def test_logo_profile_uses_single_lossless_variant(self):
        processed = process_image(png_bytes(1200, 400, alpha=True), "logo")
        self.assertEqual([variant.name for variant in processed.variants], ["logo"])
        logo = processed.variants[0]
        self.assertEqual(logo.width, 1024)
        self.assertEqual(logo.height, 341)
        self.assertIn("A", Image.open(BytesIO(logo.data)).getbands())

    def test_webp_input_is_accepted(self):
        buffer = BytesIO()
        Image.new("RGB", (900, 300), (10, 90, 40)).save(buffer, format="WEBP")
        processed = process_image(buffer.getvalue(), "product")
        self.assertEqual(processed.source_format, "WEBP")
        full = next(variant for variant in processed.variants if variant.name == "full")
        self.assertEqual((full.width, full.height), (900, 300))

    def test_large_image_is_downscaled_to_full_variant(self):
        processed = process_image(png_bytes(2000, 1500), "product")
        full = next(variant for variant in processed.variants if variant.name == "full")
        self.assertEqual((full.width, full.height), (1600, 1200))
        self.assertLess(full.size, processed.original_size)

from io import BytesIO
from random import Random

from PIL import Image
import pytest

import logo_upload as logos


def png(image, **options):
    stream = BytesIO()
    image.save(stream, "PNG", **options)
    return stream.getvalue()


def test_accepted_master_passes_through_without_decode(monkeypatch):
    payload = png(Image.new("RGBA", (250, 100), "navy"))
    monkeypatch.setattr(logos, "MAX_PIXELS", 25000)
    monkeypatch.setattr(logos, "MAX_BYTES", len(payload))
    monkeypatch.setattr(Image, "open", lambda *args: pytest.fail("decoded a valid image"))
    assert logos.prepare_logo_png(payload) is payload


def test_dimension_cap_preserves_aspect_and_transparency(monkeypatch):
    monkeypatch.setattr(logos, "MAX_PIXELS", 20_000)
    logo = Image.new("RGBA", (600, 300), (0, 150, 50, 125))
    with Image.open(BytesIO(logos.prepare_logo_png(png(logo)))) as result:
        assert result.size == (200, 100)
        assert result.getchannel("A").getextrema() == (125, 125)


def test_large_png_recompresses_before_resizing(monkeypatch):
    monkeypatch.setattr(logos, "MAX_BYTES", 1500)
    source = Image.new("RGBA", (350, 200), "teal")
    source.putpixel((9, 27), (205, 4, 7, 101))
    encoded = png(source, compress_level=0)
    assert len(encoded) > logos.MAX_BYTES
    output = logos.prepare_logo_png(encoded)
    assert len(output) <= logos.MAX_BYTES
    with Image.open(BytesIO(output)) as result:
        assert result.size == source.size
        assert result.tobytes() == source.tobytes()


def test_noisy_rgba_bounded_png_fallback(monkeypatch):
    monkeypatch.setattr(logos, "MAX_BYTES", 50_000)
    source = Image.frombytes("RGBA", (512, 256), Random(42).randbytes(512 * 256 * 4))
    output = logos.prepare_logo_png(png(source))
    assert len(output) <= logos.MAX_BYTES
    with Image.open(BytesIO(output)) as result:
        assert result.mode == "RGBA" and result.format == "PNG"
        assert 100 < result.width < source.width
        assert abs(result.width - 2 * result.height) <= 1


def test_extreme_ratio_is_padded_not_stretched():
    logo = Image.new("RGBA", (1200, 5), "red")
    with Image.open(BytesIO(logos.prepare_logo_png(png(logo)))) as result:
        assert result.size == (1200, 12)
        assert result.crop(result.getbbox()).tobytes() == logo.tobytes()


def test_provision_uploads_the_fitted_logo(monkeypatch):
    for key in ("SHOP", "CLIENT_SECRET", "API_VERSION"):
        monkeypatch.setenv(key, "unit-test")
    import shopify_provision as shop
    monkeypatch.setattr(logos, "MAX_PIXELS", 25_000)
    monkeypatch.setattr(shop, "staged_upload_create", lambda **kw: {})
    def post(target, data, mime_type):
        with Image.open(BytesIO(data)) as actual:
            assert actual.size == (250, 100)
        return "staged"
    monkeypatch.setattr(shop, "staged_upload_post", post)
    monkeypatch.setattr(shop, "file_create_from_resource_url", lambda *args, **kw: "image")
    monkeypatch.setattr(shop, "file_wait_ready", lambda gid: {"__typename": "MediaImage", "image": {"url": "ok"}})
    source = Image.new("RGBA", (500, 200), "green")
    assert shop.upload_png_to_shopify_files(png(source), "logo.png", "Logo") == ("image", "ok")

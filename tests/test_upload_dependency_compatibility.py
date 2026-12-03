"""Exercise the public upload pipeline against the pinned parser/image stack."""
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import app as uploader


@pytest.fixture
def upload_client(monkeypatch, tmp_path):
    monkeypatch.setattr(uploader, "UPLOAD_DIR", tmp_path)
    monkeypatch.setattr(uploader, "TARGET_PX", 64)
    monkeypatch.setattr(uploader, "PREVIEW_PX", 32)
    with TestClient(uploader.app) as client:
        yield client, tmp_path


@pytest.mark.parametrize("format,mime", [
    ("PNG", "image/png"),
    ("JPEG", "image/jpeg"),
    ("WEBP", "image/webp"),
])
def test_raster_upload_retains_decodable_artwork(upload_client, format, mime):
    client, directory = upload_client
    content = BytesIO()
    Image.new("RGB", (24, 16), (220, 40, 80)).save(content, format=format)
    response = client.post("/upload", files={"file": ("logo." + format.lower(), content.getvalue(), mime)})
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "ok"
    assert result["processed_available"] is False
    with Image.open(directory / (result["session_id"] + "_orig_master.png")) as image:
        image.load()
        assert image.size == (24, 16)
        assert image.mode == "RGBA"
        assert image.getpixel((12, 8))[3] == 255


def test_svg_upload_renders_through_cairo_and_pillow(upload_client):
    client, directory = upload_client
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="16"><rect width="24" height="16" fill="red"/></svg>'
    response = client.post("/upload", files={"file": ("logo.svg", svg, "image/svg+xml")})
    assert response.status_code == 200
    result = response.json()
    assert result["is_svg"] is True
    with Image.open(directory / (result["session_id"] + "_orig_master.png")) as image:
        image.load()
        assert image.width == 64
        assert image.mode == "RGBA"


def test_invalid_image_is_rejected_without_creating_artwork(upload_client):
    client, directory = upload_client
    response = client.post("/upload", files={"file": ("fake.png", b"not an image", "image/png")})
    assert response.status_code == 400
    assert list(directory.iterdir()) == []


def test_upload_limit_is_enforced_before_image_decode(upload_client, monkeypatch):
    client, directory = upload_client
    monkeypatch.setattr(uploader, "MAX_UPLOAD_BYTES", 16)
    response = client.post("/upload", files={"file": ("large.png", b"x" * 17, "image/png")})
    assert response.status_code == 413
    assert list(directory.iterdir()) == []

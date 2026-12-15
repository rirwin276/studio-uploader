from types import SimpleNamespace

from PIL import Image
import outreach_logo
import outreach_intake


def test_source_wider_than_minimum_is_preserved():
    source = Image.new("RGBA", (4176, 400), "blue")
    source.putpixel((2500, 50), (255, 226, 12, 255))
    result = outreach_logo._to_target(SimpleNamespace(), source)
    assert result.size == source.size
    assert result.tobytes() == source.tobytes()


def test_low_resolution_mask_keeps_native_rgb(monkeypatch):
    source = Image.new("RGBA", (480, 320), "navy")
    source.putpixel((240, 160), (255, 226, 12, 255))
    core = SimpleNamespace(_pil_open_safe=lambda raw: source,
                           _photoroom_remove_bg=lambda img: Image.new("RGBA", (img.width//2, img.height//2), "pink"))
    monkeypatch.setattr(outreach_logo, "prepare", lambda c, img, **kw: (img, {}))
    monkeypatch.setattr(outreach_intake, "validate_reviewed_logo", lambda img, **kw: img)
    output, _ = outreach_intake._prepare_remote_logo(core, b"test")
    assert output.size == source.size
    assert output.tobytes() == source.tobytes()

"""Fit oversized store logos to Shopify Files, without resampling valid PNGs."""
from io import BytesIO
from math import ceil, sqrt
from struct import unpack_from

# Shopify Admin > Content > Files. These are logo files, not product photos.
MAX_PIXELS = 25_000_000
MAX_BYTES = 20_000_000
MAX_ASPECT = 100


def _fits(width, height, size):
    return (width * height <= MAX_PIXELS and size <= MAX_BYTES
            and max(width, height) <= min(width, height) * MAX_ASPECT)


def prepare_logo_png(data: bytes) -> bytes:
    """Keep native pixels when possible. Resize from the original on every retry."""
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        raise ValueError("A PNG logo is required.")
    width, height = unpack_from(">II", data, 16)
    if _fits(width, height, len(data)):
        return data

    from PIL import Image

    with Image.open(BytesIO(data)) as source:
        art = source.convert("RGBA")
    # Crop only fully transparent margins before sacrificing real detail.
    box = art.getbbox()
    if not box:
        raise ValueError("The logo has no visible artwork.")
    if box != (0, 0, width, height):
        art = art.crop(box)
    # An opaque alpha channel can be removed without losing color or detail.
    if art.getextrema()[3][0] == 255:
        art = art.convert("RGB")

    # Very long marks need transparent padding on the short axis. Reserve
    # that space in the pixel budget without stretching or cropping the mark.
    canvas_w = max(art.width, ceil(art.height / MAX_ASPECT))
    canvas_h = max(art.height, ceil(art.width / MAX_ASPECT))
    scale = min(1.0, sqrt(MAX_PIXELS / (canvas_w * canvas_h)))
    for attempt in range(5):
        w, h = max(1, int(art.width * scale)), max(1, int(art.height * scale))
        size = max(w, ceil(h / MAX_ASPECT)), max(h, ceil(w / MAX_ASPECT))
        if size[0] * size[1] > MAX_PIXELS:
            scale *= min(0.999, sqrt(MAX_PIXELS / (size[0] * size[1])))
            continue
        image = art if (w, h) == art.size else art.resize((w, h), Image.Resampling.LANCZOS)
        if image.size != size:
            padded = Image.new("RGBA", size)
            padded.paste(image, ((size[0] - w) // 2, (size[1] - h) // 2))
            image = padded
        with BytesIO() as buf:
            image.save(buf, "PNG", compress_level=7)
            length = buf.tell()
            if _fits(*size, length):
                print(f"Prepared Shopify logo {width}x{height} -> {w}x{h} pixels ({length} bytes)")
                return buf.getvalue()
        # Estimate the next area from the measured lossless PNG size. The
        # last attempt reserves room for even uncompressible RGBA pixels.
        scale *= min(0.995, 0.99 * sqrt(MAX_BYTES / length))
        if attempt == 3:
            scale = min(scale, sqrt(MAX_BYTES / (5 * canvas_w * canvas_h)))
    raise ValueError("Logo exceeds Shopify Files limits. Please upload a smaller image.")

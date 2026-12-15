"""Logo masters stay native even when the preview or background mask is small."""
import asyncio
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi import UploadFile
from PIL import Image

import anonymous_demo
import app


class TestNativeUploadQuality(unittest.TestCase):
    def test_guest_session_keeps_large_and_small_art_for_provisioning(self):
        # fixed_app loads this override before the anonymous demo routes.
        import request_mode_app as request_app
        with tempfile.TemporaryDirectory() as temp, patch.object(app, "UPLOAD_DIR", Path(temp)), \
                patch.object(app, "_SESS", {}), patch.object(app, "PREVIEW_PX", 96):
            for width in (3600, 600):
                with self.subTest(width=width):
                    logo = Image.new("RGBA", (width + 20, 113))
                    logo.paste("navy", (10, 4, width + 10, 109))
                    logo.putpixel((37, 49), (255, 85, 21, 164))
                    raw = BytesIO()
                    logo.save(raw, "PNG")
                    raw.seek(0)
                    upload = UploadFile(file=raw, filename="logo.png")
                    session = asyncio.run(anonymous_demo._save_logo_session(
                        request_app.core, upload, "sample-demo-a1b2c3"
                    ))
                    paths = app._paths(session)
                    with Image.open(paths["orig_preview"]) as preview:
                        self.assertEqual(preview.size, (96, 96))
                    # shopify_provision.read_session_png uploads this exact file.
                    with Image.open(paths["curr"]) as saved:
                        visible = logo.crop((10, 4, width + 10, 109))
                        self.assertEqual(saved.size, visible.size)
                        self.assertEqual(saved.tobytes(), visible.tobytes())

    def test_original_and_cutout_keep_source_detail(self):
        for width in (4013, 103):
            with self.subTest(width=width), tempfile.TemporaryDirectory() as temp, \
                    patch.object(app, "UPLOAD_DIR", Path(temp)), patch.object(app, "PREVIEW_PX", 96):
                paths = app._paths("case")
                logo = Image.new("RGBA", (width, 79), "teal")
                logo.putpixel((37, 23), (255, 0, 98, 255))
                app._save_png(logo, paths["orig_master"])
                app._build_original_assets("case")
                app._write_active_files("case", "original")
                self.assertEqual(paths["curr"].read_bytes(), paths["orig_master"].read_bytes())
                mask = Image.new("RGBA", (53, 8), "white")
                with patch.object(app, "_sess_get", return_value={}), patch.object(app, "_sess_set"), \
                        patch.object(app, "_photoroom_remove_bg", return_value=mask), \
                        patch.object(app, "DEHALO_ENABLED", False), patch.object(app, "UPSCALE_ENABLED", True):
                    app._process_session_ai("case")
                for key in ("orig_preview", "ai_preview"):
                    with Image.open(paths[key]) as preview:
                        self.assertEqual(preview.size, (96, 96))
                for key in ("orig_curr", "ai_curr", "curr"):
                    with Image.open(paths[key]) as master:
                        self.assertEqual(master.size, logo.size)
                        self.assertEqual(master.tobytes(), logo.tobytes())

    def test_request_override_trims_padding_without_resizing(self):
        import request_mode_app as request_app
        with tempfile.TemporaryDirectory() as temp, patch.object(app, "UPLOAD_DIR", Path(temp)), \
                patch.object(app, "PREVIEW_PX", 96):
            paths = app._paths("request")
            padded = Image.new("RGBA", (4357, 135))
            padded.paste("teal", (29, 11, 4319, 129))
            padded.putpixel((32, 23), (201, 4, 95, 255))
            app._save_png(padded, paths["orig_master"])
            request_app._request_build_original_assets("request")
            app._write_active_files("request", "original")
            with Image.open(paths["curr"]) as active:
                visible = padded.crop((29, 11, 4319, 129))
                self.assertEqual(active.size, visible.size)
                self.assertEqual(active.tobytes(), visible.tobytes())

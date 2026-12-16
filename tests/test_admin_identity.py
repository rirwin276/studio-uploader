"""Store Settings sends a finalized logo and chooses whether to replace the catalog."""
import asyncio
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

os.environ.setdefault("SHOP", "example.myshopify.com")
os.environ.setdefault("API_VERSION", "2026-01")
os.environ.setdefault("CLIENT_SECRET", "test-token")

import app
import shopify_provision
import shopify_sleep
import shopify_wakeup


class InlineThread:
    def __init__(self, target, args, daemon):
        self.run = lambda: target(*args)

    def start(self):
        self.run()


class AdminIdentity(unittest.TestCase):
    def use(self, module, attr, **kwargs):
        replacement = patch.object(module, attr, **kwargs)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.use(app, "UPLOAD_DIR", new=Path(tmp.name))
        self.use(app, "_ADMIN_SECRET", new="test-secret")
        self.use(app, "_JOBS", new={})
        self.use(app, "threading", new=SimpleNamespace(Thread=InlineThread))
        self.store = {"id": "store-1", "fields": {"name": "Sting Rays", "status": "active"}}
        self.lookup = self.use(app, "_get_custom_shop", return_value=self.store)
        self.fundraiser = self.use(app, "_fr_get_state", return_value={})
        self.upload = self.use(shopify_provision, "upload_png_to_shopify_files",
                               return_value=("logo-1", "https://example.invalid/logo.png"))
        self.change = self.use(app, "_shopify_graphql", return_value={
            "metaobjectUpdate": {"metaobject": {"id": "store-1"}, "userErrors": []}})
        self.sleep = self.use(shopify_sleep, "sleep_store", return_value={"team-tee"})
        self.wake = self.use(shopify_wakeup, "wakeup", return_value="job-1")
        self.clear = self.use(app, "_delete_placement_overrides_for_store")
        self.sid = str(uuid.uuid4())
        app._paths(self.sid)["final"].write_bytes(b"previewed PNG")
        app._paths(self.sid)["curr"].write_bytes(b"later unconfirmed version")
        self.rebuild = dict(main_session_id=self.sid, logo_mode="rebuild",
                            confirm_rebuild="team", confirm_name="  STING rays  ")

    def request(self, data=None, path="update-identity", handle="team", secret="test-secret", multipart=False):
        """Exercise actual FastAPI form parsing and status routing without a running server."""
        async def call():
            messages = []
            content_type = b"application/x-www-form-urlencoded"
            body = urlencode(data or {}, doseq=True).encode()
            if multipart:
                content_type = b"multipart/form-data; boundary=FormBoundary"
                body = "".join(
                    f'--FormBoundary\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
                    for key, value in data.items()
                ).encode() + b"--FormBoundary--\r\n"

            async def receive():
                return {"type": "http.request", "body": body}

            async def send(message):
                messages.append(message)

            await app.app({"type": "http", "method": "GET" if data is None else "POST",
                           "path": "/admin/store/" + handle + "/" + path, "query_string": b"",
                           "headers": [(b"content-type", content_type),
                                       (b"x-admin-secret", secret.encode())]}, receive, send)
            return messages[0]["status"], json.loads(messages[-1]["body"])

        return asyncio.run(call())

    def test_requires_auth_and_unambiguous_confirmation(self):
        self.assertEqual(self.request(self.rebuild, secret="")[0], 401)
        for delta in ({"confirm_name": ""}, {"confirm_name": "wrong"}, {"confirm_rebuild": "other"},
                      {"logo_mode": ""}, {"logo_mode": "storefront_only"}, {"main_session_id": "", "store_name": "Team"},
                      {"logo_mode": ["storefront_only", "rebuild"]}, {"primary_color": "red"}):
            with self.subTest(delta=delta):
                self.assertEqual(self.request({**self.rebuild, **delta})[0], 422)
        self.assertEqual(self.request({"primary_color": "red"})[0], 422)
        self.assertEqual(self.request({"main_session_id": self.sid}, path="update-settings")[0], 422)
        self.assertEqual(self.request({"primary_color": "red"}, path="update-settings")[1]["needs_rebuild"], False)
        self.sleep.assert_not_called()
        self.wake.assert_not_called()
        self.clear.assert_not_called()

    def test_non_destructive_logo_and_rename(self):
        status, result = self.request(dict(main_session_id=self.sid, logo_mode="storefront_only"))
        self.assertEqual(status, 200)
        self.assertFalse(result["needs_rebuild"])
        self.assertEqual(self.upload.call_args.args[0], b"previewed PNG")
        self.assertEqual(self.change.call_args.args[1]["metaobject"]["fields"], [{"key": "logo", "value": "logo-1"}])
        status, result = self.request({"store_name": "Ray Club"})
        self.assertEqual(status, 200)
        self.assertFalse(result["needs_rebuild"])
        self.assertEqual(self.change.call_args.args[1]["metaobject"]["fields"], [{"key": "name", "value": "Ray Club"}])
        self.sleep.assert_not_called()
        self.wake.assert_not_called()
        self.clear.assert_not_called()

    def test_rebuild_checks_previous_name_and_is_not_replayed(self):
        values = dict(self.rebuild, store_name="Ray Club")
        self.assertEqual(self.request(dict(values, confirm_name="Ray Club"))[0], 422)
        status, result = self.request(values, multipart=True)
        self.assertEqual(status, 200)
        self.assertTrue(result["needs_rebuild"])
        self.assertEqual(self.request(values)[1]["job_id"], result["job_id"])
        status_path = "identity-job/" + result["job_id"]
        self.assertEqual(self.request(path=status_path, handle="other")[0], 404)
        self.assertEqual(self.request(path=status_path, secret="")[0], 401)
        self.assertEqual(self.request(path=status_path), (200, {"status": "done", "error": None}))
        self.assertEqual(self.change.call_args.args[1]["metaobject"]["fields"],
                         [{"key": "name", "value": "Ray Club"}, {"key": "logo", "value": "logo-1"}])
        self.sleep.assert_called_once()
        self.assertTrue(self.sleep.call_args.kwargs["strict"])
        self.assertEqual(self.clear.call_args.args[2], {"team-tee"})
        self.wake.assert_called_once()

    def test_missing_display_name_uses_handle(self):
        self.store["fields"]["name"] = ""
        status, _ = self.request(dict(self.rebuild, confirm_name="TEAM"))
        self.assertEqual(status, 200)
        self.wake.assert_called_once()

    def test_busy_or_ineligible_store_and_expired_upload_fail_closed(self):
        self.store["fields"]["status"] = "waking"
        self.assertEqual(self.request(self.rebuild)[0], 409)
        self.store["fields"]["status"] = "active"
        self.fundraiser.return_value = {"enabled": True}
        self.assertEqual(self.request(self.rebuild)[0], 409)
        self.fundraiser.return_value = {}
        app._JOBS["busy"] = {"handle": "team", "status": "running"}
        self.assertEqual(self.request(self.rebuild)[0], 409)
        app._JOBS.clear()
        app._paths(self.sid)["final"].unlink()
        self.assertEqual(self.request(self.rebuild)[0], 422)
        self.upload.assert_not_called()
        self.sleep.assert_not_called()

    def test_shopify_must_confirm_update_before_deletion(self):
        self.change.return_value = {"metaobjectUpdate": None}
        _, result = self.request(self.rebuild)
        self.assertEqual(self.request(path="identity-job/" + result["job_id"])[1]["status"], "error")
        self.sleep.assert_not_called()
        self.wake.assert_not_called()

    def test_stale_confirmation_expires_during_upload(self):
        self.lookup.side_effect = [self.store, {"id": "store-1", "fields": {"name": "Renamed"}}]
        _, result = self.request(self.rebuild, multipart=True)
        self.assertEqual(self.request(path="identity-job/" + result["job_id"])[1]["status"], "error")
        self.change.assert_not_called()
        self.sleep.assert_not_called()

    def test_failed_deletion_stops_wakeup_and_placement_removal(self):
        self.sleep.side_effect = RuntimeError("Delete failed")
        _, result = self.request(self.rebuild)
        self.assertEqual(self.request(path="identity-job/" + result["job_id"])[1]["status"], "error")
        self.wake.assert_not_called()
        self.clear.assert_not_called()


class SleepTests(unittest.TestCase):
    def test_strict_requires_correct_product_and_does_not_mark_sleep_on_failure(self):
        products = [{"id": "foreign", "tags": ["team-two"]}, {"id": "expected", "tags": ["team"]}]
        with patch.object(shopify_sleep, "_get_products_by_tag", return_value=products), \
                patch.object(shopify_sleep, "_shopify_graphql", return_value={"productDelete": None}) as delete, \
                patch.object(shopify_sleep, "_try_update_metaobject_field") as state:
            with self.assertRaises(RuntimeError):
                shopify_sleep.sleep_store("team", "id", [], strict=True)
            self.assertEqual(delete.call_count, 1)
            self.assertEqual(delete.call_args.args[1], {"input": {"id": "expected"}})
            state.assert_not_called()

    def test_placement_cleanup_does_not_match_another_store_with_same_prefix(self):
        def override(handle):
            return {"node": {"id": "id-" + handle, "handle": handle,
                             "fields": [{"key": "product_handle", "value": handle}]}}
        listing = {"metaobjects": {"edges": [override("team-tee"), override("team-two-tee")]}}
        with patch.object(app, "_shopify_graphql", side_effect=[listing, {"metaobjectDelete": {}}]) as query:
            self.assertEqual(app._delete_placement_overrides_for_store("team", [], {"team-tee"}), 1)
            self.assertEqual(query.call_args.args[1], {"id": "id-team-tee"})

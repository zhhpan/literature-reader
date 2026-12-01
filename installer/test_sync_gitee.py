"""Offline regression tests for the Gitee release mirror."""
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("sync_gitee", Path(__file__).with_name("sync-gitee.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
TAG = "v0.2.1"
OID = "a" * 40


class MirrorTests(unittest.TestCase):
    def test_asset_digest_verification_and_split(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m, "PART_BYTES", 3):
            root = Path(tmp)
            names = [f"LiteratureReader-Setup-{TAG[1:]}-x64.exe",
                     f"LiteratureReader-Wayland-{TAG[1:]}-x86_64.tar.gz",
                     "literature-reader-tern-backend-win-x64.zip",
                     "literature-reader-tern-layout-win-x64.zip",
                     "literature-reader-tern.json", "literature-reader-tern-layout.json"]
            data = b"ABCDEFG"
            assets = []
            for name in names:
                (root / name).write_bytes(data)
                assets.append({"name": name, "size": len(data),
                               "digest": "sha256:" + hashlib.sha256(data).hexdigest()})
            meta = {"tag_name": TAG, "assets": assets}
            _, parts, other = m.prepare_assets(TAG, root, meta, root)
            self.assertEqual(b"".join(p.read_bytes() for _, p, _, _ in parts), data)
            self.assertEqual([n for _, _, n, _ in parts], [3, 3, 1])
            self.assertEqual(len(other), 5)
            (root / names[1]).write_bytes(b"ABCDxFG")
            with self.assertRaises(m.MirrorError):
                m.prepare_assets(TAG, root, meta, root)

    def test_transport_diagnostics_do_not_expose_exception_text(self):
        inner = OSError(104, "https://gitee.com/?access_token=secret-value")
        outer = m.requests.ConnectionError(inner)
        result = m.transport_error_types(outer)
        self.assertEqual(result, "ConnectionError -> OSError[errno=104]" if type(inner) is OSError
                         else f"ConnectionError -> {type(inner).__name__}[errno=104]")
        self.assertNotIn("secret-value", result)

    def test_create_release_with_explicit_commit(self):
        mirror = m.Gitee("owner/project", TAG, "token")
        release = {"id": 42, "tag_name": TAG, "target_commitish": OID}
        with patch.object(mirror, "request", side_effect=[
            Mock(status_code=404), Mock(status_code=201, json=lambda: release),
        ]) as call:
            self.assertEqual(mirror.get_or_create_release(OID), release)
            self.assertEqual(call.call_args.kwargs["data"]["target_commitish"], OID)
        with patch.object(mirror, "request", return_value=Mock(status_code=200, json=lambda: release)) as call:
            self.assertEqual(mirror.get_or_create_release(OID), release)
            call.assert_called_once()
            self.assertEqual(call.call_args.args[0], "GET")

    def test_gitee_returns_http_200_null_when_release_missing(self):
        mirror = m.Gitee("owner/project", TAG, "token")
        release = {"id": 42, "tag_name": TAG, "target_commitish": OID}
        with patch.object(mirror, "request", side_effect=[
            Mock(status_code=200, json=lambda: None),
            Mock(status_code=201, json=lambda: None),
            Mock(status_code=200, json=lambda: release),
        ]) as call, patch.object(m.time, "sleep"):
            self.assertEqual(mirror.get_or_create_release(OID), release)
            self.assertEqual([args.args[0] for args in call.call_args_list], ["GET", "POST", "GET"])

    def test_reuse_public_attachment_never_deletes_or_reuploads(self):
        mirror = m.Gitee("owner/project", TAG, "token")
        release = {"id": 42, "assets": [{"name": "abcd.zip"}]}
        with patch.object(mirror, "request") as call, patch.object(m, "check_public_bytes") as verify:
            url = mirror.ensure_asset(release, "abcd.zip", Path("unused"), 42, OID)
            call.assert_not_called()
            verify.assert_called_once_with(url, 42, OID)
            verify.side_effect = m.MirrorError("hash mismatch")
            with self.assertRaises(m.MirrorError):
                mirror.ensure_asset(release, "abcd.zip", Path("unused"), 42, OID)
            call.assert_not_called()

    def test_ambiguous_upload_is_reconciled_without_sending_duplicate(self):
        mirror = m.Gitee("owner/project", TAG, "token")
        release = {"id": 42, "tag_name": TAG, "assets": []}
        current = {**release, "assets": [{"name": "asset.zip"}]}
        with tempfile.TemporaryDirectory() as tmp:
            asset = Path(tmp) / "asset.zip"
            asset.write_bytes(b"abc")
            with patch.object(mirror, "request", side_effect=[
                m.GiteeRequestError("ReadTimeout", True),
                Mock(json=lambda: release), Mock(json=lambda: current),
            ]) as call, patch.object(m, "check_public_bytes") as verify, patch.object(m.time, "sleep"):
                url = mirror.ensure_asset(release, asset.name, asset, 3, OID)
            self.assertEqual([c.args[0] for c in call.call_args_list], ["POST", "GET", "GET"])
            verify.assert_called_once_with(url, 3, OID)

    def test_missing_upload_retries_with_full_file_and_permanent_error_is_not_retried(self):
        mirror = m.Gitee("owner/project", TAG, "token")
        release = {"id": 42, "tag_name": TAG, "assets": []}
        with tempfile.TemporaryDirectory() as tmp:
            asset = Path(tmp) / "asset.zip"
            asset.write_bytes(b"abc")
            uploaded = []
            def request(method, endpoint, expected, **kwargs):
                if method == "GET":
                    return Mock(json=lambda: release)
                uploaded.append(kwargs["files"]["file"][1].read())
                if len(uploaded) == 1:
                    raise m.GiteeRequestError("HTTP 503", True)
                return Mock()
            with patch.object(mirror, "request", side_effect=request), \
                    patch.object(m, "check_public_bytes") as verify, patch.object(m.time, "sleep"):
                mirror.ensure_asset(release, asset.name, asset, 3, OID)
            self.assertEqual(uploaded, [b"abc", b"abc"])
            verify.assert_called_once()
            with patch.object(mirror, "request", side_effect=m.GiteeRequestError("HTTP 403", False)) as call:
                with self.assertRaisesRegex(m.MirrorError, "asset.zip: HTTP 403"):
                    mirror.ensure_asset(release, asset.name, asset, 3, OID)
                call.assert_called_once()

    def test_public_download_checks_content_not_just_status(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.iter_content.return_value = [b"old"]
        digest = "sha256:" + hashlib.sha256(b"new").hexdigest()
        with patch.object(m.requests, "get", return_value=response), patch.object(m.time, "sleep"):
            with self.assertRaises(m.MirrorError):
                m.check_public_bytes("https://example.invalid/asset", 3, digest)
            response.iter_content.return_value = [b"new"]
            m.check_public_bytes("https://example.invalid/asset", 3, digest)

    def test_tag_first_and_branch_preservation_with_bare_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            source, bare, clone = (directory / n for n in ("source", "remote", "clone"))
            for path in (source, bare):
                path.mkdir()
            m.git(source, "init", "-b", "main")
            m.git(source, "config", "user.name", "tester")
            m.git(source, "config", "user.email", "test@example.invalid")
            m.git(bare, "init", "--bare")
            old_manifest = source / "gitee-update.json"
            old_manifest.write_text(json.dumps({"tag_name": "v0.2.0"}))
            m.git(source, "add", ".")
            m.git(source, "commit", "-m", "old version")
            m.git(source, "push", str(bare), "HEAD:refs/heads/main", "HEAD:refs/heads/master")
            (source / "project.txt").write_text("new source")
            m.git(source, "add", ".")
            m.git(source, "commit", "-m", "release")
            m.git(source, "tag", "-a", TAG, "-m", TAG)
            m.prepare_branch(source, clone, str(bare), None, TAG)
            self.assertTrue((clone / "project.txt").is_file())
            commit = m.push_tag(source, str(bare), None, TAG)
            self.assertEqual(commit, m.git_output(source, "rev-parse", "HEAD"))
            self.assertEqual(m.push_tag(source, str(bare), None, TAG), commit)
            self.assertEqual(m.git_output(bare, "rev-parse", f"refs/tags/{TAG}^{{commit}}"), commit)
            self.assertNotEqual(m.git_output(bare, "rev-parse", "refs/heads/master"), commit)
            m.git(source, "tag", "-f", TAG, "HEAD~1")
            with self.assertRaises(m.MirrorError):
                m.push_tag(source, str(bare), None, TAG)


if __name__ == "__main__":
    unittest.main()

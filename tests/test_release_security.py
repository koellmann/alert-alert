import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from ytdlp import build_ytdlp_profiles


ROOT = Path(__file__).resolve().parents[1]


class _Response:
    def __init__(self, payload):
        self._payload = payload
        self._offset = 0
        self.headers = {"Content-Length": str(len(payload))}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, size=-1):
        if size < 0:
            size = len(self._payload) - self._offset
        chunk = self._payload[self._offset:self._offset + size]
        self._offset += len(chunk)
        return chunk


class DownloadIntegrityTests(unittest.TestCase):
    def test_checksum_manifest_selects_the_named_asset(self):
        other = "1" * 64
        wanted = "a" * 64
        manifest = f"{other}  yt-dlp_linux\n{wanted} *yt-dlp.exe\n"
        self.assertEqual(app._parse_sha256_manifest(manifest, "yt-dlp.exe"), wanted)

    def test_checksum_manifest_rejects_missing_named_asset(self):
        with self.assertRaises(RuntimeError):
            app._parse_sha256_manifest(f"{'b' * 64}  another.exe", "yt-dlp.exe")

    def test_download_is_published_only_after_checksum_match(self):
        payload = b"verified release payload"
        expected = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "tool.exe"
            with patch.object(app, "urlopen", return_value=_Response(payload)):
                app._download_file("https://example.invalid/tool.exe", destination, expected)
            self.assertEqual(destination.read_bytes(), payload)
            self.assertFalse((Path(tmp) / "tool.exe.part").exists())

    def test_checksum_mismatch_removes_partial_download(self):
        payload = b"tampered payload"
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "tool.exe"
            with patch.object(app, "urlopen", return_value=_Response(payload)):
                with self.assertRaisesRegex(RuntimeError, "checksum did not match"):
                    app._download_file("https://example.invalid/tool.exe", destination, "0" * 64)
            self.assertFalse(destination.exists())
            self.assertFalse((Path(tmp) / "tool.exe.part").exists())


class YtDlpPrivacyTests(unittest.TestCase):
    def test_retry_profiles_never_read_browser_cookies(self):
        for media_kind in ("audio", "video"):
            for has_deno in (False, True):
                profiles = build_ytdlp_profiles(
                    media_kind, youtube=True, has_deno=has_deno
                )
                flattened = [arg for profile in profiles for arg in profile["extra"]]
                self.assertNotIn("--cookies-from-browser", flattened)
                self.assertFalse(any("cookies" in profile["name"].lower() for profile in profiles))


class ReleasePackagingContractTests(unittest.TestCase):
    def test_spec_builds_a_non_upx_portable_folder_with_metadata(self):
        spec = (ROOT / "AlertNative.spec").read_text(encoding="utf-8")
        self.assertIn("exclude_binaries=True", spec)
        self.assertIn("bundle = COLLECT(", spec)
        self.assertIn("version=_version_info", spec)
        self.assertNotIn("upx=True", spec)

    def test_release_workflow_scans_and_uploads_only_the_portable_archive(self):
        workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("requirements-build.txt", workflow)
        self.assertIn("MpCmdRun.exe", workflow)
        self.assertIn("alert-alert-windows-x64.zip", workflow)
        self.assertNotIn("gh release upload \"$TAG\" dist/alert-alert.exe", workflow)

    def test_no_project_code_invokes_browser_cookie_extraction(self):
        offenders = []
        for source in ROOT.glob("*.py"):
            if "--cookies-from-browser" in source.read_text(encoding="utf-8"):
                offenders.append(source.name)
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()

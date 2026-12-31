"""Download-address embedding in signed client release manifests. A custom http(s) mirror URL
is written into the manifest before signing, so the stored Ed25519 signature covers it and the
client verifies the fixed address fail-closed. Unset or invalid addresses keep the Hub artifact
endpoint path.
"""
import base64
import hashlib
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base
from app.models import ClientRelease
from app.services import client_updates as contract

MIRROR = "http://mirror.example.com:9000/pkg/SoduWork-1.13.20-Setup.exe"
HUB_PATH = "/api/v1/client-updates/artifacts/11111111-2222-4333-8444-555555555555"


def _candidate(**overrides):
    base = SimpleNamespace(
        id="11111111-2222-4333-8444-555555555555",
        version="1.13.20", channel="stable", platform="win32", arch="x64",
        artifact_name="SoduWork-1.13.20-Setup.exe",
        artifact_path="stable/win32/x64/1.13.20/SoduWork-1.13.20-Setup.exe",
        artifact_size=2 * 1024 * 1024,
        sha256=hashlib.sha256(b"00").hexdigest(),
        key_id="soduwork-client-release-2026b",
        signature="s" * 88,
        download_url=MIRROR,
        notes="", mandatory=False, min_version="", enabled=True,
        created_by="test",
        created_at=datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc),
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def _trust_stub():
    """Bypass ed25519 verification; keep bundle<->payload equality checks real."""
    return patch.object(contract, "assert_trusted_release",
                        side_effect=lambda candidate: contract.manifest_payload(candidate))


def _installer(root: Path, name="SoduWork-1.13.20-Setup.exe", size=2 * 1024 * 1024):
    path = root / name
    path.write_bytes(b"0" * size)
    return path


def _bundle(installer, *, url=MIRROR, signature="irrelevant"):
    data = installer.read_bytes()
    return {
        "schema": 1,
        "releaseId": "11111111-2222-4333-8444-555555555555",
        "version": "1.13.20",
        "channel": "stable",
        "platform": "win32",
        "arch": "x64",
        "artifact": {
            "name": installer.name,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "url": url,
        },
        "mandatory": False,
        "minVersion": "",
        "notes": "",
        "publishedAt": "2026-11-30T08:00:00Z",
        "keyId": "soduwork-client-release-2026b",
        "signature": signature,
    }


class HttpUrlTests(unittest.TestCase):
    def test_accepts_absolute_http_and_https(self):
        self.assertTrue(contract.is_http_url("http://mirror.example.com/pkg/a.exe"))
        self.assertTrue(contract.is_http_url("https://mirror.example.com/pkg/a.exe"))
        self.assertTrue(contract.is_http_url("  http://mirror.example.com/a.exe  "))

    def test_rejects_relative_and_other_schemes(self):
        for bad in ["", "   ", None, "ftp://mirror.example.com/a.exe",
                    "//mirror.example.com/a.exe", "/api/v1/client-updates/artifacts/x",
                    "http:///no-host", "http://", "mirror.example.com/a.exe",
                    "http://host /a.exe", "http://ho\tst/a.exe"]:
            self.assertFalse(contract.is_http_url(bad), bad)

    def test_length_cap(self):
        prefix = "https://m.example.com/"
        self.assertTrue(contract.is_http_url(prefix + "a" * (2048 - len(prefix))))
        self.assertFalse(contract.is_http_url(prefix + "a" * (2049 - len(prefix))))


class ManifestUrlTests(unittest.TestCase):
    def test_prefers_custom_mirror(self):
        self.assertEqual(contract.manifest_url(_candidate()), MIRROR)
        self.assertEqual(
            contract.manifest_payload(_candidate())["artifact"]["url"], MIRROR)

    def test_falls_back_to_hub_path(self):
        for broken in ["", "   ", "ftp://mirror.example.com/a.exe",
                       "not a url"]:
            row = _candidate(download_url=broken)
            self.assertEqual(contract.manifest_url(row), HUB_PATH, broken)
            self.assertEqual(
                contract.manifest_payload(row)["artifact"]["url"], HUB_PATH, broken)


class SignatureCoversUrlTests(unittest.TestCase):
    def test_signature_verifies_with_mirror_url(self):
        key = Ed25519PrivateKey.generate()
        candidate = _candidate(signature="")
        signature = base64.b64encode(
            key.sign(contract.canonical_bytes(contract.manifest_payload(candidate)))
        ).decode("ascii")
        candidate.signature = signature
        row_payload = contract.manifest_payload(candidate)
        self.assertEqual(row_payload["artifact"]["url"], MIRROR)
        key.public_key().verify(base64.b64decode(signature),
                                contract.canonical_bytes(row_payload))

    def test_changing_url_after_signing_breaks_verification(self):
        key = Ed25519PrivateKey.generate()
        candidate = _candidate(signature="")
        signature = base64.b64encode(
            key.sign(contract.canonical_bytes(contract.manifest_payload(candidate)))
        ).decode("ascii")
        candidate.signature = signature
        candidate.download_url = "http://other.example.com/SoduWork-1.13.20-Setup.exe"
        with self.assertRaises(InvalidSignature):
            key.public_key().verify(base64.b64decode(signature), contract.canonical_bytes(
                contract.manifest_payload(candidate)))


class _SqliteIsolated(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda connection: Base.metadata.create_all(
                connection, tables=[ClientRelease.__table__]))
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)
        patcher = patch.object(contract, "release_root", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self.engine.dispose()


class BundleUrlTests(_SqliteIsolated):
    async def test_absolute_mirror_url_bundle_accepted(self):
        installer = _installer(self.root)
        with _trust_stub():
            candidate = contract.release_from_bundle(_bundle(installer), installer)
        self.assertEqual(candidate.download_url, MIRROR)

    async def test_other_schemes_and_corrupted_hub_paths_rejected(self):
        installer = _installer(self.root)
        for bad in ["ftp://mirror.example.com/a.exe",
                    "//mirror.example.com/a.exe",
                    "/api/v1/client-updates/artifacts/not-a-uuid"]:
            with self.assertRaisesRegex(contract.UpdateContractError,
                                        "url is invalid"), _trust_stub():
                contract.release_from_bundle(_bundle(installer, url=bad), installer)

    async def test_hub_path_bundle_keeps_relative_url(self):
        installer = _installer(self.root)
        with _trust_stub():
            candidate = contract.release_from_bundle(
                _bundle(installer, url=HUB_PATH), installer)
        self.assertEqual(candidate.download_url, HUB_PATH)


class ImportPersistsUrlTests(_SqliteIsolated):
    async def test_import_persists_mirror_url(self):
        installer = _installer(self.root)
        with _trust_stub():
            async with self.sessions() as session:
                row, created = await contract.import_signed_release(
                    session, _bundle(installer), installer, created_by="test")
                self.assertTrue(created)
                self.assertEqual(row.download_url, MIRROR)
                await session.commit()
                stored = await session.get(ClientRelease, row.id)
                self.assertEqual(stored.download_url, MIRROR)
                self.assertEqual(contract.manifest_url(stored), MIRROR)

    async def test_import_without_url_keeps_hub_path(self):
        installer = _installer(self.root)
        with _trust_stub():
            async with self.sessions() as session:
                row, created = await contract.import_signed_release(
                    session, _bundle(installer, url=HUB_PATH), installer,
                    created_by="test")
                self.assertTrue(created)
                self.assertEqual(row.download_url, HUB_PATH)
                await session.commit()
                stored = await session.get(ClientRelease, row.id)
                self.assertEqual(contract.manifest_url(stored), HUB_PATH)

    async def test_exact_retry_is_idempotent_with_mirror_url(self):
        installer = _installer(self.root)
        with _trust_stub():
            async with self.sessions() as session:
                first, created = await contract.import_signed_release(
                    session, _bundle(installer), installer, created_by="test")
                again, created_again = await contract.import_signed_release(
                    session, _bundle(installer), installer, created_by="test")
                self.assertFalse(created_again)
                self.assertEqual(first.id, again.id)
                self.assertEqual(again.download_url, MIRROR)
                await session.commit()
                ids = (await session.execute(select(ClientRelease.id))).scalars().all()
                self.assertEqual(len(ids), 1)


if __name__ == "__main__":
    unittest.main()

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


def ensure_google_stubs():
    """Install lightweight stubs only if google packages are unavailable."""
    try:
        import google.oauth2.service_account  # noqa: F401
        import googleapiclient.discovery  # noqa: F401
        import googleapiclient.http  # noqa: F401
        return
    except ImportError:
        pass

    google_mod = sys.modules.setdefault("google", types.ModuleType("google"))
    oauth2_mod = sys.modules.setdefault("google.oauth2", types.ModuleType("google.oauth2"))
    sa_mod = types.ModuleType("google.oauth2.service_account")
    sa_mod.Credentials = MagicMock()
    sys.modules["google.oauth2.service_account"] = sa_mod
    google_mod.oauth2 = oauth2_mod
    oauth2_mod.service_account = sa_mod

    gapi_mod = sys.modules.setdefault("googleapiclient", types.ModuleType("googleapiclient"))
    disc_mod = types.ModuleType("googleapiclient.discovery")
    disc_mod.build = MagicMock()
    http_mod = types.ModuleType("googleapiclient.http")
    http_mod.MediaIoBaseDownload = MagicMock()
    http_mod.MediaFileUpload = MagicMock()
    sys.modules["googleapiclient.discovery"] = disc_mod
    sys.modules["googleapiclient.http"] = http_mod
    gapi_mod.discovery = disc_mod
    gapi_mod.http = http_mod


ensure_google_stubs()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import download_google_file  # noqa: E402
import upload_google_file  # noqa: E402


class DownloadGoogleFileTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.sa_path = self.root / "service_account.json"
        self.sa_path.write_text('{"type": "service_account"}', encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_download_succeeds_atomically_and_enables_shared_drives(self):
        out_path = self.root / "state_last_modified.csv"
        fake_service = MagicMock()
        fake_request = object()
        fake_service.files.return_value.get_media.return_value = fake_request

        def fake_downloader(fh, request):
            self.assertIs(request, fake_request)
            downloader = MagicMock()

            def next_chunk():
                fh.write(b"channel,subcollectionID,lastDate,receiverMails\n")
                status = MagicMock()
                status.progress.return_value = 1.0
                return status, True

            downloader.next_chunk.side_effect = next_chunk
            return downloader

        with patch.object(
            download_google_file.service_account.Credentials,
            "from_service_account_file",
            return_value="creds",
        ), patch.object(
            download_google_file, "build", return_value=fake_service
        ), patch.object(
            download_google_file, "MediaIoBaseDownload", side_effect=fake_downloader
        ):
            download_google_file.download_file(
                "file-123", str(out_path), str(self.sa_path)
            )

        fake_service.files.return_value.get_media.assert_called_once_with(
            fileId="file-123", supportsAllDrives=True
        )
        self.assertEqual(
            out_path.read_text(encoding="utf-8"),
            "channel,subcollectionID,lastDate,receiverMails\n",
        )
        leftovers = [p for p in self.root.iterdir() if p.name.startswith(".tmp_gdrive_")]
        self.assertEqual(leftovers, [])

    def test_failed_download_does_not_create_empty_file_and_exits_nonzero(self):
        out_path = self.root / "state_last_modified.csv"
        fake_service = MagicMock()

        def failing_downloader(fh, request):
            downloader = MagicMock()
            downloader.next_chunk.side_effect = RuntimeError(
                "invalid_grant: account not found"
            )
            return downloader

        with patch.object(
            download_google_file.service_account.Credentials,
            "from_service_account_file",
            return_value="creds",
        ), patch.object(
            download_google_file, "build", return_value=fake_service
        ), patch.object(
            download_google_file, "MediaIoBaseDownload", side_effect=failing_downloader
        ), patch.object(
            sys,
            "argv",
            [
                "download_google_file.py",
                "--file_id",
                "file-123",
                "--output_path",
                str(out_path),
                "--service_account_file",
                str(self.sa_path),
            ],
        ):
            with self.assertRaises(SystemExit) as ctx:
                download_google_file.main()

        self.assertEqual(ctx.exception.code, 1)
        self.assertFalse(out_path.exists())
        leftovers = [p for p in self.root.iterdir() if p.name.startswith(".tmp_gdrive_")]
        self.assertEqual(leftovers, [])

    def test_empty_remote_file_is_rejected_without_overwriting_existing_target(self):
        out_path = self.root / "state_last_modified.csv"
        out_path.write_text("existing,content\n", encoding="utf-8")
        fake_service = MagicMock()

        def empty_downloader(fh, request):
            downloader = MagicMock()
            downloader.next_chunk.return_value = (None, True)
            return downloader

        with patch.object(
            download_google_file.service_account.Credentials,
            "from_service_account_file",
            return_value="creds",
        ), patch.object(
            download_google_file, "build", return_value=fake_service
        ), patch.object(
            download_google_file, "MediaIoBaseDownload", side_effect=empty_downloader
        ):
            with self.assertRaises(ValueError):
                download_google_file.download_file(
                    "file-123", str(out_path), str(self.sa_path)
                )

        self.assertEqual(out_path.read_text(encoding="utf-8"), "existing,content\n")


class UploadGoogleFileTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.sa_path = self.root / "service_account.json"
        self.sa_path.write_text('{"type": "service_account"}', encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_refuses_to_upload_empty_file_and_exits_nonzero(self):
        empty_csv = self.root / "state_last_modified.csv"
        empty_csv.write_text("", encoding="utf-8")

        with patch.object(
            sys,
            "argv",
            [
                "upload_google_file.py",
                "--file_id",
                "file-123",
                "--input_path",
                str(empty_csv),
                "--service_account_file",
                str(self.sa_path),
            ],
        ):
            with self.assertRaises(SystemExit) as ctx:
                upload_google_file.main()

        self.assertEqual(ctx.exception.code, 1)

    def test_upload_failure_exits_nonzero(self):
        csv_path = self.root / "state_last_modified.csv"
        csv_path.write_text("col1,col2\na,b\n", encoding="utf-8")
        fake_service = MagicMock()
        fake_service.files.return_value.update.return_value.next_chunk.side_effect = (
            RuntimeError("invalid_grant: account not found")
        )

        with patch.object(
            upload_google_file.service_account.Credentials,
            "from_service_account_file",
            return_value="creds",
        ), patch.object(
            upload_google_file, "build", return_value=fake_service
        ), patch.object(
            upload_google_file, "MediaFileUpload", return_value="media"
        ), patch.object(
            sys,
            "argv",
            [
                "upload_google_file.py",
                "--file_id",
                "file-123",
                "--input_path",
                str(csv_path),
                "--service_account_file",
                str(self.sa_path),
            ],
        ):
            with self.assertRaises(SystemExit) as ctx:
                upload_google_file.main()

        self.assertEqual(ctx.exception.code, 1)
        fake_service.files.return_value.update.assert_called_once_with(
            fileId="file-123", media_body="media", supportsAllDrives=True
        )


if __name__ == "__main__":
    unittest.main()

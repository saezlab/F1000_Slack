#!/usr/bin/env python3
#
# This script downloads a file from Google Drive to the local machine using a service account for authentication.
#
# Arguments:
#   1. --file_id: The ID of the Google Drive file to download.
#   2. --output_path: The local path where the file will be saved.
#   3. --service_account_file: (Optional) Path to the service account JSON file. Defaults to './service_account.json'.
#
# Example Usage:
#   python download_google_file.py --file_id <FILE_ID> --output_path <OUTPUT_PATH> [--service_account_file <SERVICE_ACCOUNT_FILE>]
#
# by: Attila Gabor

import argparse
import os
import sys
import tempfile
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload


def download_file(file_id, output_path, service_account_file):
    """Download a non-empty file atomically from Google Drive."""
    if not file_id or not str(file_id).strip():
        raise ValueError("--file_id is required.")
    if not output_path or not str(output_path).strip():
        raise ValueError("--output_path is required.")
    if not os.path.exists(service_account_file):
        raise FileNotFoundError(f"Service account file not found: {service_account_file}")

    # Authenticate using the service account file
    credentials = service_account.Credentials.from_service_account_file(
        service_account_file, scopes=["https://www.googleapis.com/auth/drive"]
    )

    # Build the Drive service
    service = build("drive", "v3", credentials=credentials)

    # Request the file from Google Drive (including Shared Drives)
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)

    output_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(output_dir, exist_ok=True)

    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=output_dir, prefix=".tmp_gdrive_download_"
    )
    try:
        with os.fdopen(tmp_fd, "wb") as output:
            downloader = MediaIoBaseDownload(output, request)
            done = False
            while not done:
                status, done = downloader.next_chunk()
                if status is not None:
                    print(f"Download progress: {int(status.progress() * 100)}%")

        if os.path.getsize(tmp_path) == 0:
            raise ValueError(
                f"Downloaded file '{file_id}' is empty (0 bytes); refusing to write '{output_path}'."
            )

        os.replace(tmp_path, output_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    print(f"File downloaded successfully to {output_path}.")


def validate_arguments(args):
    """Basic validation for user inputs."""
    if not args.file_id or not str(args.file_id).strip():
        raise ValueError("--file_id is required.")
    if not args.output_path or not str(args.output_path).strip():
        raise ValueError("--output_path is required.")
    if not args.service_account_file or not os.path.exists(args.service_account_file):
        raise FileNotFoundError(
            f"Service account file not found: {args.service_account_file}"
        )


def main():
    parser = argparse.ArgumentParser(description="Download a file from Google Drive.")
    parser.add_argument(
        "--file_id", required=True, help="The ID of the Google Drive file to download."
    )
    parser.add_argument(
        "--output_path",
        required=True,
        help="The local path where the file will be saved.",
    )
    parser.add_argument(
        "--service_account_file",
        default="./service_account.json",
        help="Path to the service account JSON file (default: ./service_account.json).",
    )

    args = parser.parse_args()

    try:
        validate_arguments(args)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        download_file(args.file_id, args.output_path, args.service_account_file)
    except Exception as e:
        print(f"Failed to download file: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
import argparse
import os
import sys
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload


def upload_file(file_id, input_path, service_account_file):
    """
    Upload (update) a non-empty file on Google Drive using a service account.

    This function updates the file with ID `file_id` using the local file at `input_path`.
    It uses a resumable upload to report progress.
    """
    if not file_id or not str(file_id).strip():
        raise ValueError("--file_id is required.")
    if not input_path or not str(input_path).strip():
        raise ValueError("--input_path is required.")
    if not os.path.exists(service_account_file):
        raise FileNotFoundError(
            f"Service account file not found: {service_account_file}"
        )
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Input file not found: {input_path}")
    if os.path.getsize(input_path) == 0:
        raise ValueError(f"Refusing to upload empty (0-byte) file: {input_path}")

    # Authenticate using the service account file.
    credentials = service_account.Credentials.from_service_account_file(
        service_account_file, scopes=["https://www.googleapis.com/auth/drive"]
    )
    service = build("drive", "v3", credentials=credentials)

    # Prepare the file upload. Adjust the mimetype if your file is not CSV.
    media = MediaFileUpload(input_path, mimetype="text/csv", resumable=True)

    # Request to update the existing file on Drive.
    # https://developers.google.com/workspace/drive/api/guides/enable-shareddrives
    request = service.files().update(
        fileId=file_id, media_body=media, supportsAllDrives=True
    )

    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"Upload progress: {int(status.progress() * 100)}%")
    print(f"File uploaded successfully from '{input_path}' to file ID '{file_id}'.")


def validate_arguments(args):
    """Basic validation for user inputs."""
    if not args.file_id or not str(args.file_id).strip():
        raise ValueError("--file_id is required.")
    if not args.input_path or not str(args.input_path).strip():
        raise ValueError("--input_path is required.")
    if not args.service_account_file or not os.path.exists(args.service_account_file):
        raise FileNotFoundError(
            f"Service account file not found: {args.service_account_file}"
        )
    if not os.path.exists(args.input_path):
        raise FileNotFoundError(f"Input file not found: {args.input_path}")
    if os.path.getsize(args.input_path) == 0:
        raise ValueError(f"Refusing to upload empty (0-byte) file: {args.input_path}")


def main():
    parser = argparse.ArgumentParser(
        description="Upload (update) a file on Google Drive using a service account."
    )
    parser.add_argument(
        "--file_id", required=True, help="The ID of the Google Drive file to update."
    )
    parser.add_argument(
        "--input_path", required=True, help="The local path of the file to upload."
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
        upload_file(args.file_id, args.input_path, args.service_account_file)
    except Exception as e:
        print(f"Failed to upload file: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Fetch the builder's own disc image from Drive and upload build outputs.

Credentials and file IDs come from environment variables (GitHub Actions
secrets). Uses only the Python standard library.
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"

DEFAULT_OUTPUT_FOLDER_ID = "1_StKUyLvZmJMopt_xGQNC25lWFlq-d6I"
CHUNK_SIZE = 8 * 1024 * 1024
MAX_RETRIES = 5
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"missing secret: {name}")
    return value


def request_with_retry(req):
    for attempt in range(MAX_RETRIES):
        try:
            return urllib.request.urlopen(req, timeout=180)
        except urllib.error.HTTPError as err:
            if err.code not in RETRYABLE_HTTP or attempt == MAX_RETRIES - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == MAX_RETRIES - 1:
                raise
        time.sleep(min(2 ** attempt, 20))
    raise RuntimeError("request retry limit reached")


def access_token():
    body = urllib.parse.urlencode({
        "client_id": env("GOOGLE_CLIENT_ID"),
        "client_secret": env("GOOGLE_CLIENT_SECRET"),
        "refresh_token": env("GOOGLE_REFRESH_TOKEN"),
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body)
    try:
        with request_with_retry(req) as resp:
            return json.load(resp)["access_token"]
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(detail)
            detail = f"{parsed.get('error', '')}: {parsed.get('error_description', '')}"
        except ValueError:
            pass
        raise SystemExit(
            f"Google token refresh failed ({err.code}) {detail}\n"
            "Check that the refresh token belongs to the configured client ID "
            "and secret."
        )


def download(token, file_id, dest):
    url = (
        f"{API}/files/{urllib.parse.quote(file_id)}"
        "?alt=media&supportsAllDrives=true"
    )
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}"}
    )
    with request_with_retry(req) as resp, open(dest, "wb") as out:
        while True:
            chunk = resp.read(CHUNK_SIZE)
            if not chunk:
                break
            out.write(chunk)


def drive_headers(token):
    return {"Authorization": f"Bearer {token}"}


def find_existing_file(token, name, folder_id):
    escaped_name = name.replace("\\", "\\\\").replace("'", "\\'")
    query = f"name = '{escaped_name}' and '{folder_id}' in parents and trashed = false"
    params = urllib.parse.urlencode({
        "q": query,
        "pageSize": 100,
        "fields": "nextPageToken,files(id,name,size,md5Checksum)",
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    })
    url = f"{API}/files?{params}"

    while url:
        req = urllib.request.Request(url, headers=drive_headers(token))
        with request_with_retry(req) as resp:
            result = json.load(resp)

        files = result.get("files", [])
        if files:
            return files[0]

        next_token = result.get("nextPageToken")
        if not next_token:
            return None

        url = f"{API}/files?{urllib.parse.urlencode({
            'q': query,
            'pageSize': 100,
            'pageToken': next_token,
            'fields': 'nextPageToken,files(id,name,size,md5Checksum)',
            'supportsAllDrives': 'true',
            'includeItemsFromAllDrives': 'true',
        })}"
    return None


def initiate_resumable_upload(token, name, folder_id, size, existing):
    metadata = {"name": name}
    if not existing:
        metadata["parents"] = [folder_id]

    if existing:
        endpoint = f"{UPLOAD_API}/files/{urllib.parse.quote(existing['id'])}"
        method = "PATCH"
    else:
        endpoint = f"{UPLOAD_API}/files"
        method = "POST"

    url = endpoint + "?" + urllib.parse.urlencode({
        "uploadType": "resumable",
        "supportsAllDrives": "true",
    })

    req = urllib.request.Request(
        url,
        data=json.dumps(metadata).encode(),
        headers={
            **drive_headers(token),
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "application/octet-stream",
            "X-Upload-Content-Length": str(size),
        },
        method=method,
    )

    with request_with_retry(req) as resp:
        session_url = resp.headers.get("Location")

    if not session_url:
        raise RuntimeError("Google Drive did not return a resumable upload URL")
    return session_url


def upload_chunks(session_url, path, size):
    offset = 0
    final_result = None

    with open(path, "rb") as source:
        while offset < size:
            source.seek(offset)
            chunk = source.read(min(CHUNK_SIZE, size - offset))
            if not chunk:
                raise RuntimeError("local file ended before its recorded size")

            end = offset + len(chunk) - 1
            req = urllib.request.Request(
                session_url,
                data=chunk,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end}/{size}",
                },
                method="PUT",
            )

            try:
                resp = urllib.request.urlopen(req, timeout=180)
            except urllib.error.HTTPError as err:
                if err.code == 308:
                    acknowledged = err.headers.get("Range", "")
                    match = re.search(r"bytes=0-(\d+)", acknowledged)
                    next_offset = int(match.group(1)) + 1 if match else offset
                    if next_offset <= offset:
                        raise RuntimeError(
                            "Drive did not acknowledge the uploaded chunk."
                        )
                    offset = next_offset
                    continue
                if err.code in RETRYABLE_HTTP:
                    raise RuntimeError(
                        f"Temporary Drive upload failure ({err.code}); "
                        "rerun the workflow to retry."
                    ) from err
                raise

            with resp:
                if resp.code in (200, 201):
                    final_result = json.load(resp)
                    offset = size
                elif resp.code == 308:
                    acknowledged = resp.headers.get("Range", "")
                    match = re.search(r"bytes=0-(\d+)", acknowledged)
                    next_offset = int(match.group(1)) + 1 if match else offset
                    if next_offset <= offset:
                        raise RuntimeError("Drive did not acknowledge the chunk.")
                    offset = next_offset
                else:
                    raise RuntimeError(
                        f"Unexpected Drive upload response: HTTP {resp.code}"
                    )

    if not final_result or not final_result.get("id"):
        raise RuntimeError("Drive upload ended without a completion response")
    return final_result["id"]


def verify_uploaded_file(token, file_id, name, expected_size, expected_md5):
    url = f"{API}/files/{urllib.parse.quote(file_id)}?" + urllib.parse.urlencode({
        "fields": "id,name,size,md5Checksum",
        "supportsAllDrives": "true",
    })

    last_metadata = {}
    for attempt in range(MAX_RETRIES):
        req = urllib.request.Request(url, headers=drive_headers(token))
        with request_with_retry(req) as resp:
            last_metadata = json.load(resp)

        actual_size = int(last_metadata.get("size", -1))
        actual_md5 = last_metadata.get("md5Checksum", "").lower()

        if actual_size == expected_size and actual_md5 == expected_md5:
            return last_metadata

        if attempt < MAX_RETRIES - 1:
            time.sleep(min(2 ** attempt, 20))

    raise SystemExit(
        f"Drive verification failed for {name}: expected "
        f"{expected_size} bytes / MD5 {expected_md5}; received "
        f"{last_metadata.get('size', 'missing')} bytes / MD5 "
        f"{last_metadata.get('md5Checksum', 'missing')}."
    )


def upload(token, path, name, folder_id):
    if not os.path.isfile(path):
        raise SystemExit(f"upload input does not exist: {path}")

    size = os.path.getsize(path)
    digest = hashlib.md5()

    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
            digest.update(chunk)

    expected_md5 = digest.hexdigest()
    existing = find_existing_file(token, name, folder_id)

    print(f"{'Replacing' if existing else 'Uploading'} {name}")

    session_url = initiate_resumable_upload(
        token, name, folder_id, size, existing
    )

    file_id = upload_chunks(session_url, path, size)
    metadata = verify_uploaded_file(
        token, file_id, name, size, expected_md5
    )

    print(
        f"Verified {metadata.get('name', name)} "
        f"({int(metadata['size'])} bytes; MD5 matched)"
    )


def main():
    if len(sys.argv) < 3:
        raise SystemExit(
            "usage: ottsel-drive.py download-iso DEST | upload FILE [FILE ...]"
        )

    cmd = sys.argv[1]
    token = access_token()

    if cmd == "download-iso":
        download(token, env("DRIVE_ISO_FILE_ID"), sys.argv[2])
        print(f"disc image fetched ({os.path.getsize(sys.argv[2])} bytes)")

    elif cmd == "upload":
        folder = (
            os.environ.get("DRIVE_OUTPUT_FOLDER_ID", "").strip()
            or DEFAULT_OUTPUT_FOLDER_ID
        )

        for path in sys.argv[2:]:
            upload(token, path, os.path.basename(path), folder)

    else:
        raise SystemExit(f"unknown command: {cmd}")


if __name__ == "__main__":
    main()

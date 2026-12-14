#!/usr/bin/env python3
"""Fetch the builder's own disc image from Drive and return build outputs there.

Credentials and file IDs come from environment variables (Actions secrets).
Nothing identifying is printed. Uses only the standard library.
"""
import json
import os
import sys
import urllib.parse
import urllib.request

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"


def access_token():
    body = urllib.parse.urlencode({
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
        "refresh_token": os.environ["GOOGLE_REFRESH_TOKEN"],
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body)
    with urllib.request.urlopen(req) as resp:
        return json.load(resp)["access_token"]


def download(token, file_id, dest):
    url = f"{API}/files/{urllib.parse.quote(file_id)}?alt=media&supportsAllDrives=true"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req) as resp, open(dest, "wb") as out:
        while True:
            chunk = resp.read(8 * 1024 * 1024)
            if not chunk:
                break
            out.write(chunk)


def upload(token, path, name, folder_id):
    size = os.path.getsize(path)
    meta = {"name": name}
    if folder_id:
        meta["parents"] = [folder_id]
    req = urllib.request.Request(
        f"{UPLOAD_API}/files?uploadType=resumable&supportsAllDrives=true",
        data=json.dumps(meta).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "application/octet-stream",
            "X-Upload-Content-Length": str(size),
        },
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        session = resp.headers["Location"]
    with open(path, "rb") as fh:
        data = fh.read()
    req = urllib.request.Request(
        session,
        data=data,
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
        },
        method="PUT",
    )
    with urllib.request.urlopen(req) as resp:
        result = json.load(resp)
    if int(result.get("size", -1)) != size:
        raise SystemExit(f"upload size mismatch for {name}")
    print(f"uploaded {name} ({size} bytes)")


def main():
    token = access_token()
    cmd = sys.argv[1]
    if cmd == "download-iso":
        download(token, os.environ["DRIVE_ISO_FILE_ID"], sys.argv[2])
        print(f"disc image fetched ({os.path.getsize(sys.argv[2])} bytes)")
    elif cmd == "upload":
        folder = os.environ.get("DRIVE_OUTPUT_FOLDER_ID", "")
        for path in sys.argv[2:]:
            upload(token, path, os.path.basename(path), folder)
    else:
        raise SystemExit(f"unknown command {cmd}")


if __name__ == "__main__":
    main()

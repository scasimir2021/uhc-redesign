#!/usr/bin/env python3
"""Publish a versioned, noindex UHC preview through the HostGator cPanel API.

Run from the UHC repository on pc-black. The API token stays in Trio's ignored
vault; this script never prints it or accepts it on the command line.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import uuid


REPO = Path(__file__).resolve().parents[1]
HOST = "sh00182.hostgator.com"
USER = "dyzotjte"
DOMAIN = "uhcnursing.com"
EXPECTED_DOCROOT = "/home1/dyzotjte/public_html/website_d798c783"
TOKEN_FILE = Path("/home/user/trio/apps/admin/vault/uhc_cpanel.token")
API_BASE = f"https://{HOST}:2083/execute"


def fail(message: str) -> None:
    raise SystemExit(message)


def git(*args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=REPO, text=True, stderr=subprocess.DEVNULL
    ).strip()


def source_files() -> tuple[str, dict[str, bytes]]:
    if git("branch", "--show-current") != "gh-pages":
        fail("source_branch=expected_gh-pages")
    if git("status", "--porcelain"):
        fail("source_worktree=dirty")
    revision = git("rev-parse", "--short=12", "HEAD")
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "index.html", "assets"], cwd=REPO
    ).split(b"\0")
    names = [name.decode("utf-8") for name in tracked if name]
    if "index.html" not in names:
        fail("source_index=missing")
    files: dict[str, bytes] = {}
    for name in names:
        path = REPO / name
        if path.is_symlink() or not path.is_file():
            fail("source_file=unsafe_or_missing")
        files[name] = path.read_bytes()
    original = files["index.html"]
    if original.count(b"<head>") != 1 or b'name="robots"' in original:
        fail("source_head=unexpected")
    files["index.html"] = original.replace(
        b"<head>",
        b'<head>\n  <meta name="robots" content="noindex,nofollow" />',
        1,
    )
    return revision, files


def read_token() -> str:
    if TOKEN_FILE.is_symlink() or not TOKEN_FILE.is_file():
        fail("token_file=missing_or_unsafe")
    if stat.S_IMODE(TOKEN_FILE.stat().st_mode) & 0o077:
        fail("token_file=permissions_too_open")
    token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token:
        fail("token_file=empty")
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class CPanel:
    def __init__(self, token: str):
        self.token = token
        self.opener = urllib.request.build_opener(NoRedirect)

    def call(
        self,
        module: str,
        function: str,
        *,
        params: dict[str, str] | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
    ):
        query = urllib.parse.urlencode(params or {})
        url = f"{API_BASE}/{module}/{function}" + (f"?{query}" if query else "")
        headers = {
            "Authorization": f"cpanel {USER}:{self.token}",
            "Accept": "application/json",
        }
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers)
        try:
            with self.opener.open(req, timeout=45) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            fail(f"cpanel_http_status={exc.code}")
        except urllib.error.URLError as exc:
            fail(f"cpanel_connection_error={type(exc.reason).__name__}")
        except (ValueError, TypeError):
            fail("cpanel_response=invalid_json")
        result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
        if result.get("status") != 1:
            fail(f"cpanel_api_error={module}/{function}")
        return result.get("data")

    def list_files(self, directory: str) -> dict[str, dict]:
        entries = self.call("Fileman", "list_files", params={"dir": directory})
        if not isinstance(entries, list):
            fail("cpanel_file_listing=unexpected_shape")
        return {
            item.get("file") or item.get("name"): item
            for item in entries
            if isinstance(item, dict) and isinstance(item.get("file") or item.get("name"), str)
        }

    def upload(self, directory: str, filename: str, content: bytes) -> None:
        boundary = "TrioUHC" + uuid.uuid4().hex
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file-0"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
        result = self.call(
            "Fileman", "upload_files",
            params={"dir": directory, "overwrite": "0", "permissions": "0644"},
            body=body,
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        if not isinstance(result, dict) or result.get("succeeded") != 1 or result.get("failed") != 0:
            fail(f"upload=unverified:{filename}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true", help="Upload a new preview directory")
    args = parser.parse_args()

    revision, files = source_files()
    token = read_token()
    cpanel = CPanel(token)
    detail = cpanel.call("DomainInfo", "single_domain_data", params={"domain": DOMAIN})
    if not isinstance(detail, dict) or detail.get("documentroot") != EXPECTED_DOCROOT:
        fail("document_root=unexpected")
    preview_name = f"uhc-redesign-preview-{revision}"
    preview_dir = f"{EXPECTED_DOCROOT}/{preview_name}"
    preview_url = f"https://{DOMAIN}/{preview_name}/"
    existing = preview_name in cpanel.list_files(EXPECTED_DOCROOT)
    if args.publish:
        if existing:
            fail("preview_dir=already_exists")
        for name, content in files.items():
            relative = Path(name)
            directory = preview_dir if len(relative.parts) == 1 else f"{preview_dir}/{relative.parent.as_posix()}"
            cpanel.upload(directory, relative.name, content)
        for name, content in files.items():
            relative = Path(name)
            directory = preview_dir if len(relative.parts) == 1 else f"{preview_dir}/{relative.parent.as_posix()}"
            entry = cpanel.list_files(directory).get(relative.name)
            if not entry or int(entry.get("size") or -1) != len(content):
                fail(f"uploaded_file=size_mismatch:{name}")
        print("preview_upload=verified")
    else:
        print("preview_check=ok")
        print(f"preview_exists={str(existing).lower()}")
    print(f"revision={revision}")
    print(f"preview_url={preview_url}")
    print(f"files={len(files)}")
    print(f"index_sha256={hashlib.sha256(files['index.html']).hexdigest()}")


if __name__ == "__main__":
    main()

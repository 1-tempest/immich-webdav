"""End-to-end test: the real gateway process against a fake Immich.

CI runs this inside the built image, so it covers the exact Python and package
versions that would ship -- it is what makes automerging updates safe. It needs
only the gateway's own dependencies:

    docker run --rm -v "$PWD/tests:/tests:ro" --entrypoint python IMAGE /tests/e2e.py

The fake only knows the few endpoints the gateway calls, so this can't notice a
change in Immich's own API.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

KEY = "good-key"
PORT = 17001
BASE = f"http://127.0.0.1:{PORT}"
MODIFIED = "2026-01-02T03:04:05.000Z"
MODIFIED_EPOCH = 1767323045


def asset(asset_id, kind, name, mimetype, visibility="timeline"):
    return {
        "id": asset_id,
        "type": kind,
        "originalFileName": name,
        "originalMimeType": mimetype,
        "checksum": f"sum-{asset_id}",
        "visibility": visibility,
        "fileCreatedAt": MODIFIED,
        "fileModifiedAt": MODIFIED,
    }


ALBUMS = {
    "Mixed": [
        asset("p1", "IMAGE", "a.jpg", "image/jpeg"),
        asset("p2", "IMAGE", "a.HEIC", "image/heic"),
        asset("p3", "IMAGE", "a.jpg", "image/jpeg"),
        asset("p4", "IMAGE", "b.HEIC", "image/heic"),
        asset("v1", "VIDEO", "clip.MOV", "video/quicktime"),
        asset("v2", "VIDEO", "clip.MOV", "video/quicktime"),
        asset("s1", "AUDIO", "sound.mp3", "audio/mpeg"),
    ],
    "Photos only": [
        asset("p5", "IMAGE", "c.png", "image/png"),
        asset("v3", "VIDEO", "live.mov", "video/quicktime", "hidden"),
    ],
}


def body(asset_id, variant):
    """Distinct bytes per asset and variant, longer than one read buffer."""
    return f"{asset_id}:{variant};".encode() * 5000


class FakeImmich(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, data, headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass  # the gateway may hang up early on a ranged read

    def reply_json(self, payload, status=200):
        self.reply(status, json.dumps(payload).encode())

    def authorized(self):
        if self.headers.get("x-api-key") == KEY:
            return True
        self.reply_json({"message": "Invalid API key"}, 401)
        return False

    def do_POST(self):
        query = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self.authorized():
            return
        if self.path != "/api/search/metadata":
            return self.reply_json({}, 404)
        items = ALBUMS[query["albumIds"][0]]
        end = query["page"] * query["size"]
        page = items[end - query["size"] : end]
        more = str(query["page"] + 1) if end < len(items) else None
        self.reply_json(
            {"assets": {"items": page, "count": len(page), "nextPage": more}}
        )

    def do_GET(self):
        if not self.authorized():
            return
        url = urlparse(self.path)
        path = unquote(url.path)
        if path == "/api/albums":
            return self.reply_json([{"id": n, "albumName": n} for n in ALBUMS])
        if path.startswith("/api/albums/"):
            count = len(ALBUMS[path.removeprefix("/api/albums/")])
            return self.reply_json({"assetCount": count, "updatedAt": MODIFIED})

        match = re.fullmatch(r"/api/assets/(\w+)/(original|thumbnail)", path)
        if not match:
            return self.reply_json({}, 404)
        asset_id, endpoint = match.groups()
        if endpoint == "thumbnail" and parse_qs(url.query) != {"size": ["fullsize"]}:
            return self.reply_json({}, 400)
        data = body(asset_id, endpoint)
        requested = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if not requested:
            return self.reply(200, data)
        start = int(requested[1])
        end = int(requested[2] or len(data) - 1)
        self.reply(
            206,
            data[start : end + 1],
            [("Content-Range", f"bytes {start}-{end}/{len(data)}")],
        )


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass  # the gateway dropping a connection early is normal


def check(label, actual, expected):
    if actual != expected:
        raise AssertionError(f"{label}:\n  expected {expected!r}\n  got      {actual!r}")
    print(f"ok  {label}")


def dav(method, path, password=KEY, **headers):
    return requests.request(
        method,
        BASE + quote(path),
        auth=("anyone", password) if password else None,
        headers=headers,
        timeout=10,
    )


def listing(path):
    """{name: size} for a folder's members; size is None for a subfolder."""
    response = dav("PROPFIND", path, Depth="1")
    if response.status_code != 207:
        raise AssertionError(f"PROPFIND {path} -> HTTP {response.status_code}")
    members = {}
    for entry in ET.fromstring(response.content).iter("{DAV:}response"):
        href = unquote(urlparse(entry.findtext("{DAV:}href")).path)
        if href.rstrip("/") == path.rstrip("/"):
            continue
        is_folder = entry.find(".//{DAV:}collection") is not None
        size = entry.findtext(".//{DAV:}getcontentlength")
        members[href.rstrip("/").rsplit("/", 1)[-1]] = None if is_folder else int(size)
    return members


def check_file(path, content, content_type):
    response = dav("GET", path)
    check(f"GET {path} status", response.status_code, 200)
    check(f"GET {path} type", response.headers["Content-Type"], content_type)
    check(f"GET {path} bytes", response.content == content, True)


def wait_until(condition, what, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


def run_checks():
    check("no login", dav("PROPFIND", "/", password=None, Depth="0").status_code, 401)
    check("wrong key", dav("PROPFIND", "/", password="bad", Depth="0").status_code, 401)

    check("albums", listing("/"), {"Mixed": None, "Photos only": None})
    original = len(body("p1", "original"))
    fullsize = len(body("p2", "thumbnail"))
    check(
        "album with videos",
        listing("/Mixed/"),
        {
            "a.jpg": original,
            "a [p2].jpg": fullsize,
            "a [p3].jpg": original,
            "b.jpg": fullsize,
            "video": None,
        },
    )
    check(
        "video folder",
        listing("/Mixed/video/"),
        {"clip.MOV": original, "clip [v2].MOV": original},
    )
    check("no folder for hidden clips", listing("/Photos only/"), {"c.png": original})
    missing = dav("PROPFIND", "/Photos only/video", Depth="0")
    check("missing video folder", missing.status_code, 404)

    check_file("/Mixed/a.jpg", body("p1", "original"), "image/jpeg")
    check_file("/Mixed/a [p3].jpg", body("p3", "original"), "image/jpeg")
    check_file("/Mixed/b.jpg", body("p4", "thumbnail"), "image/jpeg")  # HEIC
    check_file("/Mixed/video/clip.MOV", body("v1", "original"), "video/quicktime")
    check_file("/Mixed/video/clip [v2].MOV", body("v2", "original"), "video/quicktime")

    video = body("v1", "original")
    part = dav("GET", "/Mixed/video/clip.MOV", Range="bytes=100-199")
    check("range status", part.status_code, 206)
    check("range header", part.headers["Content-Range"], f"bytes 100-199/{len(video)}")
    check("range bytes", part.content, video[100:200])

    head = dav("HEAD", "/Mixed/a.jpg")
    check("HEAD size", head.headers["Content-Length"], str(original))
    modified = parsedate_to_datetime(head.headers["Last-Modified"]).timestamp()
    check("modified time", int(modified), MODIFIED_EPOCH)

    refused = dav("DELETE", "/Mixed/a.jpg").status_code in (403, 405)
    check("read-only", refused, True)

    ALBUMS["Mixed"] = [a for a in ALBUMS["Mixed"] if a["type"] != "VIDEO"]
    wait_until(lambda: "video" not in listing("/Mixed/"), "the video folder to go")
    print("ok  video folder goes away with its videos")


def main():
    immich = QuietServer(("127.0.0.1", 0), FakeImmich)
    threading.Thread(target=immich.serve_forever, daemon=True).start()

    with tempfile.TemporaryDirectory() as cache_dir:
        gateway = subprocess.Popen(
            ["immich-webdav"],
            env={
                **os.environ,
                "IMMICH_URL": f"http://127.0.0.1:{immich.server_port}",
                "WEBDAV_HOST": "127.0.0.1",
                "WEBDAV_PORT": str(PORT),
                "CACHE_DIR": cache_dir,
                "CACHE_TTL_SECONDS": "0.2",
                "PAGE_SIZE": "3",  # small enough that the mixed album needs paging
            },
        )
        try:

            def answering():
                if gateway.poll() is not None:
                    raise AssertionError(f"gateway exited with {gateway.returncode}")
                try:
                    return requests.get(BASE, timeout=2).ok
                except requests.RequestException:
                    return False

            wait_until(answering, "the gateway to start")
            run_checks()

            gateway.send_signal(signal.SIGTERM)
            check("clean shutdown", gateway.wait(timeout=20), 0)
            saved = Path(cache_dir, "asset-sizes.json").is_file()
            check("sizes saved on shutdown", saved, True)
        finally:
            if gateway.poll() is None:
                gateway.kill()
                gateway.wait()
    print("all passed")


if __name__ == "__main__":
    main()

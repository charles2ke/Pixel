from __future__ import annotations

import io
import json
import struct
import threading
import time
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from random import Random

import pytest
import requests
from fastapi.testclient import TestClient
from gitdb import GitDb
from PIL import Image

import pixel.app
from pixel import archive as archive_names
from pixel import metadata, store
from pixel.app import GitDbError, create_app, strip_referrer
from pixel.audit import AuditLog
from pixel.config import Settings
from pixel.github import commit_files, repository_access
from pixel.sessions import LoginThrottle
from tests.conftest import (
    AUDIT_REPO,
    DATA_REPO,
    FRIEND,
    OWNER,
    SHARE,
    STRANGER,
    jpeg,
    make_client,
    mp4,
    sign_in,
)
from tests.fake_github import FakeGitHub, ServerThread

SUMMER = "2024-07-14T18:32:05+02:00"


def create_album(client: TestClient, title: str = "Holidays") -> str:
    response = client.post("/api/albums", json={"title": title, "description": "Summer"})
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def upload(client: TestClient, album: str, name: str, data: bytes, thumb: bytes | None = None):
    files = {"file": (name, data, "application/octet-stream")}
    if thumb is not None:
        files["thumb"] = ("thumb.jpg", thumb, "image/jpeg")
    return client.post(f"/api/albums/{album}/media", files=files)


def exif(date: str = "2024:07:14 18:32:05", offset: str | None = "+02:00", *, endian: str = "<") -> bytes:
    """EXIF as cameras write it: when the photo was taken, in the Exif sub-IFD."""
    data = Image.Exif()
    data.endian = endian
    taken = data.get_ifd(0x8769)
    taken[0x9003] = date
    if offset:
        taken[0x9011] = offset
    return data.tobytes()


def photo(kind: str = "JPEG", exif_data: bytes | None = None) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "teal").save(buffer, kind, exif=exif() if exif_data is None else exif_data)
    return buffer.getvalue()


def movie(moment: datetime | None, *, version: int = 0) -> bytes:
    """An MP4 whose movie header, after the media data as cameras write it, says when it was made."""
    seconds = int((moment - datetime(1904, 1, 1, tzinfo=UTC)).total_seconds()) if moment else 0
    times = struct.pack(">QQ", seconds, seconds) if version else struct.pack(">II", seconds, seconds)
    header = bytes([version, 0, 0, 0]) + times + struct.pack(">I", 1000) + bytes(8 if version else 4)
    mvhd = struct.pack(">I4s", 8 + len(header), b"mvhd") + header
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    return mp4(0) + struct.pack(">I4s", 72, b"mdat") + bytes(64) + moov


# ---------------------------------------------------------------- privacy
def test_private_repository_hides_everything_from_anonymous_visitors(client: TestClient) -> None:
    session = client.get("/api/session").json()
    assert session["signed_in"] is False
    assert session["access"]["can_view"] is False
    assert client.get("/api/albums").status_code == 401


def test_rejected_unknown_mutation_does_not_clear_shared_albums(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixel.shares import SharedAlbums

    cleared = False

    def clear(_: SharedAlbums) -> None:
        nonlocal cleared
        cleared = True

    monkeypatch.setattr(SharedAlbums, "clear", clear)
    assert client.post("/api/does-not-exist").status_code == 404
    assert cleared is False


def test_partial_mutation_failure_clears_shared_albums(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(client, OWNER)

    cleared = False

    def clear(_: object) -> None:
        nonlocal cleared
        cleared = True

    def partial(*_: object, **__: object) -> dict[str, object]:
        raise GitDbError("commit succeeded but the response failed")

    monkeypatch.setattr("pixel.shares.SharedAlbums.clear", clear)
    monkeypatch.setattr(store, "delete_media", partial)
    assert client.delete("/api/media/does-not-exist").status_code == 502
    assert cleared is True


def test_favourite_ids_response_is_ids_only(client: TestClient) -> None:
    sign_in(client, OWNER)
    assert client.get("/api/favourites/ids").json() == {"ids": []}


def test_preview_download_and_render_is_bounded(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    sign_in(client, OWNER)
    album = create_album(client)
    item = upload(client, album, "phone.heic", b"\x00\x00\x00\x18ftypheic....").json()

    active = 0
    maximum = 0

    class Raw:
        status = 200
        headers: dict[str, str] = {}

        def iter_bytes(self) -> Iterator[bytes]:
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            time.sleep(0.02)
            yield b"heic"
            active -= 1

    monkeypatch.setattr("pixel.app.open_raw", lambda *_args, **_kwargs: Raw())
    monkeypatch.setattr("pixel.app.images.render", lambda *_args, **_kwargs: jpeg())

    with ThreadPoolExecutor(max_workers=5) as pool:
        responses = list(pool.map(lambda _: client.get(f"/api/media/{item['id']}/preview"), range(5)))
    assert all(response.status_code == 200 for response in responses)
    assert maximum == 2


def test_public_repository_is_readable_but_not_writable_anonymously(
    github: tuple[FakeGitHub, str], settings: Settings
) -> None:
    state, _ = github
    with make_client(settings) as owner:
        sign_in(owner, OWNER)
        album = create_album(owner)
        media = upload(owner, album, "beach.jpg", jpeg(), jpeg("blue", (8, 8))).json()["id"]
    state.repos[DATA_REPO].private = False
    with make_client(settings) as guest:
        assert guest.get("/api/session").json()["access"] == {
            "can_view": True,
            "can_write": False,
            "is_admin": False,
            "private": False,
        }
        albums = guest.get("/api/albums").json()["albums"]
        assert [a["id"] for a in albums] == [album]
        assert guest.get(f"/api/media/{media}/original").content == jpeg()
        assert guest.post("/api/albums", json={"title": "x"}).status_code == 401
        assert upload(guest, album, "x.jpg", jpeg()).status_code == 401


def test_sign_in_follows_repository_permissions(client: TestClient) -> None:
    assert client.post("/api/login", json={"token": "nope"}).status_code == 401
    denied = client.post("/api/login", json={"token": STRANGER})
    assert denied.status_code == 403
    assert "stranger" in denied.json()["detail"]
    sign_in(client, FRIEND)
    session = client.get("/api/session").json()
    assert session["user"]["login"] == "friend"
    assert session["access"]["can_view"] is True
    assert session["access"]["can_write"] is False
    assert client.get("/api/albums").json() == {"albums": []}
    assert client.post("/api/albums", json={"title": "Mine"}).status_code == 403


def test_session_cookie_is_http_only_and_token_is_never_returned(client: TestClient) -> None:
    response = client.post("/api/login", json={"token": OWNER})
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert OWNER not in response.text
    assert OWNER not in client.get("/api/session").text


def test_trusted_forwarded_https_sets_a_secure_session_cookie(settings: Settings) -> None:
    with make_client(replace(settings, trust_proxy=True)) as client:
        response = client.post("/api/login", json={"token": OWNER}, headers={"X-Forwarded-Proto": "https"})
    assert "Secure" in response.headers["set-cookie"]


def test_trusted_proxy_falls_back_to_direct_https_for_session_cookie(settings: Settings) -> None:
    with TestClient(
        create_app(replace(settings, trust_proxy=True)),
        base_url="https://testserver",
        headers={"X-Pixel": "1"},
    ) as client:
        response = client.post("/api/login", json={"token": OWNER})
    assert "Secure" in response.headers["set-cookie"]


def test_signing_in_again_replaces_the_previous_session(client: TestClient) -> None:
    sign_in(client, OWNER)
    old = client.cookies.get("pixel_session")
    sign_in(client, FRIEND)
    new = client.cookies.get("pixel_session")
    assert old and new and old != new
    for sid, signed_in in ((old, False), (new, True)):
        response = client.get("/api/session", headers={"Cookie": f"pixel_session={sid}"})
        assert response.json()["signed_in"] is signed_in


def test_failed_sign_ins_are_throttled_per_client(settings: Settings) -> None:
    with make_client(replace(settings, trust_proxy=True)) as client:
        attacker = {"X-Forwarded-For": "198.51.100.7"}
        for _ in range(5):
            assert client.post("/api/login", json={"token": "nope"}, headers=attacker).status_code == 401
            denied = client.post("/api/login", json={"token": STRANGER}, headers=attacker)
            assert denied.status_code == 403
        throttled = client.post("/api/login", json={"token": OWNER}, headers=attacker)
        assert throttled.status_code == 429
        assert int(throttled.headers["retry-after"]) > 0
        # A forged leading address does not escape the limit.
        forged = {"X-Forwarded-For": "203.0.113.9, 198.51.100.7"}
        assert client.post("/api/login", json={"token": OWNER}, headers=forged).status_code == 429
        other = {"X-Forwarded-For": "192.0.2.1"}
        assert client.post("/api/login", json={"token": OWNER}, headers=other).status_code == 200
        events = client.get("/api/audit").json()["events"]
    assert "sign_in_throttled" in [event["event"] for event in events]


@pytest.mark.parametrize("outcome", ["failure", "success", "error"])
def test_in_flight_sign_in_reserves_last_attempt(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from pixel.app import current_user

    entered = threading.Event()
    release = threading.Event()

    def blocked_user(github_client):
        entered.set()
        assert release.wait(timeout=10)
        if outcome == "error":
            raise RuntimeError("unexpected error")
        return current_user(github_client)

    with make_client(settings) as client:
        for _ in range(9):
            assert client.post("/api/login", json={"token": "nope"}).status_code == 401
        monkeypatch.setattr("pixel.app.current_user", blocked_user)
        token = OWNER if outcome == "success" else "nope"
        with ThreadPoolExecutor(max_workers=21) as pool:
            pending = pool.submit(client.post, "/api/login", json={"token": token})
            try:
                assert entered.wait(timeout=10)
                requests = [pool.submit(client.post, "/api/login", json={"token": "nope"}) for _ in range(20)]
                assert all(request.result(timeout=10).status_code == 429 for request in requests)
            finally:
                release.set()
            if outcome == "error":
                with pytest.raises(RuntimeError, match="unexpected error"):
                    pending.result(timeout=10)
            else:
                assert pending.result(timeout=10).status_code == (401 if outcome == "failure" else 200)
        monkeypatch.setattr("pixel.app.current_user", current_user)
        expected = 429 if outcome == "failure" else 200
        assert client.post("/api/login", json={"token": OWNER}).status_code == expected


def test_throttle_does_not_evict_in_flight_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr("pixel.sessions.time.monotonic", lambda: now[0])
    throttle = LoginThrottle(limit=2, window_seconds=10, max_clients=1)
    assert throttle.reserve("first") == 0
    throttle.finish("first", failed=True)
    assert throttle.reserve("first") == 0
    assert throttle.reserve("first") > 0
    assert throttle.reserve("second") > 0
    now[0] = 11
    assert throttle.reserve("second") > 0
    throttle.finish("first", failed=False)
    assert throttle.reserve("second") == 0
    throttle.finish("second", failed=False)
    assert throttle.reserve("first") == 0
    throttle.finish("first", failed=False)


def test_security_headers_are_set(settings: Settings) -> None:
    with make_client(settings) as client:
        response = client.get("/api/session")
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["cross-origin-opener-policy"] == "same-origin"
        assert response.headers["cross-origin-resource-policy"] == "same-origin"
        assert "noindex" in response.headers["x-robots-tag"]
        assert "geolocation=()" in response.headers["permissions-policy"]
        assert "browsing-topics=()" in response.headers["permissions-policy"]
        assert response.headers["cache-control"] == "no-store"
        assert "strict-transport-security" not in response.headers
        robots = client.get("/robots.txt")
        assert robots.status_code == 200 and "Disallow: /" in robots.text
    with TestClient(create_app(settings), base_url="https://testserver") as secure:
        assert "max-age=" in secure.get("/").headers["strict-transport-security"]


def test_anonymous_permissions_use_the_configured_ttl(
    github: tuple[FakeGitHub, str], settings: Settings
) -> None:
    state, _ = github
    state.repos[DATA_REPO].private = False
    with make_client(replace(settings, permission_ttl_seconds=0)) as client:
        assert client.get("/api/session").json()["access"]["can_view"] is True
        state.repos[DATA_REPO].private = True
        assert client.get("/api/session").json()["access"]["can_view"] is False


def test_authenticated_access_requires_pull_permission() -> None:
    class Response:
        status_code = 200

        @staticmethod
        def json() -> dict:
            return {"private": True, "permissions": {"admin": False, "push": False, "pull": False}}

    class Client:
        @staticmethod
        def request(*_args: object, **_kwargs: object) -> Response:
            return Response()

    access = repository_access(Client(), DATA_REPO)
    assert access.can_view is False
    assert access.can_write is False


def test_authenticated_write_permission_implies_view_permission() -> None:
    class Response:
        status_code = 200

        @staticmethod
        def json() -> dict:
            return {"private": True, "permissions": {"admin": False, "push": True, "pull": False}}

    class Client:
        @staticmethod
        def request(*_args: object, **_kwargs: object) -> Response:
            return Response()

    access = repository_access(Client(), DATA_REPO)
    assert access.can_view is True
    assert access.can_write is True


def test_revoked_access_takes_effect(github: tuple[FakeGitHub, str], fast_permissions: Settings) -> None:
    state, _ = github
    with make_client(fast_permissions) as owner:
        sign_in(owner, OWNER)
        album = create_album(owner)
        media = upload(owner, album, "a.jpg", jpeg()).json()["id"]
    with make_client(fast_permissions) as friend:
        sign_in(friend, FRIEND)
        assert friend.get(f"/api/media/{media}/download").status_code == 200
        del state.repos[DATA_REPO].roles["friend"]
        assert friend.get(f"/api/albums/{album}").status_code == 403
        assert friend.get(f"/api/media/{media}/download").status_code == 403


def test_permission_refresh_error_fails_closed(
    fast_permissions: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    with make_client(fast_permissions) as client:
        sign_in(client, FRIEND)

        def unavailable(*_args: object) -> None:
            raise GitDbError("GitHub temporarily unavailable")

        with monkeypatch.context() as patch:
            patch.setattr("pixel.app.repository_access", unavailable)
            assert client.get("/api/albums").status_code == 403

        assert client.get("/api/albums").status_code == 200


def test_mutations_require_the_csrf_header(settings: Settings) -> None:
    with TestClient(create_app(settings)) as bare:
        assert bare.post("/api/login", json={"token": OWNER}).status_code == 403
        bare.post("/api/login", json={"token": OWNER}, headers={"X-Pixel": "1"})
        assert bare.post("/api/albums", json={"title": "x"}).status_code == 403
        assert bare.patch("/api/albums/a", json={"title": "x"}).status_code == 403
        assert bare.post("/api/albums/a/media/delete", json={"ids": ["b"]}).status_code == 403


# ---------------------------------------------------------- albums/media
def test_upload_commits_photo_thumbnail_and_gitdb_documents(
    github: tuple[FakeGitHub, str], client: TestClient
) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album = create_album(client)
    photo = jpeg()
    thumb = jpeg("green", (16, 12))
    response = upload(client, album, "Beach day.jpg", photo, thumb)
    assert response.status_code == 201, response.text
    item = response.json()
    assert item["kind"] == "photo" and item["mime"] == "image/jpeg" and item["has_thumb"]
    assert item["uploaded_by"] == "charles2ke"

    files = state.files(DATA_REPO)
    assert files[f"media/{album}/{item['id']}.jpg"] == photo
    assert files[f"media/{album}/{item['id']}.thumb.jpg"] == thumb
    document = json.loads(files[f"data/media/{item['id']}.json"])
    assert document["album"] == album and document["filename"] == "Beach day.jpg"
    assert json.loads(files[f"data/albums/{album}.json"])["cover"] == item["id"]
    assert "data/_index/media/album.json" in files

    detail = client.get(f"/api/albums/{album}").json()
    assert detail["title"] == "Holidays"
    assert [i["id"] for i in detail["items"]] == [item["id"]]
    albums = client.get("/api/albums").json()["albums"]
    assert albums[0]["cover"] == item["id"]

    thumb_response = client.get(f"/api/media/{item['id']}/thumb")
    assert thumb_response.content == thumb
    assert thumb_response.headers["content-type"] == "image/jpeg"
    assert thumb_response.headers["cache-control"] == "no-store"
    original = client.get(f"/api/media/{item['id']}/original")
    assert original.content == photo
    assert original.headers["content-disposition"].startswith("inline")
    assert original.headers["cache-control"] == "no-store"
    download = client.get(f"/api/media/{item['id']}/download")
    assert download.content == photo
    assert download.headers["content-disposition"].startswith("attachment")
    assert download.headers["cache-control"] == "no-store"
    assert "Beach%20day.jpg" in download.headers["content-disposition"]


def test_video_supports_range_requests_for_playback(client: TestClient) -> None:
    sign_in(client, OWNER)
    album = create_album(client)
    video = mp4()
    item = upload(client, album, "clip.mp4", video).json()
    assert item["kind"] == "video" and item["mime"] == "video/mp4" and not item["has_thumb"]
    partial = client.get(f"/api/media/{item['id']}/original", headers={"Range": "bytes=100-199"})
    assert partial.status_code == 206
    assert partial.content == video[100:200]
    assert partial.headers["content-range"] == f"bytes 100-199/{len(video)}"
    assert partial.headers["content-type"] == "video/mp4"
    assert partial.headers["accept-ranges"] == "bytes"
    assert client.get(f"/api/media/{item['id']}/thumb").status_code == 404


def test_revoking_share_invalidates_open_guest(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    with make_client(replace(settings, share_token=SHARE)) as client:
        sign_in(client, OWNER)
        album = create_album(client)
        item = upload(client, album, "photo.jpg", jpeg(), jpeg()).json()
        share = client.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
        link = share["link"]
        _, share_id, secret = link.lstrip("#/").split("/")
        assert client.post(f"/api/shared/{share_id}/open", json={"secret": secret}).status_code == 200
        refs = []
        original_open_raw = pixel.app.open_raw

        def capture_ref(*args, **kwargs):
            refs.append(args[2])
            return original_open_raw(*args, **kwargs)

        monkeypatch.setattr(pixel.app, "open_raw", capture_ref)
        assert client.get(f"/api/shared/{share_id}/media/{item['id']}/thumb").status_code == 200
        assert client.get(f"/api/shared/{share_id}/media/{item['id']}/view").status_code == 200
        assert len(refs) == 2 and refs[0] == refs[1] and refs[0] != settings.branch
        assert client.delete(f"/api/shares/{share_id}").status_code == 200
        assert client.get(f"/api/shared/{share_id}/media/{item['id']}/thumb").status_code == 404


def test_shared_video_ranges_reuse_cached_immutable_revision(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_library import place_video

    original_resolve = GitDb.resolve_ref
    resolved = 0

    def resolve(db: GitDb, *, refresh: bool = False) -> str:
        nonlocal resolved
        resolved += 1
        return original_resolve(db, refresh=refresh)

    monkeypatch.setattr(GitDb, "resolve_ref", resolve)
    with make_client(replace(settings, share_token=SHARE)) as client:
        sign_in(client, OWNER)
        album = create_album(client)
        video = place_video()
        item = upload(client, album, "clip.mp4", video).json()
        link = client.post(f"/api/albums/{album}/shares", json={"days": 1}).json()["link"]
        _, share_id, secret = link.lstrip("#/").split("/")
        assert client.post(f"/api/shared/{share_id}/open", json={"secret": secret}).status_code == 200
        after_open = resolved
        assert resolved >= 1
        partial = client.get(
            f"/api/shared/{share_id}/media/{item['id']}/view",
            headers={"Range": "bytes=100-199"},
        )
        assert partial.status_code == 206
        assert resolved == after_open


def test_rejects_files_that_are_not_photos_or_videos(client: TestClient) -> None:
    sign_in(client, OWNER)
    album = create_album(client)
    assert upload(client, album, "evil.html", b"<script>alert(1)</script>").status_code == 415
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    assert upload(client, album, "evil.svg", svg).status_code == 415
    assert upload(client, album, "empty.jpg", b"").status_code == 422


def test_rejects_uploads_above_the_limit(settings: Settings) -> None:
    with make_client(replace(settings, max_upload_bytes=1024)) as client:
        sign_in(client, OWNER)
        album = create_album(client)
        assert upload(client, album, "big.mp4", mp4(8192)).status_code == 413


def test_bad_thumbnail_is_dropped_not_stored(client: TestClient) -> None:
    sign_in(client, OWNER)
    album = create_album(client)
    item = upload(client, album, "a.jpg", jpeg(), b"<html>").json()
    assert item["has_thumb"] is False


def test_upload_records_when_a_photo_was_taken(github: tuple[FakeGitHub, str], client: TestClient) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album = create_album(client)
    taken = upload(client, album, "sunset.jpg", photo()).json()
    assert taken["taken_at"] == SUMMER
    assert upload(client, album, "scan.jpg", jpeg()).json()["taken_at"] is None
    document = json.loads(state.files(DATA_REPO)[f"data/media/{taken['id']}.json"])
    assert document["taken_at"] == SUMMER
    items = client.get(f"/api/albums/{album}").json()["items"]
    assert [item["taken_at"] for item in items] == [SUMMER, None]


def test_memories_show_this_month_in_earlier_years(client: TestClient) -> None:
    sign_in(client, OWNER)
    holidays = create_album(client, "Holidays")
    winter = create_album(client, "Winter")
    ids = {
        name: upload(client, album, f"{name}.jpg", photo("JPEG", exif(date, None))).json()["id"]
        for name, album, date in [
            ("two-years", holidays, "2024:12:14 10:00:00"),
            ("last-year", winter, "2025:12:03 08:00:00"),
            ("july", holidays, "2025:07:14 09:00:00"),
            ("this-year", winter, "2026:12:01 09:00:00"),
        ]
    }
    # Filmed at 23:30 UTC: already the next day for a viewer one hour east of UTC.
    clip = upload(client, winter, "clip.mp4", movie(datetime(2023, 12, 13, 23, 30, tzinfo=UTC))).json()["id"]

    found = client.get("/api/memories", params={"date": "2026-12-14", "offset": 60})
    assert found.status_code == 200, found.text
    body = found.json()
    assert body["date"] == "2026-12-14"
    assert [(item["id"], item["memory_date"]) for item in body["items"]] == [
        (clip, "2023-12-14"),
        (ids["two-years"], "2024-12-14"),
        (ids["last-year"], "2025-12-03"),
    ]
    assert [item["album_title"] for item in body["items"]] == ["Winter", "Holidays", "Winter"]
    utc = client.get("/api/memories", params={"date": "2026-12-14"}).json()["items"]
    assert utc[0]["memory_date"] == "2023-12-13"
    assert client.get("/api/memories", params={"date": "2026-07-01"}).json()["items"][0]["id"] == ids["july"]
    assert client.get("/api/memories", params={"date": "2026-12-14"}).headers["cache-control"] == "no-store"
    assert client.get("/api/memories", params={"date": "14/12/2026"}).status_code == 422
    assert client.get("/api/memories", params={"offset": 900}).status_code == 422
    events = [e for e in client.get("/api/audit").json()["events"] if e["event"] == "view_memories"]
    assert len(events) == 4 and events[0]["count"] == 3


def test_memories_follow_repository_access(settings: Settings) -> None:
    with make_client(settings) as guest:
        assert guest.get("/api/memories").status_code == 401
    with make_client(settings) as friend:
        sign_in(friend, FRIEND)
        assert friend.get("/api/memories", params={"date": "2026-12-14"}).json()["items"] == []


def test_memories_use_historical_time_zone_rules(client: TestClient) -> None:
    sign_in(client, OWNER)
    album = create_album(client)
    winter = upload(client, album, "winter.mp4", movie(datetime(2025, 10, 31, 23, 30, tzinfo=UTC))).json()[
        "id"
    ]
    summer = upload(client, album, "summer.mp4", movie(datetime(2025, 10, 1, 23, 30, tzinfo=UTC))).json()[
        "id"
    ]
    camera = upload(client, album, "camera.jpg", photo("JPEG", exif("2025:10:31 23:30:00", "+02:00"))).json()[
        "id"
    ]

    params = {"date": "2026-10-14", "offset": 60, "timezone": "Europe/London"}
    response = client.get("/api/memories", params=params)
    assert response.status_code == 200
    assert [(item["id"], item["memory_date"]) for item in response.json()["items"]] == [
        (summer, "2025-10-02"),
        *sorted([(winter, "2025-10-31"), (camera, "2025-10-31")]),
    ]
    assert client.get("/api/memories", params={**params, "timezone": "Not/A_Zone"}).status_code == 422
    assert client.get("/api/memories", params={**params, "timezone": "../UTC"}).status_code == 422


def test_memory_dates_use_the_upload_time_without_a_date_taken() -> None:
    from zoneinfo import ZoneInfo

    uploaded = {"_created_at": "2025-12-31T23:30:00Z"}
    assert store.memory_date(uploaded) == datetime(2025, 12, 31).date()
    assert store.memory_date(uploaded, 60) == datetime(2026, 1, 1).date()
    assert store.memory_date({**uploaded, "taken_at": "2024-07-14T18:32:05+02:00"}, -600).isoformat() == (
        "2024-07-14"
    )
    assert store.memory_date({**uploaded, "taken_at": "garbage"}) == datetime(2025, 12, 31).date()
    assert store.memory_date(uploaded, 60, ZoneInfo("Europe/London")) == datetime(2025, 12, 31).date()
    summer = {"_created_at": "2025-07-31T23:30:00Z"}
    assert store.memory_date(summer, 0, ZoneInfo("Europe/London")) == datetime(2025, 8, 1).date()
    assert store.memory_date({}) is None


def test_a_file_the_album_already_holds_is_not_stored_again(
    github: tuple[FakeGitHub, str], client: TestClient
) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album = create_album(client)
    thumb = jpeg("green", (16, 12))
    first = upload(client, album, "beach.jpg", jpeg(), thumb)
    assert first.status_code == 201 and first.json()["duplicate"] is False
    head = state.repos[DATA_REPO].heads["main"]

    again = upload(client, album, "beach (1).jpg", jpeg())
    assert again.status_code == 200, again.text
    assert again.json()["duplicate"] is True
    assert again.json()["id"] == first.json()["id"] and again.json()["filename"] == "beach.jpg"
    assert state.repos[DATA_REPO].heads["main"] == head

    # Another album may hold the same photo, and a thumbnail is not a photo of the album.
    assert upload(client, create_album(client, "Best of"), "beach.jpg", jpeg()).status_code == 201
    assert upload(client, album, "small.jpg", thumb).status_code == 201
    assert len(client.get(f"/api/albums/{album}").json()["items"]) == 2
    events = client.get("/api/audit").json()["events"]
    assert [event["event"] for event in events].count("upload") == 3


def test_identical_files_uploaded_together_are_stored_once(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_blob = store.create_blob

    def slow_create_blob(db, data: bytes) -> str:
        time.sleep(0.3)  # keep every upload in flight at once
        return create_blob(db, data)

    monkeypatch.setattr(store, "create_blob", slow_create_blob)
    with ServerThread(create_app(settings)) as pixel:
        headers = {"X-Pixel": "1"}
        login = requests.post(f"{pixel.url}/api/login", json={"token": OWNER}, headers=headers, timeout=10)
        assert login.status_code == 200, login.text
        cookies = login.cookies.get_dict()
        album = requests.post(
            f"{pixel.url}/api/albums", json={"title": "Race"}, headers=headers, cookies=cookies, timeout=10
        ).json()["id"]

        def send(name: str) -> requests.Response:
            files = {"file": (name, jpeg(), "image/jpeg")}
            url = f"{pixel.url}/api/albums/{album}/media"
            return requests.post(url, files=files, headers=headers, cookies=cookies, timeout=30)

        with ThreadPoolExecutor(4) as pool:
            responses = list(pool.map(send, ["a.jpg", "b.jpg", "c.jpg", "d.jpg"]))
        items = requests.get(f"{pixel.url}/api/albums/{album}", cookies=cookies, timeout=10).json()["items"]
    assert sorted(response.status_code for response in responses) == [200, 200, 200, 201]
    assert len({response.json()["id"] for response in responses}) == 1
    assert len(items) == 1


def test_upload_detects_media_moved_while_blob_is_uploaded(
    github: tuple[FakeGitHub, str], client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, _ = github
    sign_in(client, OWNER)
    source = create_album(client, "Source")
    target = create_album(client, "Target")
    moved = upload(client, source, "original.jpg", jpeg()).json()["id"]
    blob_ready, resume = threading.Event(), threading.Event()
    create_blob = store.create_blob

    def pause_upload(db, data: bytes) -> str:
        sha = create_blob(db, data)
        blob_ready.set()
        assert resume.wait(10)
        return sha

    with make_client(settings) as uploader:
        sign_in(uploader, OWNER)
        assert uploader.get(f"/api/albums/{source}").json()["items"][0]["id"] == moved
        monkeypatch.setattr(store, "create_blob", pause_upload)
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(upload, uploader, target, "copy.jpg", jpeg())
            try:
                assert blob_ready.wait(10)
                response = client.post(
                    f"/api/albums/{source}/media/move", json={"ids": [moved], "album": target}
                )
                assert response.status_code == 200, response.text
                head = state.repos[DATA_REPO].heads["main"]
            finally:
                resume.set()
            result = pending.result(timeout=10)

    assert result.status_code == 200, result.text
    assert result.json()["duplicate"] is True and result.json()["id"] == moved
    assert state.repos[DATA_REPO].heads["main"] == head
    assert [item["id"] for item in client.get(f"/api/albums/{target}").json()["items"]] == [moved]
    assert [event["event"] for event in client.get("/api/audit").json()["events"]].count("upload") == 1


def test_delete_media_and_album(github: tuple[FakeGitHub, str], client: TestClient) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album = create_album(client)
    first = upload(client, album, "a.jpg", jpeg(), jpeg("blue", (8, 8))).json()["id"]
    second = upload(client, album, "b.jpg", jpeg("yellow")).json()["id"]
    assert client.delete(f"/api/albums/{album}").status_code == 409

    assert client.delete(f"/api/media/{first}").status_code == 200
    files = state.files(DATA_REPO)
    assert not any(path.startswith(f"media/{album}/{first}") for path in files)
    assert json.loads(files[f"data/albums/{album}.json"])["cover"] == second

    assert client.delete(f"/api/media/{second}").status_code == 200
    assert client.delete(f"/api/albums/{album}").status_code == 200
    assert client.get(f"/api/albums/{album}").status_code == 404


def test_invalid_ids_are_rejected(client: TestClient) -> None:
    sign_in(client, OWNER)
    assert client.get("/api/albums/..%2F..%2Fetc").status_code == 404
    assert client.get("/api/media/bad..id/original").status_code == 404


def test_media_paths_outside_the_media_root_are_never_served(settings: Settings) -> None:
    assert store.safe_media_path(settings, "media/a/b.jpg") == "media/a/b.jpg"
    assert store.safe_media_path(settings, "data/albums/x.json") is None
    assert store.safe_media_path(settings, "media/../data/x.json") is None
    assert store.safe_media_path(settings, None) is None


# ------------------------------------------------------ editing and bulk
def test_album_title_description_and_cover_can_be_edited(client: TestClient) -> None:
    sign_in(client, OWNER)
    album = create_album(client)
    upload(client, album, "a.jpg", jpeg())
    second = upload(client, album, "b.jpg", jpeg("blue")).json()["id"]
    foreign = upload(client, create_album(client, "Other"), "c.jpg", jpeg("green")).json()["id"]

    edited = client.patch(
        f"/api/albums/{album}", json={"title": " Rome ", "description": "Day 1\r\nDay 2", "cover": second}
    )
    assert edited.status_code == 200, edited.text
    assert [edited.json()[key] for key in ("title", "description", "cover")] == [
        "Rome",
        "Day 1\nDay 2",
        second,
    ]
    listed = {entry["id"]: entry for entry in client.get("/api/albums").json()["albums"]}
    assert (listed[album]["title"], listed[album]["cover"], listed[album]["count"]) == ("Rome", second, 2)

    for invalid in ({"cover": foreign}, {"cover": "../x"}, {"title": " "}, {}):
        assert client.patch(f"/api/albums/{album}", json=invalid).status_code == 422
    assert client.patch(f"/api/albums/{album}", json={"cover": None}).json()["cover"] is None


def test_photo_title_and_caption_can_be_edited(github: tuple[FakeGitHub, str], client: TestClient) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album = create_album(client)
    item = upload(client, album, "IMG_1.jpg", jpeg()).json()
    assert (item["title"], item["description"]) == ("IMG_1", "")

    response = client.patch(
        f"/api/media/{item['id']}", json={"title": "Sunset", "description": "From the pier"}
    )
    assert response.status_code == 200, response.text
    shown = client.get(f"/api/albums/{album}").json()["items"][0]
    assert (shown["title"], shown["description"]) == ("Sunset", "From the pier")
    document = json.loads(state.files(DATA_REPO)[f"data/media/{item['id']}.json"])
    assert document["description"] == "From the pier" and document["path"].endswith(".jpg")
    assert client.patch(f"/api/media/{item['id']}", json={"description": "x" * 1001}).status_code == 422

    # Captions keep their line breaks; tabs become spaces and other control characters go.
    caption = client.patch(
        f"/api/media/{item['id']}", json={"description": " Day one\r\nAt the\tbeach\x07\n"}
    )
    assert caption.json()["description"] == "Day one\nAt the beach"


def test_moving_media_moves_files_documents_and_covers(
    github: tuple[FakeGitHub, str], client: TestClient
) -> None:
    state, _ = github
    sign_in(client, OWNER)
    source = create_album(client, "Source")
    target = create_album(client, "Target")
    photo, thumb = jpeg(), jpeg("green", (8, 8))
    moved = upload(client, source, "a.jpg", photo, thumb).json()["id"]
    kept = upload(client, source, "b.jpg", jpeg("blue")).json()["id"]

    response = client.post(f"/api/albums/{source}/media/move", json={"ids": [moved], "album": target})
    assert response.json() == {"moved": 1}, response.text

    files = state.files(DATA_REPO)
    assert files[f"media/{target}/{moved}.jpg"] == photo
    assert files[f"media/{target}/{moved}.thumb.jpg"] == thumb
    assert not any(path.startswith(f"media/{source}/{moved}") for path in files)
    assert json.loads(files[f"data/media/{moved}.json"])["album"] == target
    index = json.loads(files["data/_index/media/album.json"])["values"]
    assert (index[source], index[target]) == ([kept], [moved])
    albums = {entry["id"]: entry for entry in client.get("/api/albums").json()["albums"]}
    assert (albums[source]["cover"], albums[target]["cover"]) == (kept, moved)
    assert [item["id"] for item in client.get(f"/api/albums/{target}").json()["items"]] == [moved]
    assert client.get(f"/api/media/{moved}/original").content == photo

    move = f"/api/albums/{source}/media/move"
    assert client.post(move, json={"ids": [kept], "album": source}).status_code == 422
    assert client.post(move, json={"ids": [moved], "album": target}).status_code == 409
    assert client.post(move, json={"ids": [kept], "album": "missing"}).status_code == 404
    assert client.post(move, json={"ids": [], "album": target}).status_code == 422


def test_move_keeps_copies_when_metadata_commit_reports_an_error(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    media_id = store.new_id()
    source_id, target_id = store.new_id(), store.new_id()
    item = {"_id": media_id, "path": f"media/{source_id}/{media_id}.jpg"}
    source = {"_id": source_id, "cover": media_id}
    target = {"_id": target_id, "title": "Target"}
    path = item["path"]
    commits: list[tuple[object, ...]] = []

    class Batch:
        @staticmethod
        def put(*_args: object) -> None:
            pass

        @staticmethod
        def commit() -> None:
            raise GitDbError("GitHub accepted the commit but the response was lost")

    class Db:
        @staticmethod
        def batch(_message: str) -> Batch:
            return Batch()

    def fake_commit_files(*args: object, **_kwargs: object) -> None:
        commits.append(args)

    monkeypatch.setattr(store, "get_album", lambda _db, album_id: source if album_id == source_id else target)
    monkeypatch.setattr(store, "album_media", lambda _db, _album_id: [item])
    monkeypatch.setattr(store, "media_files", lambda _settings, _item, _action: [path])
    monkeypatch.setattr(store, "_existing_files", lambda _db, moves: {path: "blob-sha"})
    monkeypatch.setattr(store, "commit_files", fake_commit_files)

    with pytest.raises(GitDbError, match="response was lost"):
        store.move_media(settings, Db(), source_id, [media_id], target_id)

    assert len(commits) == 1
    assert commits[0][1] == {}


def test_purge_keeps_trash_documents_until_file_cleanup_succeeds(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    media_id = store.new_id()
    path = f"media/album/{media_id}.jpg"
    item = {"_id": media_id, "path": path}
    committed: list[object] = []

    class Batch:
        @staticmethod
        def delete(*_args: object) -> None:
            committed.append("delete")

        @staticmethod
        def commit() -> None:
            committed.append("commit")

    class Db:
        @staticmethod
        def batch(_message: str) -> Batch:
            return Batch()

    monkeypatch.setattr(store, "media_files", lambda _settings, _item, _action="delete": [path])
    monkeypatch.setattr(store, "_existing_files", lambda _db, _paths: {path: "blob-sha"})

    def fail_cleanup(*_args: object, **_kwargs: object) -> None:
        raise GitDbError("GitHub temporarily unavailable")

    monkeypatch.setattr(store, "commit_files", fail_cleanup)

    with pytest.raises(GitDbError, match="temporarily unavailable"):
        store._purge(settings, Db(), [item])

    assert committed == []


def test_selected_media_can_be_deleted_together(github: tuple[FakeGitHub, str], client: TestClient) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album = create_album(client)
    ids = [
        upload(client, album, f"{color}.jpg", jpeg(color)).json()["id"] for color in ("red", "blue", "green")
    ]

    response = client.post(f"/api/albums/{album}/media/delete", json={"ids": [ids[0], ids[2]]})
    assert response.json() == {"deleted": 2}, response.text
    files = state.files(DATA_REPO)
    assert [path for path in files if path.startswith(f"media/{album}/")] == [f"media/{album}/{ids[1]}.jpg"]
    assert [path for path in files if path.startswith("data/media/")] == [f"data/media/{ids[1]}.json"]
    detail = client.get(f"/api/albums/{album}").json()
    assert detail["cover"] == ids[1] and [item["id"] for item in detail["items"]] == [ids[1]]
    assert client.post(f"/api/albums/{album}/media/delete", json={"ids": [ids[0]]}).status_code == 409


def test_an_album_can_be_deleted_with_everything_in_it(
    github: tuple[FakeGitHub, str], client: TestClient
) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album = create_album(client)
    keep = create_album(client, "Keep")
    upload(client, album, "a.jpg", jpeg(), jpeg("blue", (8, 8)))
    upload(client, album, "b.mp4", mp4())
    kept = upload(client, keep, "c.jpg", jpeg()).json()["id"]
    assert client.delete(f"/api/albums/{album}").status_code == 409

    response = client.delete(f"/api/albums/{album}?with_media=true")
    assert response.json() == {"ok": True, "deleted": 2}, response.text
    files = state.files(DATA_REPO)
    assert not any(path.startswith(f"media/{album}/") for path in files)
    assert [path for path in files if path.startswith("data/media/")] == [f"data/media/{kept}.json"]
    assert client.get(f"/api/albums/{album}").status_code == 404
    assert [(entry["id"], entry["count"]) for entry in client.get("/api/albums").json()["albums"]] == [
        (keep, 1)
    ]


def test_albums_and_selections_download_as_zip(
    github: tuple[FakeGitHub, str], settings: Settings, client: TestClient
) -> None:
    sign_in(client, OWNER)
    album = create_album(client, "Summer: best/of")
    first = upload(client, album, "IMG.jpg", jpeg()).json()["id"]
    second = upload(client, album, "img.JPG", jpeg("blue")).json()["id"]
    video = upload(client, album, "clip.mp4", mp4()).json()["id"]

    response = client.get(f"/api/albums/{album}/download")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    assert 'attachment; filename="Summer_ best_of.zip"' in response.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.testzip() is None
        assert archive.namelist() == ["IMG.jpg", "img (2).JPG", "clip.mp4"]
        assert archive.read("img (2).JPG") == jpeg("blue") and archive.read("clip.mp4") == mp4()

    url = client.post(f"/api/albums/{album}/download", json={"ids": [video, first]}).json()["url"]
    with zipfile.ZipFile(io.BytesIO(client.get(url).content)) as archive:
        assert archive.namelist() == ["clip.mp4", "IMG.jpg"]
    assert client.get(f"/api/albums/{album}/download?selection=unknown").status_code == 404
    with make_client(settings) as other:
        sign_in(other, OWNER)
        assert other.get(url).status_code == 404

    commit_files(store.open_db(settings, OWNER), {}, [f"media/{album}/{second}.jpg"], message="lose a file")
    with zipfile.ZipFile(io.BytesIO(client.get(f"/api/albums/{album}/download").content)) as archive:
        assert archive.namelist() == ["IMG.jpg", "clip.mp4", "MISSING.txt"]
        assert "img (2).JPG" in archive.read("MISSING.txt").decode()


def test_viewers_can_download_but_not_change_albums(settings: Settings) -> None:
    with make_client(settings) as owner:
        sign_in(owner, OWNER)
        album = create_album(owner)
        other = create_album(owner, "Other")
        item = upload(owner, album, "a.jpg", jpeg()).json()["id"]
    with make_client(settings) as friend:
        sign_in(friend, FRIEND)
        attempts = [
            friend.patch(f"/api/albums/{album}", json={"title": "x"}),
            friend.patch(f"/api/media/{item}", json={"title": "x"}),
            friend.post(f"/api/albums/{album}/media/move", json={"ids": [item], "album": other}),
            friend.post(f"/api/albums/{album}/media/delete", json={"ids": [item]}),
            friend.delete(f"/api/albums/{album}?with_media=true"),
        ]
        assert [attempt.status_code for attempt in attempts] == [403] * len(attempts)
        assert friend.get(f"/api/albums/{album}/download").status_code == 200
    with make_client(settings) as guest:
        assert guest.get(f"/api/albums/{album}/download").status_code == 401


def test_changes_made_in_another_session_are_seen(settings: Settings) -> None:
    with make_client(settings) as first, make_client(settings) as second:
        sign_in(first, OWNER)
        sign_in(second, OWNER)
        album = create_album(first)
        item = upload(first, album, "a.jpg", jpeg()).json()["id"]
        assert first.get("/api/albums").json()["albums"][0]["count"] == 1
        assert first.get(f"/api/albums/{album}").json()["items"][0]["title"] == "a"

        second.patch(f"/api/albums/{album}", json={"title": "Renamed"})
        second.patch(f"/api/media/{item}", json={"title": "Sunset"})
        upload(second, album, "b.jpg", jpeg("blue"))

        listed = first.get("/api/albums").json()["albums"][0]
        assert (listed["title"], listed["count"]) == ("Renamed", 2)
        assert first.get(f"/api/albums/{album}").json()["items"][0]["title"] == "Sunset"


def test_archive_member_names_are_portable_and_unique() -> None:
    assert archive_names.safe_name('a<b>:c"d/e\\f|g?h*.jpg') == "a_b__c_d_e_f_g_h_.jpg"
    assert archive_names.safe_name(" .. ", "fallback") == "fallback"
    assert archive_names.safe_name("con.txt") == "_con.txt"
    long_name = archive_names.safe_name("x" * 300 + ".jpeg")
    assert len(long_name) == 150 and long_name.endswith("x.jpeg")
    unicode_name = archive_names.safe_name("日" * 100 + ".jpg")
    assert len(unicode_name.encode("utf-8")) <= archive_names.MAX_NAME
    assert unicode_name.endswith(".jpg")
    names = archive_names.unique_names(["a.jpg", "A.JPG", "a.jpg", "b"])
    assert names == ["a.jpg", "A (2).JPG", "a (3).jpg", "b"]
    normalized_names = archive_names.unique_names(["é.jpg", "e\u0301.jpg"])
    assert normalized_names == ["é.jpg", "e\u0301 (2).jpg"]
    long_duplicates = archive_names.unique_names(["日" * 100 + ".jpg", "日" * 100 + ".jpg"])
    assert all(len(name.encode("utf-8")) <= archive_names.MAX_NAME for name in long_duplicates)


def test_delete_media_validates_document_paths(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    deleted: list[str] = []

    class Collection:
        @staticmethod
        def delete(*_args: object, **_kwargs: object) -> None:
            pass

    class Db:
        @staticmethod
        def collection(*_args: object) -> Collection:
            return Collection()

    monkeypatch.setattr(
        store,
        "get_media",
        lambda *_args: {"_id": "media", "path": "data/albums/secret.json", "thumb": "media/a/thumb.jpg"},
    )
    monkeypatch.setattr(store, "commit_files", lambda _db, _puts, paths, **_kwargs: deleted.extend(paths))
    with pytest.raises(store.StoreError, match="stored media path is not a valid path"):
        store.delete_media(settings, Db(), "media")
    assert deleted == []


def test_sniffing() -> None:
    assert store.sniff(jpeg()) == "image/jpeg"
    assert store.sniff(b"\x89PNG\r\n\x1a\n....") == "image/png"
    assert store.sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert store.sniff(b"\x00\x00\x00\x18ftypheic....") == "image/heic"
    assert store.sniff(b"\x00\x00\x00\x14ftypqt  ....") == "video/quicktime"
    assert store.sniff(b"\x1a\x45\xdf\xa3....") == "video/webm"
    assert store.sniff(b"<svg") is None


def test_dates_taken_are_read_from_photo_and_video_metadata() -> None:
    for kind, mime in (
        ("JPEG", "image/jpeg"),
        ("PNG", "image/png"),
        ("WEBP", "image/webp"),
        ("AVIF", "image/avif"),
    ):
        assert metadata.taken_at(photo(kind), mime) == SUMMER, kind
    assert metadata.taken_at(photo("JPEG", exif(endian=">")), "image/jpeg") == SUMMER
    # Without a UTC offset, the time stays the camera's clock time.
    assert metadata.taken_at(photo("JPEG", exif(offset=None)), "image/jpeg") == "2024-07-14T18:32:05"
    saved = Image.Exif()
    saved[0x0132] = "2023:01:02 03:04:05"  # when the file was last saved: better than nothing
    assert metadata.taken_at(photo("JPEG", saved.tobytes()), "image/jpeg") == "2023-01-02T03:04:05"
    assert metadata.taken_at(photo("JPEG", exif("0000:00:00 00:00:00")), "image/jpeg") is None
    assert metadata.taken_at(jpeg(), "image/jpeg") is None

    filmed = datetime(2024, 7, 14, 16, 32, 5, tzinfo=UTC)
    assert metadata.taken_at(movie(filmed), "video/mp4") == "2024-07-14T16:32:05Z"
    assert metadata.taken_at(movie(filmed, version=1), "video/quicktime") == "2024-07-14T16:32:05Z"
    assert metadata.taken_at(movie(None), "video/mp4") is None
    assert metadata.taken_at(mp4(), "video/mp4") is None


def test_damaged_metadata_gives_no_date_instead_of_an_error() -> None:
    random = Random(7)
    samples = {
        "image/jpeg": photo("JPEG"),
        "image/png": photo("PNG"),
        "image/webp": photo("WEBP"),
        "image/avif": photo("AVIF"),
        "video/mp4": movie(datetime(2024, 7, 14, tzinfo=UTC), version=1),
    }
    for mime, data in samples.items():
        damaged = [data[:cut] for cut in range(len(data))]
        for _ in range(300):
            changed = bytearray(data)
            for _ in range(random.randint(1, 4)):
                changed[random.randrange(len(changed))] = random.randrange(256)
            damaged.append(bytes(changed))
        for sample in damaged:
            assert isinstance(metadata.taken_at(sample, mime), str | None)


# ------------------------------------------------------------------ audit
def test_album_deletion_audit_distinguishes_empty_and_trashed_media(client: TestClient) -> None:
    sign_in(client, OWNER)
    empty = create_album(client, "Empty")
    filled = create_album(client, "Filled")
    assert upload(client, filled, "photo.jpg", jpeg()).status_code == 201

    assert client.delete(f"/api/albums/{empty}").json()["deleted"] == 0
    assert client.delete(f"/api/albums/{filled}?with_media=true").json()["deleted"] == 1
    events = client.get("/api/audit").json()["events"]
    empty_event = next(
        event for event in events if event.get("album") == empty and event["event"] == "delete_album"
    )
    filled_event = next(
        event for event in events if event.get("album") == filled and event["event"] == "trash_album"
    )
    assert empty_event["count"] == 0
    assert filled_event["count"] == 1


def test_visitors_are_audited_to_the_audit_repository(
    github: tuple[FakeGitHub, str], settings: Settings
) -> None:
    state, _ = github
    with make_client(settings) as guest:
        guest.get("/api/session?visit=1", headers={"User-Agent": "Guest-Browser"})
        guest.get("/api/albums")
    with make_client(settings) as owner:
        sign_in(owner, OWNER)
        album = create_album(owner)
        media = upload(owner, album, "a.jpg", jpeg()).json()["id"]
        owner.get(f"/api/media/{media}/download")
        events = owner.get("/api/audit").json()["events"]

    kinds = [event["event"] for event in events]
    for expected in ("visit", "access_denied", "sign_in", "create_album", "upload", "download"):
        assert expected in kinds
    visit = next(event for event in events if event["event"] == "visit")
    assert visit["user_agent"] == "Guest-Browser" and "login" not in visit and visit["ip"]
    download = next(event for event in events if event["event"] == "download")
    assert download["login"] == "charles2ke" and download["media"] == media

    audit_files = [path for path in state.files(AUDIT_REPO) if path.startswith("data/audit/")]
    assert len(audit_files) == len(events)
    assert not any(path.startswith("data/audit") for path in state.files(DATA_REPO))


def test_audit_keeps_the_proxy_address_and_only_the_referrer_origin_and_path(settings: Settings) -> None:
    with make_client(replace(settings, trust_proxy=True)) as client:
        client.get(
            "/api/session?visit=1",
            headers={
                "X-Forwarded-For": "203.0.113.9, 198.51.100.7",
                "Referer": "https://example.com/page?secret=1#frag",
            },
        )
        sign_in(client, OWNER)
        visit = next(e for e in client.get("/api/audit").json()["events"] if e["event"] == "visit")
    assert visit["ip"] == "198.51.100.7"
    assert visit["referrer"] == "https://example.com/page"


def test_referrers_lose_credentials_queries_and_fragments() -> None:
    userinfo = "me:" + "pw" + "@"
    assert strip_referrer(f"https://{userinfo}example.com:8443/a?q=1#f") == "https://example.com:8443/a"
    assert strip_referrer("http://[::1]:8080/p?x") == "http://[::1]:8080/p"
    assert strip_referrer("http://a:99999/x") == "http://a:99999/x"
    assert strip_referrer("javascript:alert(1)") is None
    assert strip_referrer(None) is None


def test_audit_can_anonymize_ip_addresses(settings: Settings) -> None:
    with make_client(replace(settings, trust_proxy=True, audit_anonymize_ip=True)) as client:
        client.get("/api/session?visit=1", headers={"X-Forwarded-For": "198.51.100.7"})
        client.get("/api/session?visit=1", headers={"X-Forwarded-For": "2001:db8:1:2::5"})
        sign_in(client, OWNER)
        ips = [e["ip"] for e in client.get("/api/audit").json()["events"] if e["event"] == "visit"]
    assert sorted(ips) == ["198.51.100.0", "2001:db8:1::"]


def test_anonymize_ip_setting_is_read_from_the_environment() -> None:
    env = {"PIXEL_REPO": DATA_REPO, "PIXEL_AUDIT_ANONYMIZE_IP": "1"}
    assert Settings.from_env(env).audit_anonymize_ip is True
    assert Settings.from_env({"PIXEL_REPO": DATA_REPO}).audit_anonymize_ip is False


def test_only_admins_can_read_the_audit_log(client: TestClient) -> None:
    assert client.get("/api/audit").status_code == 403
    sign_in(client, FRIEND)
    assert client.get("/api/audit").status_code == 403


def test_audit_is_optional(settings: Settings) -> None:
    with make_client(replace(settings, audit_token=None)) as client:
        assert client.get("/api/session").json()["audit_enabled"] is False
        sign_in(client, OWNER)
        assert client.get("/api/audit").json() == {"enabled": False, "events": [], "next": None}


def test_visitor_log_can_be_filtered_and_paged(settings: Settings) -> None:
    with make_client(settings) as guest:
        guest.get("/api/session?visit=1")
    with make_client(settings) as owner:
        sign_in(owner, OWNER)
        upload(owner, create_album(owner), "a.jpg", jpeg())
        everything = owner.get("/api/audit").json()
        assert len(everything["events"]) >= 4 and everything["next"] is None

        first = owner.get("/api/audit?limit=2").json()
        assert first["events"] == everything["events"][:2]
        second = owner.get(f"/api/audit?limit=2&before={first['next']}").json()
        assert second["events"] == everything["events"][2:4]

        uploads = owner.get("/api/audit?event=upload").json()["events"]
        assert [event["event"] for event in uploads] == ["upload"]
        mine = owner.get("/api/audit?who=@Charles2KE").json()["events"]
        assert mine and all(event.get("login") == "charles2ke" for event in mine)
        assert len(mine) < len(everything["events"])


def test_visitor_log_keeps_the_order_of_events_flushed_together(settings: Settings) -> None:
    audit = AuditLog(settings)
    for number in range(60):
        audit.record("view_album", n=number)
    assert audit.flush() == 60
    events, _ = audit.recent(limit=60)
    assert [event["n"] for event in events] == list(range(59, -1, -1))


def test_public_audit_repository_prevents_startup(github: tuple[FakeGitHub, str], settings: Settings) -> None:
    state, _ = github
    state.repos[AUDIT_REPO].private = False
    with pytest.raises(RuntimeError, match="must be a private repository"):
        with make_client(settings):
            pass


def test_unverified_audit_repository_prevents_startup(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(*_args: object) -> None:
        raise GitDbError("GitHub temporarily unavailable")

    monkeypatch.setattr("pixel.audit.repository_access", unavailable)
    with pytest.raises(RuntimeError, match="could not verify audit repository"):
        AuditLog(settings).start()


def test_a_video_view_is_audited_once_despite_range_probes(client: TestClient) -> None:
    sign_in(client, OWNER)
    item = upload(client, create_album(client), "clip.mp4", mp4()).json()["id"]
    for byte_range in ("bytes=0-1", "bytes=0-", "bytes=100-199"):
        client.get(f"/api/media/{item}/original", headers={"Range": byte_range})
    views = [e for e in client.get("/api/audit").json()["events"] if e["event"] == "view_media"]
    assert len(views) == 1


def test_audit_log_must_not_share_the_album_repository(settings: Settings) -> None:
    with pytest.raises(RuntimeError, match="PIXEL_AUDIT_REPO"):
        create_app(replace(settings, audit_repo=None))
    with pytest.raises(RuntimeError, match="PIXEL_AUDIT_REPO"):
        create_app(replace(settings, audit_repo=settings.repo))


# ----------------------------------------------------------------- install
def test_pwa_assets_are_served(client: TestClient) -> None:
    index = client.get("/")
    assert index.status_code == 200
    html = index.text
    for needle in (
        'rel="manifest"',
        'name="apple-mobile-web-app-capable"',
        'rel="apple-touch-icon"',
        "viewport-fit=cover",
    ):
        assert needle in html
    assert "script-src 'self'" in index.headers["content-security-policy"]

    manifest = client.get("/manifest.webmanifest")
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    data = manifest.json()
    assert data["display"] == "standalone" and data["start_url"] == "/"
    sizes = {icon["sizes"] for icon in data["icons"]}
    assert {"192x192", "512x512"} <= sizes
    for icon in data["icons"]:
        assert client.get(icon["src"]).status_code == 200

    worker = client.get("/sw.js")
    assert worker.headers["service-worker-allowed"] == "/"
    assert "/api/" in worker.text
    assert client.get("/apple-touch-icon.png").headers["content-type"] == "image/png"

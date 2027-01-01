"""Search, timeline, map, date corrections, trash, favourites, capacity and share links."""

from __future__ import annotations

import asyncio
import io
import json
import struct
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx2
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import pixel.app
from pixel import images, metadata, store
from pixel.config import Settings
from pixel.github import commit_files
from tests.conftest import AUDIT_REPO, DATA_REPO, FRIEND, OWNER, SHARE, STRANGER, jpeg, make_client, sign_in
from tests.fake_github import FakeGitHub
from tests.test_api import create_album, exif, movie, photo, upload

Github = tuple[FakeGitHub, str]


def run_async(coroutine):
    """Run async test exercise outside pytest's event-loop thread."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coroutine).result(timeout=30)


@pytest.fixture
def full(settings: Settings) -> Settings:
    return replace(settings, share_token=SHARE, map_enabled=True)


@pytest.fixture
def owner(full: Settings) -> Iterator[TestClient]:
    with make_client(full) as client:
        sign_in(client, OWNER)
        yield client


def gps_photo(south: bool = False, colour: str = "teal", kind: str = "JPEG") -> bytes:
    data = Image.Exif()
    data[0x0110] = "Pixel 9"
    place = data.get_ifd(0x8825)
    place[1], place[2] = "S" if south else "N", (48.0, 51.0, 30.24)
    place[3], place[4] = "E", (2.0, 17.0, 40.2)
    buffer = io.BytesIO()
    Image.new("RGB", (32, 16), colour).save(buffer, kind, exif=data.tobytes())
    return buffer.getvalue()


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def place_video(handler: bytes = b"vide", media: bytes = b"") -> bytes:
    """A playable layout whose user data says where it was filmed."""
    track = box(b"trak", box(b"mdia", box(b"hdlr", bytes(8) + handler + bytes(13)) + media))
    movie_box = box(b"moov", track + box(b"udta", box(b"\xa9xyz", b"+48.8584+002.2945/")))
    return box(b"ftyp", b"mp42\x00\x00\x00\x00mp42isom") + movie_box + box(b"mdat", bytes(range(200)))


def events(client: TestClient) -> list[dict]:
    return client.get("/api/audit").json()["events"]


def ids(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


# ----------------------------------------------------------------- search
def test_search_finds_photos_across_albums(owner: TestClient) -> None:
    beach, city = create_album(owner, "Beach"), create_album(owner, "City")
    first = upload(owner, beach, "sunset.jpg", photo()).json()["id"]
    second = upload(owner, city, "IMG_1.jpg", photo(exif_data=exif("2023:01:05 10:00:00"))).json()["id"]
    third = upload(owner, city, "tower.jpg", gps_photo()).json()["id"]
    owner.patch(f"/api/media/{second}", json={"title": "Straße", "description": "Sunset over the river"})

    assert ids(owner.get("/api/search", params={"q": "SUNSET"})) == [first, second]
    assert ids(owner.get("/api/search", params={"q": "river sunset"})) == [second]
    assert ids(owner.get("/api/search", params={"q": "strasse"})) == [second]
    assert ids(owner.get("/api/search", params={"q": "img_1"})) == [second]
    assert ids(owner.get("/api/search", params={"q": "pixel 9"})) == [third]
    assert ids(owner.get("/api/search", params={"from": "2023-01-05", "to": "2023-01-05"})) == [second]
    assert ids(owner.get("/api/search", params={"q": "sunset", "from": "2024-01-01"})) == [first]
    assert ids(owner.get("/api/search", params={"q": "nothing like this"})) == []
    assert owner.get("/api/search").status_code == 422
    assert owner.get("/api/search", params={"from": "yesterday"}).status_code == 422


def test_library_views_follow_repository_access(full: Settings, owner: TestClient) -> None:
    album = create_album(owner)
    upload(owner, album, "secret-name.jpg", gps_photo())
    paths = ["/api/search?q=secret", "/api/timeline", "/api/map"]
    restricted = ["/api/trash", "/api/favourites", "/api/capacity", "/api/shares"]
    with make_client(full) as anonymous:
        for path in paths + restricted:
            response = anonymous.get(path)
            assert response.status_code in (401, 403), path
            assert "secret-name" not in response.text
        assert anonymous.post("/api/login", json={"token": STRANGER}).status_code == 403
        assert anonymous.get(paths[0]).status_code == 401
    with make_client(full) as friend:
        sign_in(friend, FRIEND)
        assert all(len(ids(friend.get(path))) == 1 for path in paths)
        assert all(friend.get(path).status_code == 403 for path in restricted)
        assert friend.post("/api/trash/restore", json={"ids": ["x"]}).status_code == 403
        assert friend.post("/api/media/dates", json={"ids": ["x"], "reset": True}).status_code == 403
        assert friend.post(f"/api/albums/{album}/shares", json={"days": 7}).status_code == 403


# --------------------------------------------------------- timeline and map
def test_timeline_orders_by_date_taken_then_upload_time(owner: TestClient) -> None:
    one, two = create_album(owner, "One"), create_album(owner, "Two")
    old = upload(owner, one, "old.jpg", photo(exif_data=exif("2019:03:01 09:00:00"))).json()["id"]
    undated = upload(owner, two, "undated.jpg", jpeg()).json()["id"]
    newer = upload(owner, two, "newer.jpg", photo(exif_data=exif("2021:03:01 09:00:00"))).json()["id"]
    assert ids(owner.get("/api/timeline")) == [undated, newer, old]

    page = owner.get("/api/timeline", params={"limit": 2}).json()
    assert (page["total"], page["next"], page["items"][0]["album_title"]) == (3, 2, "Two")
    rest = owner.get("/api/timeline", params={"start": 2, "limit": 2}).json()
    assert ([item["id"] for item in rest["items"]], rest["next"]) == ([old], None)


@pytest.mark.parametrize("kind", ["JPEG", "PNG", "WEBP"])
def test_locations_are_read_from_exif(kind: str) -> None:
    mime = f"image/{kind.lower()}"
    assert metadata.location(gps_photo(kind=kind), mime) == (48.8584, 2.2945)
    assert metadata.location(gps_photo(south=True, kind=kind), mime) == (-48.8584, 2.2945)
    assert metadata.camera(gps_photo(kind=kind), mime) == "Pixel 9"
    assert metadata.location(photo(kind), mime) is None


def test_damaged_locations_are_ignored() -> None:
    data = gps_photo()
    for cut in range(len(data)):
        metadata.location(data[:cut], "image/jpeg")
        metadata.location(data[:cut] + b"\xff" * 40, "image/jpeg")
        metadata.camera(data[:cut], "image/jpeg")


def test_map_shows_only_photos_with_a_location(owner: TestClient) -> None:
    album = create_album(owner)
    upload(owner, album, "plain.jpg", jpeg())
    assert ids(owner.get("/api/map")) == []
    placed = upload(owner, album, "placed.jpg", gps_photo())
    assert "location" not in placed.json()
    (item,) = owner.get("/api/map").json()["items"]
    assert (item["id"], item["latitude"], item["longitude"]) == (placed.json()["id"], 48.8584, 2.2945)


def test_map_is_opt_in(github: Github, client: TestClient) -> None:
    sign_in(client, OWNER)
    item = upload(client, create_album(client), "placed.jpg", gps_photo()).json()
    document = json.loads(github[0].files(DATA_REPO)[f"data/media/{item['id']}.json"])
    assert "location" not in document
    assert client.get("/api/map").status_code == 404
    assert client.get("/api/session").json()["map_enabled"] is False


# ------------------------------------------------------------------ dates
def test_correcting_dates_resorts_without_touching_the_file(github: Github, owner: TestClient) -> None:
    state, _ = github
    album = create_album(owner)
    data = photo(exif_data=exif("2024:07:14 18:32:05", None))
    wrong = upload(owner, album, "wrong.jpg", data).json()["id"]
    other = upload(owner, album, "other.jpg", photo(exif_data=exif("2022:07:01 12:00:00"))).json()["id"]
    assert ids(owner.get("/api/timeline")) == [wrong, other]
    files = {path: body for path, body in state.files(DATA_REPO).items() if path.startswith("media/")}

    response = owner.post("/api/media/dates", json={"ids": [wrong], "taken_at": "2020-08-02T09:15"})
    assert response.json()["items"][0]["taken_at"] == "2020-08-02T09:15:00"
    assert response.json()["items"][0]["taken_corrected"] is True
    assert ids(owner.get("/api/timeline")) == [other, wrong]
    in_album = {item["id"]: item["taken_at"] for item in owner.get(f"/api/albums/{album}").json()["items"]}
    assert in_album[wrong] == "2020-08-02T09:15:00"
    assert ids(owner.get("/api/memories?date=2025-08-10")) == [wrong]
    assert ids(owner.get("/api/memories?date=2025-07-10")) == [other]

    assert {p: b for p, b in state.files(DATA_REPO).items() if p.startswith("media/")} == files
    assert owner.get(f"/api/media/{wrong}/original").content == data

    owner.post("/api/media/dates", json={"ids": [wrong], "shift_minutes": 5})
    back = owner.post("/api/media/dates", json={"ids": [wrong], "reset": True}).json()["items"][0]
    assert (back["taken_at"], back["taken_corrected"]) == ("2024-07-14T18:32:05", False)
    assert [event["event"] for event in events(owner)].count("correct_dates") == 3


def test_dates_of_a_selection_can_be_shifted_and_given_a_time_zone(owner: TestClient) -> None:
    album = create_album(owner)
    summer = upload(owner, album, "a.jpg", photo(exif_data=exif("2024:07:14 23:30:00", None))).json()["id"]
    winter = upload(owner, album, "b.jpg", photo(exif_data=exif("2024:01:14 12:00:00", None))).json()["id"]
    video = upload(owner, album, "c.mp4", movie(datetime(2024, 7, 14, 18, tzinfo=UTC))).json()["id"]
    undated = upload(owner, album, "d.jpg", jpeg()).json()["id"]
    everything = [summer, winter, video, undated]

    def change(**changes: object) -> tuple[dict[str, str], int]:
        response = owner.post("/api/media/dates", json={"ids": everything, **changes})
        assert response.status_code == 200, response.text
        body = response.json()
        return {item["id"]: item["taken_at"] for item in body["items"]}, body["skipped"]

    dates, skipped = change(shift_minutes=60)
    assert skipped == 1
    assert dates == {
        summer: "2024-07-15T00:30:00",
        winter: "2024-01-14T13:00:00",
        video: "2024-07-14T19:00:00Z",
    }
    dates, _ = change(timezone="Europe/Paris")
    assert dates[summer] == "2024-07-15T00:30:00+02:00"
    assert dates[winter] == "2024-01-14T13:00:00+01:00"
    assert dates[video] == "2024-07-14T19:00:00+02:00"
    assert change(timezone="-03:30")[0][winter] == "2024-01-14T13:00:00-03:30"


def test_repeating_a_date_correction_does_not_shift_twice(owner: TestClient) -> None:
    media = upload(owner, create_album(owner), "a.jpg", photo()).json()["id"]

    def shift(change_id: str) -> str:
        body = {"ids": [media], "shift_minutes": 60, "change_id": change_id}
        response = owner.post("/api/media/dates", json=body)
        assert response.status_code == 200, response.text
        return response.json()["items"][0]["taken_at"]

    first = shift("a" * 32)
    assert shift("a" * 32) == first
    second = shift("b" * 32)
    assert datetime.fromisoformat(second) - datetime.fromisoformat(first) == timedelta(hours=1)
    assert shift("a" * 32) == second
    assert shift("b" * 32) == second


def test_date_correction_keeps_legacy_operation_ids(github: Github, owner: TestClient) -> None:
    state, _ = github
    media = upload(owner, create_album(owner), "a.jpg", photo()).json()["id"]
    path = f"data/media/{media}.json"
    document = json.loads(state.files(DATA_REPO)[path])
    document["date_change"] = "a" * 32
    original = document["taken_at"]
    db = store.open_db(owner.app.state.settings, OWNER)
    commit_files(db, {path: json.dumps(document).encode()}, message="test: legacy correction")

    def shift(change_id: str) -> str:
        response = owner.post(
            "/api/media/dates", json={"ids": [media], "shift_minutes": 60, "change_id": change_id}
        )
        assert response.status_code == 200, response.text
        return response.json()["items"][0]["taken_at"]

    second = shift("b" * 32)
    assert datetime.fromisoformat(second) - datetime.fromisoformat(original) == timedelta(hours=1)
    assert shift("a" * 32) == second


@pytest.mark.parametrize("dated", [False, True])
def test_retrying_an_initially_unchanged_correction_preserves_later_changes(
    owner: TestClient, dated: bool
) -> None:
    media = upload(owner, create_album(owner), "a.jpg", photo() if dated else jpeg()).json()["id"]
    first = {"reset": True} if dated else {"shift_minutes": 60}
    request = {"ids": [media], "change_id": "a" * 32, **first}
    response = owner.post("/api/media/dates", json=request)
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["skipped"] == (0 if dated else 1)
    second = owner.post(
        "/api/media/dates",
        json={"ids": [media], "change_id": "b" * 32, "taken_at": "2025-01-01T12:00"},
    )
    assert second.status_code == 200
    expected = second.json()["items"][0]["taken_at"]
    retry = owner.post("/api/media/dates", json=request)
    assert retry.status_code == 200
    assert retry.json() == response.json()
    assert owner.get("/api/timeline").json()["items"][0]["taken_at"] == expected


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"shift_minutes": 5, "change_id": "again"},
        {"taken_at": "soon"},
        {"taken_at": "1500-01-01T00:00"},
        {"taken_at": "2024-01-01T00:00Z"},
        {"timezone": "Mars/Olympus"},
        {"timezone": "../../etc/passwd"},
        {"timezone": "+25:00"},
        {"shift_minutes": "5"},
        {"shift_minutes": 10**12},
        {"taken_at": "9999-12-31T23:59", "shift_minutes": 5},
        {"taken_at": "9999-12-31T23:59", "timezone": "-05:00"},
    ],
)
def test_impossible_date_corrections_are_refused(owner: TestClient, changes: dict) -> None:
    media = upload(owner, create_album(owner), "a.jpg", photo()).json()["id"]
    assert owner.post("/api/media/dates", json={"ids": [media], **changes}).status_code == 422
    assert owner.get("/api/timeline").json()["items"][0]["taken_corrected"] is False


# ------------------------------------------------------------------ trash
def test_deleted_items_can_be_restored_until_deleted_for_good(github: Github, owner: TestClient) -> None:
    state, _ = github
    album = create_album(owner)
    keep = upload(owner, album, "keep.jpg", jpeg("blue")).json()["id"]
    data = photo()
    gone = upload(owner, album, "gone.jpg", data, jpeg("red", (8, 8))).json()
    before = json.loads(state.files(DATA_REPO)[f"data/media/{gone['id']}.json"])

    owner.delete(f"/api/media/{gone['id']}")
    assert owner.get(f"/api/media/{gone['id']}/original").status_code == 404
    assert ids(owner.get("/api/timeline")) == ids(owner.get("/api/search?q=.jpg")) == [keep]
    (trashed,) = owner.get("/api/trash").json()["items"]
    assert (trashed["id"], trashed["album_title"], trashed["trashed_by"]) == (
        gone["id"],
        "Holidays",
        "charles2ke",
    )
    assert owner.get(f"/api/trash/{gone['id']}/thumb").content == jpeg("red", (8, 8))

    assert owner.post("/api/trash/restore", json={"ids": [gone["id"]]}).json() == {"restored": 1}
    assert owner.get("/api/trash").json()["items"] == []
    assert owner.get(f"/api/media/{gone['id']}/original").content == data
    after = json.loads(state.files(DATA_REPO)[f"data/media/{gone['id']}.json"])
    changing = {"_rev", "_updated_at"}
    assert {k: v for k, v in after.items() if k not in changing} == {
        k: v for k, v in before.items() if k not in changing
    }
    assert not any("_trash" in path for path in state.files(DATA_REPO))

    owner.post(f"/api/albums/{album}/media/delete", json={"ids": [gone["id"]]})
    assert owner.post("/api/trash/delete", json={"ids": [gone["id"]]}).json() == {"deleted": 1}
    assert owner.post("/api/trash/restore", json={"ids": [gone["id"]]}).status_code == 409
    assert not any(gone["id"] in path for path in state.files(DATA_REPO))
    seen = [event["event"] for event in events(owner)]
    assert (seen.count("trash_media"), seen.count("restore_media"), seen.count("purge_media")) == (2, 1, 1)


def test_restoring_brings_back_a_deleted_album(owner: TestClient) -> None:
    album = create_album(owner, "Lost and found")
    first = upload(owner, album, "a.jpg", jpeg("red")).json()["id"]
    second = upload(owner, album, "b.jpg", jpeg("blue")).json()["id"]
    assert owner.delete(f"/api/albums/{album}?with_media=true").json()["deleted"] == 2
    owner.post("/api/trash/restore", json={"ids": [second]})
    found = owner.get(f"/api/albums/{album}").json()
    assert (found["title"], found["description"], found["cover"]) == ("Lost and found", "Summer", second)
    owner.post("/api/trash/restore", json={"ids": [first]})
    assert set(ids(owner.get(f"/api/albums/{album}"))) == {first, second}
    assert owner.get("/api/albums").json()["albums"][0]["count"] == 2


def test_trash_is_emptied_after_the_restore_window(
    github: Github, full: Settings, owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, _ = github
    album = create_album(owner)
    media = upload(owner, album, "a.jpg", jpeg()).json()["id"]
    owner.delete(f"/api/media/{media}")
    assert store.purge_expired(full, store.open_db(full, OWNER)) == 0

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=31)

    monkeypatch.setattr(store, "datetime", Later)
    assert owner.get("/api/trash").json()["items"] == []
    assert owner.post("/api/trash/restore", json={"ids": [media]}).status_code == 409
    with make_client(full) as later:
        sign_in(later, OWNER)
        later.get("/api/albums")
        assert not any(media in path for path in state.files(DATA_REPO))
        assert "purge_expired" in [event["event"] for event in events(later)]


# ------------------------------------------------------------- favourites
def test_favourites_belong_to_one_person(github: Github, full: Settings, owner: TestClient) -> None:
    github[0].repos[DATA_REPO].roles["friend"] = "write"
    album = create_album(owner)
    first = upload(owner, album, "a.jpg", jpeg("red")).json()["id"]
    second = upload(owner, album, "b.jpg", jpeg("blue")).json()["id"]
    for media in (first, second, first):
        assert owner.put(f"/api/media/{media}/favourite", json={"favourite": True}).status_code == 200
    assert ids(owner.get("/api/favourites")) == [second, first]
    owner.put(f"/api/media/{second}/favourite", json={"favourite": False})
    assert ids(owner.get("/api/favourites")) == [first]
    assert owner.put(f"/api/media/{first}/favourite", json={"favourite": "yes"}).status_code == 422
    with make_client(full) as friend:
        sign_in(friend, FRIEND)
        assert ids(friend.get("/api/favourites")) == []


# --------------------------------------------------------------- capacity
def test_capacity_shows_what_takes_the_space(github: Github, owner: TestClient) -> None:
    small, big = create_album(owner, "Small"), create_album(owner, "Big")
    upload(owner, small, "s.jpg", jpeg("red", (8, 8)))
    largest = upload(owner, big, "b.jpg", jpeg("blue", (900, 900))).json()
    trashed = upload(owner, big, "t.jpg", jpeg("green")).json()
    owner.delete(f"/api/media/{trashed['id']}")

    report = owner.get("/api/capacity").json()
    assert [album["title"] for album in report["albums"]] == ["Big", "Small"]
    assert report["files"][0]["id"] == largest["id"]
    assert (report["trash_count"], report["trash_bytes"]) == (1, trashed["size"])
    assert (report["level"], report["max_upload_bytes"]) == ("ok", 5 * 1024 * 1024)

    for kilobytes, level in ((2 * 1024**2, "warning"), (6 * 1024**2, "critical")):
        github[0].repos[DATA_REPO].size = kilobytes
        report = owner.get("/api/capacity").json()
        assert (report["level"], report["repository_bytes"]) == (level, kilobytes * 1024)
    assert report["headroom_bytes"] == 0


# --------------------------------------------------------------- previews
def test_heic_photos_get_a_preview_every_browser_can_show(owner: TestClient) -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (400, 200), "teal").save(buffer, "HEIF")
    item = upload(owner, create_album(owner), "phone.heic", buffer.getvalue()).json()
    assert (item["mime"], item["has_thumb"]) == ("image/heic", True)
    for name in ("thumb", "preview"):
        response = owner.get(f"/api/media/{item['id']}/{name}")
        assert response.headers["content-type"] == "image/jpeg"
        assert Image.open(io.BytesIO(response.content)).size == (400, 200)
    assert owner.get(f"/api/media/{item['id']}/original").content == buffer.getvalue()


def test_heic_upload_fallback_does_not_starve_shared_workers(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    album = create_album(owner)
    buffer = io.BytesIO()
    Image.new("RGB", (20, 20), "teal").save(buffer, "HEIF")
    data = buffer.getvalue()
    two_rendering = threading.Event()
    queued = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    running = 0
    maximum = 0
    submissions = 0
    prefixes = 0
    original_render = images.render
    original_submit = ThreadPoolExecutor.submit
    original_sniff = store.sniff

    def blocked_render(data: bytes, size: int = images.PREVIEW_SIZE) -> bytes | None:
        nonlocal running, maximum
        with lock:
            running += 1
            maximum = max(maximum, running)
            if running == 2:
                two_rendering.set()
        try:
            if not release.wait(timeout=30):
                raise RuntimeError("render wait timed out")
            return original_render(data, size)
        finally:
            with lock:
                running -= 1

    def track_submit(executor, fn, *args, **kwargs):
        nonlocal submissions
        result = original_submit(executor, fn, *args, **kwargs)
        if executor._thread_name_prefix == "pixel-upload-render":
            with lock:
                submissions += 1
        return result

    def track_sniff(data: bytes) -> str | None:
        nonlocal prefixes
        if len(data) == 32 and data == buffer.getvalue()[:32]:
            with lock:
                prefixes += 1
                if prefixes == 42:
                    queued.set()
        return original_sniff(data)

    monkeypatch.setattr(images, "render", blocked_render)
    monkeypatch.setattr(store, "sniff", track_sniff)
    monkeypatch.setattr(ThreadPoolExecutor, "submit", track_submit)

    async def exercise() -> None:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=owner.app),
            base_url="http://testserver",
            headers={"X-Pixel": "1"},
            cookies=owner.cookies,
        ) as client:
            jobs = [
                asyncio.create_task(
                    client.post(
                        f"/api/albums/{album}/media",
                        files={"file": (f"phone-{i}.heic", data, "image/heic")},
                    )
                )
                for i in range(42)
            ]
            try:
                assert await asyncio.to_thread(two_rendering.wait, 10)
                assert await asyncio.to_thread(queued.wait, 20)
                assert submissions == 2
                session = await asyncio.wait_for(client.get("/api/session"), timeout=3)
                assert session.status_code == 200
                other = io.BytesIO()
                Image.new("RGB", (20, 20), "red").save(other, "HEIF")
                with_thumb = await asyncio.wait_for(
                    client.post(
                        f"/api/albums/{album}/media",
                        files={
                            "file": ("other.heic", other.getvalue(), "image/heic"),
                            "thumb": ("thumb.jpg", jpeg(), "image/jpeg"),
                        },
                    ),
                    timeout=5,
                )
                assert with_thumb.status_code == 201
            finally:
                release.set()
            responses = await asyncio.wait_for(asyncio.gather(*jobs), timeout=60)
            assert all(response.status_code in (200, 201) for response in responses)
            assert all(response.json()["has_thumb"] for response in responses)
            assert sum(response.status_code == 201 for response in responses) == 1
            assert maximum == 2

    run_async(exercise())


def test_heic_upload_valid_thumbnail_bypasses_server_render(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (20, 20), "teal").save(buffer, "HEIF")

    def unexpected_render(*args, **kwargs):
        pytest.fail("valid browser thumbnail must not trigger fallback rendering")

    monkeypatch.setattr(images, "render", unexpected_render)
    response = upload(owner, create_album(owner), "phone.heic", buffer.getvalue(), jpeg())
    assert response.status_code == 201
    assert response.json()["has_thumb"]


def test_cancelled_heic_upload_still_invalidates_and_records(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    album = create_album(owner)
    buffer = io.BytesIO()
    Image.new("RGB", (20, 20), "teal").save(buffer, "HEIF")
    rendering = threading.Event()
    release = threading.Event()
    recorded = threading.Event()
    cleared = threading.Event()
    original_render = images.render
    original_forget = pixel.app.SharedAlbums.forget
    original_record = owner.app.state.audit.record

    def blocked_render(data: bytes, size: int = images.PREVIEW_SIZE) -> bytes | None:
        rendering.set()
        if not release.wait(timeout=15):
            raise RuntimeError("render wait timed out")
        return original_render(data, size)

    def forget(shared, *albums, **kwargs):
        original_forget(shared, *albums, **kwargs)
        if album in albums:
            cleared.set()

    def record(event, **fields):
        original_record(event, **fields)
        if event == "upload":
            recorded.set()

    monkeypatch.setattr(images, "render", blocked_render)
    monkeypatch.setattr(pixel.app.SharedAlbums, "forget", forget)
    monkeypatch.setattr(owner.app.state.audit, "record", record)

    async def exercise() -> None:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=owner.app),
            base_url="http://testserver",
            headers={"X-Pixel": "1"},
            cookies=owner.cookies,
        ) as client:
            job = asyncio.create_task(
                client.post(
                    f"/api/albums/{album}/media",
                    files={"file": ("phone.heic", buffer.getvalue(), "image/heic")},
                )
            )
            try:
                assert await asyncio.to_thread(rendering.wait, 5)
                job.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await job
            finally:
                release.set()
            assert await asyncio.to_thread(recorded.wait, 10)
            assert cleared.is_set()

    run_async(exercise())


def test_shutdown_drains_running_work_before_last_audit_flush(
    full: Settings, github: Github, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, _ = github
    client = make_client(full)
    sign_in(client, OWNER)
    album = create_album(client)
    share = client.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    buffer = io.BytesIO()
    Image.new("RGB", (20, 20), "teal").save(buffer, "HEIF")
    rendering = threading.Event()
    reading = threading.Event()
    release = threading.Event()
    reads = 0
    original_render = images.render
    original_read = pixel.app.SharedAlbums._read

    def blocked_render(data: bytes, size: int = images.PREVIEW_SIZE) -> bytes | None:
        rendering.set()
        if not release.wait(timeout=15):
            raise RuntimeError("render wait timed out")
        return original_render(data, size)

    def blocked_read(db, share_id):
        nonlocal reads
        reads += 1
        reading.set()
        if not release.wait(timeout=15):
            raise RuntimeError("snapshot wait timed out")
        return original_read(db, share_id)

    monkeypatch.setattr(images, "render", blocked_render)
    monkeypatch.setattr(pixel.app.SharedAlbums, "_read", staticmethod(blocked_read))

    async def exercise() -> None:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=client.app),
            base_url="http://testserver",
            headers={"X-Pixel": "1"},
            cookies=client.cookies,
        ) as browser:
            async with client.app.router.lifespan_context(client.app):
                upload_job = asyncio.create_task(
                    browser.post(
                        f"/api/albums/{album}/media",
                        files={"file": ("phone.heic", buffer.getvalue(), "image/heic")},
                    )
                )
                _, _, share_id, secret = share["link"].split("/")
                url = f"/api/shared/{share_id}/open"
                running = asyncio.create_task(browser.post(url, json={"secret": secret}))
                assert await asyncio.to_thread(rendering.wait, 5)
                assert await asyncio.to_thread(reading.wait, 5)
                queued = asyncio.create_task(browser.post(url, json={"secret": secret}))
                await asyncio.sleep(0.2)
                upload_job.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await upload_job
                threading.Timer(0.5, release.set).start()
            events = [
                json.loads(content)["event"]
                for path, content in state.files(AUDIT_REPO).items()
                if path.startswith("data/audit/")
            ]
            assert "upload" in events
            assert "open_share" in events
            results = await asyncio.gather(running, queued, return_exceptions=True)
            assert isinstance(results[1], BaseException)  # queued work was cancelled
            assert reads == 1

    run_async(exercise())


def test_rendering_drops_metadata_and_survives_damage() -> None:
    clean = images.render(gps_photo())
    assert clean and not Image.open(io.BytesIO(clean)).getexif()
    assert metadata.location(clean, "image/jpeg") is None
    assert images.render(b"\xff\xd8\xff nothing") is None
    assert images.render(jpeg(size=(400, 300))[:300]) is None
    buffer = io.BytesIO()
    Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(buffer, "PNG")
    assert Image.open(io.BytesIO(images.render(buffer.getvalue()) or b"")).getpixel((5, 5)) == (255, 255, 255)


# ------------------------------------------------------------ share links
def open_link(client: TestClient, link: str, secret: str | None = None):
    _, _, share, own = link.split("/")
    return client.post(f"/api/shared/{share}/open", json={"secret": secret or own})


def test_a_share_link_opens_one_album_read_only(github: Github, full: Settings, owner: TestClient) -> None:
    album, other = create_album(owner, "Party"), create_album(owner, "Private")
    placed = upload(owner, album, "placed.jpg", gps_photo(), gps_photo()).json()["id"]
    hidden = upload(owner, other, "hidden.jpg", jpeg()).json()["id"]
    created = owner.post(f"/api/albums/{album}/shares", json={"days": 7})
    assert created.status_code == 201, created.text
    link = created.json()["link"]
    secret = link.rsplit("/", 1)[1]
    assert not any(secret.encode() in body for body in github[0].files(DATA_REPO).values())

    with make_client(full) as guest:
        base = f"/api/shared/{created.json()['id']}/media"
        assert guest.get(f"{base}/{placed}/view").status_code == 404  # not opened yet
        assert open_link(guest, link, "wrong").status_code == 404
        shared = open_link(guest, link)
        assert shared.status_code == 200, shared.text
        assert (shared.json()["title"], [item["id"] for item in shared.json()["items"]]) == (
            "Party",
            [placed],
        )
        assert shared.json()["items"][0]["title"] == "Photo"  # not "placed", from the file name
        for private in ("placed", "latitude", "location", "uploaded_by", "charles2ke", "filename", "camera"):
            assert private not in shared.text
        for name in ("thumb", "view"):
            response = guest.get(f"{base}/{placed}/{name}")
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert metadata.location(response.content, "image/jpeg") is None
        assert guest.get(f"{base}/{hidden}/view").status_code == 404

        # Nothing else opens up: neither other views nor changes.
        assert guest.get("/api/albums").status_code == 401
        assert guest.get(f"/api/media/{placed}/original").status_code == 401
        assert guest.delete(f"/api/media/{placed}").status_code == 401
        assert guest.post(f"/api/albums/{album}/media/delete", json={"ids": [placed]}).status_code == 401

    log = events(owner)
    names = [event["event"] for event in log]
    for name in ("create_share", "open_share", "view_shared_media", "share_denied"):
        assert name in names
    assert secret not in json.dumps(log)
    owner.app.state.audit.flush()
    assert not any(secret.encode() in body for body in github[0].files(AUDIT_REPO).values())


def test_a_share_link_stops_at_revocation_and_expiry(
    github: Github, full: Settings, owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixel import shares

    state, _ = github

    def data_reads() -> int:
        prefix = f"/repos/{DATA_REPO}/"
        return sum(method == "GET" and path.startswith(prefix) for method, path in state.requests)

    album = create_album(owner)
    media = upload(owner, album, "a.jpg", jpeg(), jpeg()).json()["id"]
    first, second = (owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json() for _ in range(2))
    for share in (first, second):  # open and warm the cache, in the same server
        assert open_link(owner, share["link"]).status_code == 200
        assert owner.get(f"/api/shared/{share['id']}/media/{media}/thumb").status_code == 200

    assert owner.delete(f"/api/shares/{first['id']}").status_code == 200
    before_revoked_read = data_reads()
    assert owner.get(f"/api/shared/{first['id']}/media/{media}/thumb").status_code == 404
    after_revoked_read = data_reads()
    assert after_revoked_read > before_revoked_read
    assert open_link(owner, first["link"]).status_code == 404
    assert data_reads() == after_revoked_read
    assert owner.get(f"/api/shared/{second['id']}/media/{media}/thumb").status_code == 200
    states = {share["id"]: share["active"] for share in owner.get("/api/shares").json()["shares"]}
    assert states == {first["id"]: False, second["id"]: True}

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=1, seconds=1)

    monkeypatch.setattr(shares, "datetime", Later)
    before_expired_read = data_reads()
    assert owner.get(f"/api/shared/{second['id']}/media/{media}/thumb").status_code == 404
    after_expired_read = data_reads()
    assert after_expired_read > before_expired_read
    assert open_link(owner, second["link"]).status_code == 404
    assert data_reads() == after_expired_read


def test_inactive_share_reads_are_cached_with_a_fixed_limit(
    full: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixel import shares

    reads: list[str] = []

    def missing(_: object, share_id: str) -> shares.SharedAlbum:
        reads.append(share_id)
        raise shares._unavailable()

    monkeypatch.setattr(shares.SharedAlbums, "_read", staticmethod(missing))
    albums = shares.SharedAlbums(full)
    share_ids = [uuid4().hex for _ in range(shares.MAX_CACHED + 1)]
    monkeypatch.setattr(albums, "_share_ids", lambda _: frozenset(share_ids))
    clock = [time.monotonic()]
    monkeypatch.setattr(shares, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    for _ in range(2):
        with pytest.raises(store.StoreError):
            albums._load(share_ids[0])
    assert reads == [share_ids[0]]

    for _ in range(2):
        with pytest.raises(store.StoreError):
            albums._load("invalid/id")
    assert "invalid/id" not in reads
    assert "invalid/id" not in albums._cache

    for share_id in share_ids[1:]:
        clock[0] += shares.CACHE_SECONDS / shares.MAX_UNCACHED_LOOKUPS
        with pytest.raises(store.StoreError):
            albums._load(share_id)
    assert len(albums._cache) == shares.MAX_CACHED

    clock[0] += shares.CACHE_SECONDS / shares.MAX_UNCACHED_LOOKUPS
    with pytest.raises(store.StoreError):
        albums._load(share_ids[0])
    assert reads.count(share_ids[0]) == 2


def test_unknown_share_ids_use_one_shared_index(github: Github, full: Settings, owner: TestClient) -> None:
    from pixel import shares

    album = create_album(owner)
    created = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    cached = shares.SharedAlbums(full)
    state, _ = github

    def data_reads() -> int:
        return sum(
            method == "GET" and path.startswith(f"/repos/{DATA_REPO}/") for method, path in state.requests
        )

    with pytest.raises(store.StoreError) as invalid:
        cached.open("invalid/id", "wrong")
    assert invalid.value.status == 404
    before = data_reads()

    def unknown(_: int) -> None:
        with pytest.raises(store.StoreError) as missing:
            cached.open(uuid4().hex, "wrong")
        assert missing.value.status == 404

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(unknown, range(100)))
    assert data_reads() - before == 2  # one ref and one ID listing, no share document reads
    assert not cached._cache
    assert cached.open(created["id"], created["link"].rsplit("/", 1)[1])


def test_share_index_refreshes_after_expiry_and_invalidation(
    github: Github, full: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixel import shares

    cached = shares.SharedAlbums(full)
    clock = [time.monotonic()]
    monkeypatch.setattr(shares, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    state, _ = github

    def missing() -> None:
        with pytest.raises(store.StoreError) as error:
            cached.open(uuid4().hex, "wrong")
        assert error.value.status == 404

    missing()
    first = len(state.requests)
    missing()
    assert len(state.requests) == first
    clock[0] += shares.CACHE_SECONDS + 1
    missing()
    assert len(state.requests) == first + 2
    cached.clear()
    missing()
    assert len(state.requests) == first + 4


def test_rotating_share_ids_and_client_addresses_do_not_repeat_repository_reads(
    github: Github, owner: TestClient
) -> None:
    from fastapi import Response
    from starlette.requests import Request

    route = next(
        route for route in owner.app.routes if getattr(route, "path", "") == "/api/shared/{share_id}/open"
    )
    state, _ = github
    before = len(state.requests)

    async def exercise() -> None:
        for i in range(100):
            share_id = uuid4().hex
            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": f"/api/shared/{share_id}/open",
                    "headers": [],
                    "client": (f"192.0.2.{i + 1}", 1234),
                }
            )
            with pytest.raises(store.StoreError) as error:
                await route.endpoint(request, Response(), share_id, {"secret": "wrong"})
            assert error.value.status == 404

    run_async(exercise())
    assert len(state.requests) - before == 2


def test_failed_share_index_reads_are_rate_bounded(full: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from pixel import shares

    cached = shares.SharedAlbums(full)
    assert cached.db is not None
    attempts = 0
    clock = [time.monotonic()]
    monkeypatch.setattr(shares, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def fail(*, refresh: bool) -> str:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("repository unavailable")

    monkeypatch.setattr(cached.db, "resolve_ref", fail)
    with pytest.raises(RuntimeError, match="repository unavailable"):
        cached.open(uuid4().hex, "wrong")
    for _ in range(50):
        with pytest.raises(store.StoreError) as error:
            cached.open(uuid4().hex, "wrong")
        assert error.value.status == 503
    assert attempts == 1
    clock[0] += shares.CACHE_SECONDS + 1
    with pytest.raises(RuntimeError, match="repository unavailable"):
        cached.open(uuid4().hex, "wrong")
    assert attempts == 2


def test_share_index_invalidation_during_reservation_does_not_leave_a_cooldown(
    full: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixel import shares

    cached = shares.SharedAlbums(full)
    reserve = cached._reserve_lookup

    def invalidate_and_reserve() -> None:
        cached.clear()
        reserve()

    monkeypatch.setattr(cached, "_reserve_lookup", invalidate_and_reserve)
    for _ in range(2):
        with pytest.raises(store.StoreError) as error:
            cached.open(uuid4().hex, "wrong")
        assert error.value.status == 404
    assert cached._index is not None
    assert len(cached._lookups) == 1


@pytest.mark.parametrize("status", [429, 503])
def test_share_capacity_errors_do_not_count_as_bad_secret_attempts(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    failed_attempts = []
    finish = pixel.app.LoginThrottle.finish

    def unavailable(self, share_id, secret):
        raise store.StoreError("Try again later.", status)

    def track_finish(throttle, client, *, failed):
        failed_attempts.append(failed)
        finish(throttle, client, failed=failed)

    monkeypatch.setattr(pixel.app.SharedAlbums, "open", unavailable)
    monkeypatch.setattr(pixel.app.LoginThrottle, "finish", track_finish)
    for _ in range(35):
        response = owner.post(f"/api/shared/{uuid4().hex}/open", json={"secret": "wrong"})
        assert response.status_code == status
    assert failed_attempts == [False] * 35


def test_uncached_share_reads_have_a_global_budget(
    full: Settings, owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixel import shares

    album = create_album(owner)
    created = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    cached = shares.SharedAlbums(full)
    secret = created["link"].rsplit("/", 1)[1]
    assert cached.open(created["id"], secret)
    clock = [time.monotonic()]
    monkeypatch.setattr(shares, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    ids = frozenset(uuid4().hex for _ in range(shares.MAX_UNCACHED_LOOKUPS + 1))
    monkeypatch.setattr(cached, "_share_ids", lambda _: ids)
    reads = 0

    def missing(_: object, share_id: str) -> shares.SharedAlbum:
        nonlocal reads
        reads += 1
        raise shares._unavailable()

    monkeypatch.setattr(shares.SharedAlbums, "_read", staticmethod(missing))
    statuses = []
    for share_id in ids:
        with pytest.raises(store.StoreError) as error:
            cached.open(share_id, "wrong")
        statuses.append(error.value.status)
    assert reads == shares.MAX_UNCACHED_LOOKUPS - 2  # initial index and snapshot also use the budget
    assert 429 in statuses
    assert cached.open(created["id"], secret)
    cached.clear()
    with pytest.raises(store.StoreError) as error:
        cached.open(next(iter(ids)), "wrong")
    assert error.value.status == 429  # invalidation cannot reset the global budget
    clock[0] += shares.CACHE_SECONDS + 1
    with pytest.raises(store.StoreError) as error:
        cached.open(next(iter(ids)), "wrong")
    assert error.value.status == 404
    assert reads == shares.MAX_UNCACHED_LOOKUPS - 1


def test_inactive_share_cache_refreshes_by_ttl_and_clear(
    github: Github, full: Settings, owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixel import shares

    state, _ = github

    def data_reads() -> int:
        prefix = f"/repos/{DATA_REPO}/"
        return sum(method == "GET" and path.startswith(prefix) for method, path in state.requests)

    album = create_album(owner)
    created = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    share_id = created["id"]
    secret = created["link"].rsplit("/", 1)[1]
    cached = shares.SharedAlbums(full)

    assert cached.open(share_id, secret)
    first_read = data_reads()
    assert cached.open(share_id, secret)
    assert data_reads() == first_read

    with monkeypatch.context() as patch:
        clock = [time.monotonic()]
        patch.setattr(shares, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        clock[0] += shares.CACHE_SECONDS + 1
        assert cached.open(share_id, secret)
        assert data_reads() > first_read

        before_clear = data_reads()
        cached.clear()
        assert cached.open(share_id, secret)
        assert data_reads() > before_clear

        assert owner.delete(f"/api/shares/{share_id}").status_code == 200
        cached.clear()
        before_revoke_read = data_reads()
        with pytest.raises(store.StoreError):
            cached.open(share_id, secret)
        after_revoke_read = data_reads()
        assert after_revoke_read > before_revoke_read
        with pytest.raises(store.StoreError):
            cached.open(share_id, secret)
        assert data_reads() == after_revoke_read

        clock[0] += shares.CACHE_SECONDS + 1
        with pytest.raises(store.StoreError):
            cached.open(share_id, secret)
        assert data_reads() > after_revoke_read


def test_share_links_show_given_titles_but_not_file_names(owner: TestClient) -> None:
    album = create_album(owner)
    photo = upload(owner, album, "Jane Doe passport.jpg", jpeg(), jpeg()).json()["id"]
    upload(owner, album, "Jane Doe.mp4", place_video())
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    shared = open_link(owner, share["link"])
    assert [item["title"] for item in shared.json()["items"]] == ["Photo", "Video"]
    assert "Jane" not in shared.text
    owner.patch(f"/api/media/{photo}", json={"title": "Cutting the cake"})
    titles = [item["title"] for item in open_link(owner, share["link"]).json()["items"]]
    assert titles == ["Cutting the cake", "Video"]


def test_trashed_photos_leave_an_open_share_at_once(owner: TestClient) -> None:
    album = create_album(owner)
    media = upload(owner, album, "a.jpg", jpeg(), jpeg()).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    open_link(owner, share["link"])
    owner.delete(f"/api/media/{media}")
    assert owner.get(f"/api/shared/{share['id']}/media/{media}/thumb").status_code == 404
    assert open_link(owner, share["link"]).json()["items"] == []


def test_changes_reread_only_the_share_links_they_affect(github: Github, owner: TestClient) -> None:
    state, _ = github

    def data_reads() -> int:
        prefix = f"/repos/{DATA_REPO}/"
        return sum(method == "GET" and path.startswith(prefix) for method, path in state.requests)

    def share(album: str) -> dict:
        return owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()

    def titles(link: str) -> list[str]:
        return [item["title"] for item in open_link(owner, link).json()["items"]]

    def assert_warm(link: str) -> None:
        before = data_reads()
        assert open_link(owner, link).status_code == 200
        assert data_reads() == before

    party, other, target = (create_album(owner, name) for name in ("Party", "Other", "Target"))
    photo = upload(owner, party, "a.jpg", jpeg(), jpeg()).json()["id"]
    untouched, shared, destination = share(other), share(party), share(target)
    for link in (untouched, shared, destination):
        assert open_link(owner, link["link"]).status_code == 200

    owner.patch(f"/api/media/{photo}", json={"title": "Cake"})
    assert titles(shared["link"]) == ["Cake"]
    assert_warm(untouched["link"])
    assert_warm(destination["link"])

    moved = owner.post(f"/api/albums/{party}/media/move", json={"ids": [photo], "album": target})
    assert moved.status_code == 200, moved.text
    assert titles(shared["link"]) == []
    assert titles(destination["link"]) == ["Cake"]
    assert_warm(untouched["link"])

    # A new link and a revoked one take effect at once, without rereading the others.
    added = share(party)
    assert open_link(owner, added["link"]).status_code == 200
    assert owner.delete(f"/api/shares/{added['id']}").status_code == 200
    assert open_link(owner, added["link"]).status_code == 404
    for link in (untouched, shared, destination):
        assert_warm(link["link"])

    # Restoring brings back a deleted album, including a link already found unavailable.
    assert owner.delete(f"/api/albums/{target}?with_media=true").status_code == 200
    assert open_link(owner, destination["link"]).status_code == 404
    assert owner.post("/api/trash/restore", json={"ids": [photo]}).status_code == 200
    assert titles(destination["link"]) == ["Cake"]
    assert_warm(untouched["link"])


@pytest.mark.parametrize("related", [False, True])
def test_share_read_overlapping_a_change_is_cached_only_if_unaffected(
    full: Settings, owner: TestClient, monkeypatch: pytest.MonkeyPatch, related: bool
) -> None:
    from pixel import shares

    album = create_album(owner)
    created = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    secret = created["link"].rsplit("/", 1)[1]
    cached = shares.SharedAlbums(full)
    read = cached._read

    def change_during_read(db: object, share_id: str) -> shares.SharedAlbum:
        shared = read(db, share_id)
        cached.forget(album if related else uuid4().hex)
        return shared

    monkeypatch.setattr(cached, "_read", change_during_read)
    assert cached.open(created["id"], secret)
    assert (cached.open_cached(created["id"], secret) is None) == related


def test_share_links_need_a_server_token_and_a_sensible_lifetime(
    client: TestClient, owner: TestClient
) -> None:
    album = create_album(owner)
    for days in (0, 366, "7", True, None):
        assert owner.post(f"/api/albums/{album}/shares", json={"days": days}).status_code == 422
    sign_in(client, OWNER)
    assert client.get("/api/session").json()["sharing_enabled"] is False
    assert client.post(f"/api/albums/{album}/shares", json={"days": 7}).status_code == 404
    assert client.post("/api/shared/anything/open", json={"secret": "x"}).status_code == 404


def test_shared_videos_play_without_their_location(owner: TestClient) -> None:
    album = create_album(owner)
    data = place_video()
    media = upload(owner, album, "a.mp4", data).json()["id"]
    telemetry = upload(owner, album, "drone.mp4", place_video(b"meta", box(b"stsd", b"gpmd"))).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    open_link(owner, share["link"])
    url = f"/api/shared/{share['id']}/media/{media}/view"
    whole = owner.get(url)
    assert whole.status_code == 200 and len(whole.content) == len(data)
    assert b"+48.8584" not in whole.content and b"\xa9xyz" not in whole.content
    assert whole.content.endswith(bytes(range(200)))
    for start in range(0, len(data) - 10, 7):
        part = owner.get(url, headers={"Range": f"bytes={start}-{start + 9}"})
        assert (part.status_code, part.content) == (206, whole.content[start : start + 10])
    assert owner.get(f"/api/shared/{share['id']}/media/{telemetry}/view").status_code == 415


def test_shared_video_scan_and_stream_use_one_immutable_revision(
    github: Github, owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    album = create_album(owner)
    original = place_video()
    media = upload(owner, album, "a.mp4", original).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    open_link(owner, share["link"])

    documents = github[0].files(DATA_REPO)
    path = json.loads(documents[f"data/media/{media}.json"])["path"]
    replacement = place_video(media=box(b"udta", b"new-private-location"))
    db = store.open_db(owner.app.state.settings, OWNER)
    open_raw = pixel.app.open_raw
    swapped = False

    def replace_after_scan(*args, **kwargs):
        nonlocal swapped
        raw = open_raw(*args, **kwargs)
        if not swapped and kwargs.get("range_header") is None:
            swapped = True
            commit_files(db, {path: replacement}, message="test: replace video at same path")
        return raw

    monkeypatch.setattr("pixel.app.open_raw", replace_after_scan)
    url = f"/api/shared/{share['id']}/media/{media}/view"
    first = owner.get(url)
    assert first.status_code == 200
    assert first.content.endswith(bytes(range(200)))
    assert b"new-private-location" not in first.content

    second = owner.get(url)
    assert second.status_code == 200
    assert b"new-private-location" not in second.content


def test_video_cleaning_does_not_hold_cache_lock_during_download(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    album = create_album(owner)
    first_id = upload(owner, album, "first.mp4", place_video()).json()["id"]
    second_id = upload(owner, album, "second.mp4", place_video(media=box(b"udta", b"second"))).json()["id"]
    assert first_id != second_id
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    open_link(owner, share["link"])
    second_url = f"/api/shared/{share['id']}/media/{second_id}/view"
    assert owner.get(second_url).status_code == 200

    original_open_raw = pixel.app.open_raw
    waiting = threading.Event()
    release = threading.Event()
    opened_raw = []

    def pause_first(*args, **kwargs):
        raw = original_open_raw(*args, **kwargs)
        opened_raw.append(raw)
        if args[3].endswith(f"{first_id}.mp4") and kwargs.get("range_header") is None:
            waiting.set()
            release.wait(timeout=5)
        return raw

    monkeypatch.setattr("pixel.app.open_raw", pause_first)
    from starlette.requests import Request

    route = next(
        route
        for route in owner.app.routes
        if getattr(route, "path", None) == "/api/shared/{share_id}/media/{media_id}/view"
    )
    cookie = owner.cookies.get("pixel_share")

    def view(media_id: str):
        path = f"/api/shared/{share['id']}/media/{media_id}/view"
        request = Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": [(b"cookie", f"pixel_share={cookie}".encode())],
                "client": ("127.0.0.1", 12345),
                "server": ("testserver", 80),
            }
        )
        return asyncio.run(route.endpoint(request, share["id"], media_id))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(view, first_id)
        assert waiting.wait(timeout=3)
        second = pool.submit(view, second_id)
        try:
            response = second.result(timeout=3)
        finally:
            release.set()
        assert response.status_code == 200
        first_response = first.result(timeout=5)
        assert first_response.status_code == 200
    for raw in opened_raw:
        raw.response.close()


def test_shared_photo_semaphore_blocks_third_download_until_render_finishes(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    album = create_album(owner)
    photos = [
        upload(owner, album, f"{index}.jpg", jpeg(color), jpeg(color)).json()["id"]
        for index, color in enumerate(("red", "green", "blue"))
    ]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    open_link(owner, share["link"])

    original_open_raw = pixel.app.open_raw
    original_render = images.render
    render_lock = threading.Lock()
    render_count = 0
    two_rendering = threading.Event()
    third_download = threading.Event()
    release = threading.Event()

    def track_download(*args, **kwargs):
        if args[3].endswith(f"{photos[2]}.jpg"):
            third_download.set()
        return original_open_raw(*args, **kwargs)

    def pause_render(data, size):
        nonlocal render_count
        with render_lock:
            render_count += 1
            number = render_count
        if number <= 2:
            if number == 2:
                two_rendering.set()
            release.wait(timeout=5)
        return original_render(data, size)

    monkeypatch.setattr("pixel.app.open_raw", track_download)
    monkeypatch.setattr("pixel.app.images.render", pause_render)
    clients = [TestClient(owner.app) for _ in range(3)]
    for client in clients:
        client.cookies.update(owner.cookies)
    urls = [f"/api/shared/{share['id']}/media/{media}/view" for media in photos]
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(clients[0].get, urls[0])
        second = pool.submit(clients[1].get, urls[1])
        assert two_rendering.wait(timeout=3)
        third = pool.submit(clients[2].get, urls[2])
        try:
            assert not third_download.wait(timeout=0.2)
        finally:
            release.set()
        results = [first.result(timeout=5), second.result(timeout=5), third.result(timeout=5)]
    for client in clients:
        client.close()
    assert [response.status_code for response in results] == [200, 200, 200]
    assert third_download.is_set()


def test_share_snapshot_reload_does_not_block_unrelated_requests(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    album = create_album(owner)
    media = upload(owner, album, "photo.jpg", jpeg(), jpeg()).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    assert owner.patch(f"/api/media/{media}", json={"title": "Changed"}).status_code == 200

    reading = threading.Event()
    queued = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    submissions = 0
    reads = 0
    original_read = pixel.app.SharedAlbums._read
    original_submit = ThreadPoolExecutor.submit

    def pause_read(db, share_id):
        nonlocal reads
        reads += 1
        reading.set()
        if not release.wait(timeout=15):
            raise RuntimeError("snapshot wait timed out")
        return original_read(db, share_id)

    def track_submit(executor, fn, *args, **kwargs):
        nonlocal submissions
        result = original_submit(executor, fn, *args, **kwargs)
        if executor._thread_name_prefix == "pixel-share-snapshot":
            with lock:
                submissions += 1
                if submissions == 43:
                    queued.set()
        return result

    monkeypatch.setattr(pixel.app.SharedAlbums, "_read", staticmethod(pause_read))
    monkeypatch.setattr(ThreadPoolExecutor, "submit", track_submit)
    base = f"/api/shared/{share['id']}/media/{media}"
    with ThreadPoolExecutor(max_workers=44) as pool:
        jobs = [pool.submit(owner.get, f"{base}/{'thumb' if i % 2 else 'view'}") for i in range(42)]
        jobs.append(pool.submit(open_link, owner, share["link"]))
        try:
            assert reading.wait(timeout=5)
            assert queued.wait(timeout=10)
            assert pool.submit(owner.get, "/api/session").result(timeout=3).status_code == 200
        finally:
            release.set()
        assert all(job.result(timeout=15).status_code == 200 for job in jobs)
    assert reads == 1


def test_warm_share_bypasses_blocked_snapshot_reload(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    cold_album = create_album(owner, "Cold")
    cold_media = upload(owner, cold_album, "cold.jpg", jpeg(), jpeg()).json()["id"]
    cold = owner.post(f"/api/albums/{cold_album}/shares", json={"days": 1}).json()

    warm_album = create_album(owner, "Warm")
    warm_media = upload(owner, warm_album, "warm.jpg", jpeg(), jpeg()).json()["id"]
    warm = owner.post(f"/api/albums/{warm_album}/shares", json={"days": 1}).json()

    assert open_link(owner, warm["link"]).status_code == 200
    assert open_link(owner, cold["link"]).status_code == 200

    reading = threading.Event()
    release = threading.Event()
    original_cached = pixel.app.SharedAlbums._cached
    original_read = pixel.app.SharedAlbums._read

    def force_cold(self, share_id):
        if share_id == cold["id"]:
            return False, None
        return original_cached(self, share_id)

    def pause_cold(db, share_id):
        if share_id == cold["id"]:
            reading.set()
            if not release.wait(timeout=15):
                raise RuntimeError("snapshot wait timed out")
        return original_read(db, share_id)

    monkeypatch.setattr(pixel.app.SharedAlbums, "_cached", force_cold)
    monkeypatch.setattr(pixel.app.SharedAlbums, "_read", staticmethod(pause_cold))

    with ThreadPoolExecutor(max_workers=5) as pool:
        cold_url = f"/api/shared/{cold['id']}/media/{cold_media}/thumb"
        cold_job = pool.submit(owner.get, cold_url)
        try:
            assert reading.wait(timeout=5)
            warm_thumb = pool.submit(owner.get, f"/api/shared/{warm['id']}/media/{warm_media}/thumb")
            warm_view = pool.submit(owner.get, f"/api/shared/{warm['id']}/media/{warm_media}/view")
            assert warm_thumb.result(timeout=10).status_code == 200
            assert warm_view.result(timeout=10).status_code == 200
            warm_open = pool.submit(open_link, owner, warm["link"])
            wrong_open = pool.submit(open_link, owner, warm["link"], "wrong")
            assert warm_open.result(timeout=10).status_code == 200
            assert wrong_open.result(timeout=10).status_code == 404
        finally:
            release.set()
        assert cold_job.result(timeout=15).status_code == 200

    # An unexpected error must not keep the visitor's throttle reservation.
    for _ in range(31):
        with pytest.raises(UnicodeEncodeError):
            owner.post(
                f"/api/shared/{warm['id']}/open",
                content=rb'{"secret":"\ud800"}',
                headers={"Content-Type": "application/json"},
            )
    assert open_link(owner, warm["link"]).status_code == 200


def test_cancelled_share_open_preserves_throttle_reservations(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException, Response
    from starlette.requests import Request

    album = create_album(owner)
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    reading = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original_read = pixel.app.SharedAlbums._read
    original_finish = pixel.app.LoginThrottle.finish

    def pause_read(db, share_id):
        reading.set()
        if not release.wait(timeout=15):
            raise RuntimeError("snapshot wait timed out")
        return original_read(db, share_id)

    def track_finish(throttle, client, *, failed):
        original_finish(throttle, client, failed=failed)
        if failed:
            finished.set()

    monkeypatch.setattr(pixel.app.SharedAlbums, "_read", staticmethod(pause_read))
    monkeypatch.setattr(pixel.app.LoginThrottle, "finish", track_finish)
    route = next(
        route for route in owner.app.routes if getattr(route, "path", "") == "/api/shared/{share_id}/open"
    )

    def request():
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": f"/api/shared/{share['id']}/open",
                "headers": [],
                "client": ("127.0.0.2", 1234),
            }
        )

    async def exercise():
        def open_attempt():
            return asyncio.create_task(
                route.endpoint(request(), Response(), share["id"], {"secret": "wrong"})
            )

        first = open_attempt()
        tasks = []
        try:
            assert await asyncio.to_thread(reading.wait, 5)
            tasks = [open_attempt() for _ in range(29)]
            await asyncio.sleep(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            with pytest.raises(HTTPException) as blocked:
                await route.endpoint(request(), Response(), share["id"], {"secret": "wrong"})
            assert blocked.value.status_code == 429
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            replacement = open_attempt()
            tasks.append(replacement)
            await asyncio.sleep(0)
            assert not replacement.done()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            release.set()
        assert await asyncio.to_thread(finished.wait, 5)

    run_async(exercise())


def test_shared_photo_burst_does_not_block_unrelated_requests(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    album = create_album(owner)
    media = upload(owner, album, "photo.jpg", jpeg(), jpeg()).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    two_rendering = threading.Event()
    all_checked = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    rendered_count = 0
    checked_count = 0
    original_render = images.render
    original_granted_cached = pixel.app.SharedAlbums.granted_cached

    def pause_render(data, size):
        nonlocal rendered_count
        with lock:
            rendered_count += 1
            if rendered_count == 2:
                two_rendering.set()
        if not release.wait(timeout=15):
            raise RuntimeError("render wait timed out")
        return original_render(data, size)

    def track_granted_cached(*args, **kwargs):
        nonlocal checked_count
        result = original_granted_cached(*args, **kwargs)
        with lock:
            checked_count += 1
            if checked_count == 42:
                all_checked.set()
        return result

    monkeypatch.setattr(pixel.app.images, "render", pause_render)
    monkeypatch.setattr(pixel.app.SharedAlbums, "granted_cached", track_granted_cached)
    url = f"/api/shared/{share['id']}/media/{media}/thumb"
    with ThreadPoolExecutor(max_workers=43) as pool:
        jobs = [pool.submit(owner.get, url) for _ in range(42)]
        try:
            assert two_rendering.wait(timeout=5)
            assert all_checked.wait(timeout=10)
            assert pool.submit(owner.get, "/api/session").result(timeout=3).status_code == 200
            assert rendered_count == 2
        finally:
            release.set()
        assert all(job.result(timeout=15).status_code == 200 for job in jobs)


def test_cancelled_photo_render_keeps_its_worker_until_finished(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.requests import Request

    album = create_album(owner)
    media = upload(owner, album, "photo.jpg", jpeg(), jpeg()).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    cookie = owner.cookies.get("pixel_share")
    path = f"/api/shared/{share['id']}/media/{media}/thumb"
    route = next(
        route
        for route in owner.app.routes
        if getattr(route, "path", "").endswith("/thumb")
        and getattr(route, "path", "").startswith("/api/shared/")
    )
    two_started = threading.Event()
    third_started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    count = 0
    original_render = images.render

    def pause_render(data, size):
        nonlocal count
        with lock:
            count += 1
            if count == 2:
                two_started.set()
            if count == 3:
                third_started.set()
        if not release.wait(timeout=10):
            raise RuntimeError("render wait timed out")
        return original_render(data, size)

    monkeypatch.setattr(pixel.app.images, "render", pause_render)

    async def exercise():
        def request():
            return Request(
                {
                    "type": "http",
                    "method": "GET",
                    "path": path,
                    "headers": [(b"cookie", f"pixel_share={cookie}".encode())],
                }
            )

        first = asyncio.create_task(route.endpoint(request(), share["id"], media))
        second = asyncio.create_task(route.endpoint(request(), share["id"], media))
        try:
            assert await asyncio.to_thread(two_started.wait, 5)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            third = asyncio.create_task(route.endpoint(request(), share["id"], media))
            assert not await asyncio.to_thread(third_started.wait, 0.3)
        finally:
            release.set()
        assert (await second).status_code == 200
        assert (await third).status_code == 200
        assert third_started.is_set()

    run_async(exercise())


@pytest.mark.parametrize("version,size", [(0, 100), (1, 112)])
def test_shared_video_validates_movie_header(owner: TestClient, version: int, size: int) -> None:
    header = bytearray(size)
    header[0] = version
    video = box(b"moov", box(b"mvhd", bytes(header))) + box(b"mdat", b"video samples")
    assert metadata.location_free_patches(video, "video/mp4") is not None
    private = b"+48.8584+002.2945/ private camera"
    album = create_album(owner)
    unsafe = (
        box(b"ftyp", b"mp42\x00\x00\x00\x00mp42isom")
        + box(b"moov", box(b"mvhd", bytes(header) + private))
        + box(b"mdat", b"video samples")
    )
    uploaded = upload(owner, album, "private.mp4", unsafe)
    assert uploaded.status_code == 201, uploaded.text
    media = uploaded.json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    url = f"/api/shared/{share['id']}/media/{media}/view"
    offset = unsafe.index(private)
    for headers in ({}, {"Range": f"bytes={offset}-{offset + len(private) - 1}"}):
        response = owner.get(url, headers=headers)
        assert response.status_code == 415
        assert private not in response.content
    for invalid in (bytes(header[:-1]), bytes([2]) + bytes(header[1:]), bytes(header) + private):
        assert metadata.location_free_patches(box(b"moov", box(b"mvhd", invalid)), "video/mp4") is None
    for offset in (1, 26 + (12 if version else 0), 72 + (12 if version else 0)):
        invalid = bytearray(header)
        invalid[offset] = 1
        assert metadata.location_free_patches(box(b"moov", box(b"mvhd", bytes(invalid))), "video/mp4") is None


@pytest.mark.parametrize(
    ("kind", "version", "size"), [(b"tkhd", 0, 84), (b"tkhd", 1, 96), (b"mdhd", 0, 24), (b"mdhd", 1, 36)]
)
def test_shared_video_validates_track_and_media_headers(
    owner: TestClient, kind: bytes, version: int, size: int
) -> None:
    header = bytearray(size)
    header[0] = version
    if kind == b"tkhd":
        header[3] = 3

    def video(payload: bytes) -> bytes:
        handler = box(b"hdlr", bytes(8) + b"vide" + bytes(12))
        track_header = box(kind, payload) if kind == b"tkhd" else b""
        media_header = box(kind, payload) if kind == b"mdhd" else b""
        return (
            box(b"ftyp", b"mp42\x00\x00\x00\x00mp42isom")
            + box(b"moov", box(b"trak", track_header + box(b"mdia", media_header + handler)))
            + box(b"mdat", b"video samples")
        )

    assert metadata.location_free_patches(video(bytes(header)), "video/mp4") is not None
    private = b"+48.8584+002.2945/ private filename"
    unsafe = video(bytes(header) + private)
    assert metadata.location_free_patches(unsafe, "video/mp4") is None
    album = create_album(owner)
    uploaded = upload(owner, album, "private.mp4", unsafe)
    assert uploaded.status_code == 201
    media = uploaded.json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    url = f"/api/shared/{share['id']}/media/{media}/view"
    offset = unsafe.index(private)
    for headers in ({}, {"Range": f"bytes={offset}-{offset + len(private) - 1}"}):
        response = owner.get(url, headers=headers)
        assert response.status_code == 415
        assert private not in response.content

    for invalid in (bytes(header[:-1]), bytes([2]) + bytes(header[1:]), bytes(header) + private):
        assert metadata.location_free_patches(video(invalid), "video/mp4") is None
    shift = 12 if version else 0
    reserved = (
        (16 + (8 if version else 0), 24 + shift, 38 + shift)
        if kind == b"tkhd"
        else (1, 20 + shift, 22 + shift)
    )
    for index in reserved:
        invalid = bytearray(header)
        invalid[index] = 0x80 if kind == b"mdhd" and index == 20 + shift else 1
        assert metadata.location_free_patches(video(bytes(invalid)), "video/mp4") is None
    if kind == b"tkhd":
        invalid = bytearray(header)
        invalid[2] = 1
        assert metadata.location_free_patches(video(bytes(invalid)), "video/mp4") is None


def test_video_scan_semaphore_limits_first_time_downloads(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    album = create_album(owner)
    first_id = upload(owner, album, "first.mp4", place_video()).json()["id"]
    second_id = upload(owner, album, "second.mp4", place_video(media=box(b"udta", b"second"))).json()["id"]
    assert first_id != second_id
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    open_link(owner, share["link"])

    original_open_raw = pixel.app.open_raw
    first_started = threading.Event()
    second_started = threading.Event()
    release = threading.Event()

    def pause_first(*args, **kwargs):
        if kwargs.get("range_header") is None:
            if args[3].endswith(f"{first_id}.mp4"):
                first_started.set()
                release.wait(timeout=5)
            elif args[3].endswith(f"{second_id}.mp4"):
                second_started.set()
        return original_open_raw(*args, **kwargs)

    monkeypatch.setattr("pixel.app.open_raw", pause_first)
    first_client = TestClient(owner.app)
    second_client = TestClient(owner.app)
    first_client.cookies.update(owner.cookies)
    second_client.cookies.update(owner.cookies)
    first_url = f"/api/shared/{share['id']}/media/{first_id}/view"
    second_url = f"/api/shared/{share['id']}/media/{second_id}/view"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(first_client.get, first_url)
        assert first_started.wait(timeout=3)
        second = pool.submit(second_client.get, second_url)
        try:
            assert not second_started.wait(timeout=0.2)
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 200
        assert second.result(timeout=5).status_code == 200
    first_client.close()
    second_client.close()


def test_video_scan_burst_does_not_block_unrelated_requests(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    album = create_album(owner)
    slow = upload(owner, album, "slow.mp4", place_video()).json()["id"]
    cached = upload(owner, album, "cached.mp4", place_video(media=box(b"udta", b"cached"))).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    slow_url = f"/api/shared/{share['id']}/media/{slow}/view"
    cached_url = f"/api/shared/{share['id']}/media/{cached}/view"
    cached_response = owner.get(cached_url)
    assert cached_response.status_code == 200

    original_open_raw = pixel.app.open_raw
    original_granted_cached = pixel.app.SharedAlbums.granted_cached
    scanning = threading.Event()
    all_checked = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    checked_count = 0
    scan_count = 0

    def pause_scan(*args, **kwargs):
        nonlocal scan_count
        if args[3].endswith(f"{slow}.mp4") and "range_header" not in kwargs:
            with lock:
                scan_count += 1
            scanning.set()
            if not release.wait(timeout=15):
                raise RuntimeError("video scan wait timed out")
        return original_open_raw(*args, **kwargs)

    def track_granted_cached(*args, **kwargs):
        nonlocal checked_count
        result = original_granted_cached(*args, **kwargs)
        with lock:
            checked_count += 1
            if checked_count == 42:
                all_checked.set()
        return result

    monkeypatch.setattr(pixel.app, "open_raw", pause_scan)
    monkeypatch.setattr(pixel.app.SharedAlbums, "granted_cached", track_granted_cached)
    with ThreadPoolExecutor(max_workers=44) as pool:
        jobs = [pool.submit(owner.get, slow_url) for _ in range(42)]
        try:
            assert scanning.wait(timeout=5)
            assert all_checked.wait(timeout=10)
            assert pool.submit(owner.get, "/api/session").result(timeout=3).status_code == 200
            partial = pool.submit(owner.get, cached_url, headers={"Range": "bytes=0-9"}).result(timeout=3)
            assert (partial.status_code, partial.content) == (206, cached_response.content[:10])
            assert scan_count == 1
        finally:
            release.set()
        assert all(job.result(timeout=15).status_code == 200 for job in jobs)
    assert scan_count == 1


def test_failed_video_scan_can_be_retried(owner: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    album = create_album(owner)
    media = upload(owner, album, "video.mp4", place_video()).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    original_open_raw = pixel.app.open_raw
    attempts = 0

    def fail_once(*args, **kwargs):
        nonlocal attempts
        if "range_header" not in kwargs:
            attempts += 1
            if attempts == 1:
                raise RuntimeError("scan failed")
        return original_open_raw(*args, **kwargs)

    monkeypatch.setattr(pixel.app, "open_raw", fail_once)
    url = f"/api/shared/{share['id']}/media/{media}/view"
    with pytest.raises(RuntimeError, match="scan failed"):
        owner.get(url)
    assert owner.get(url).status_code == 200
    assert attempts == 2


def test_video_cleaning_refuses_damaged_files() -> None:
    data = place_video()
    assert metadata.location_free_patches(data, "video/mp4")
    assert metadata.location_free_patches(data + b"junk", "video/mp4") is None
    assert metadata.location_free_patches(data[:60], "video/mp4") is None
    assert metadata.location_free_patches(b"\x1a\x45\xdf\xa3 LOCATION", "video/webm") is None
    assert metadata.location_free_patches(b"\x1a\x45\xdf\xa3 harmless-looking", "video/webm") is None
    assert (
        metadata.location_free_patches(place_video(b"meta", box(b"mebx", b"gps coordinates")), "video/mp4")
        is None
    )


def test_video_patching_copies_each_affected_chunk_once(monkeypatch: pytest.MonkeyPatch) -> None:
    copies = 0

    def counted_buffer(chunk: bytes) -> bytearray:
        nonlocal copies
        copies += 1
        return bytearray(chunk)

    monkeypatch.setattr(metadata, "bytearray", counted_buffer, raising=False)
    data = b"x" * (256 * 1024)
    patches: list[metadata.Patch] = [(i * 32, b"z" if i % 2 else 1) for i in range(4000)]
    expected = bytearray(data)
    for i in range(4000):
        expected[i * 32] = ord("z") if i % 2 else 0
    assert list(metadata.patched((data,), 0, patches)) == [bytes(expected)]
    assert copies == 1


@pytest.mark.parametrize("start", [0, 2, 10])
def test_video_patching_preserves_overlaps_and_range_offsets(start: int) -> None:
    data = b"abcdefghijklmnop"
    patches: list[metadata.Patch] = [
        (1, b"ABCD"),
        (4, 4),
        (7, b"XYZ"),
        (15, 4),
        (30, b"outside"),
        (-2, b"1234"),
        (11, 0),
    ]
    expected = b"34BC\x00\x00\x00XYZklmno\x00"
    chunks = [data[start : start + 3], b"", data[start + 3 : start + 8], data[start + 8 :]]
    result = list(metadata.patched(chunks, start, patches))
    assert [len(chunk) for chunk in result] == [len(chunk) for chunk in chunks]
    assert b"".join(result) == expected[start:]


def test_video_patching_keeps_unaffected_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_buffer(chunk: bytes) -> bytearray:
        pytest.fail("unaffected chunks must not be copied")

    monkeypatch.setattr(metadata, "bytearray", unexpected_buffer, raising=False)
    chunks = [b"unchanged", b"", b"also unchanged"]
    result = list(metadata.patched(chunks, 100, [(0, b"outside"), (100, 0), (200, 10)]))
    assert all(actual is original for actual, original in zip(result, chunks, strict=True))


def test_video_cleaning_blanks_metadata_nested_in_mdia() -> None:
    private = b"nested-metadata-location"
    minf = box(
        b"minf",
        box(b"vmhd", bytes(12))
        + box(b"dinf", box(b"udta", private))
        + box(
            b"stbl",
            box(b"stsd", bytes(8)) + box(b"udta", private),
        )
        + box(b"udta", private),
    )
    data = place_video(media=minf)
    patches = metadata.location_free_patches(data, "video/mp4")
    assert patches is not None
    clean = b"".join(metadata.patched((data,), 0, patches))
    assert private not in clean
    assert b"vmhd" in clean and b"stsd" in clean


def test_video_cleaning_blanks_handler_name_and_rejects_bad_headers() -> None:
    private = b"private-filename-and-gps"
    fixed_header = bytes(8) + b"vide" + bytes(12)

    def video_with_handler(payload: bytes) -> bytes:
        track = box(b"trak", box(b"mdia", box(b"hdlr", payload)))
        return box(b"ftyp", b"mp42" + bytes(4)) + box(b"moov", track) + box(b"mdat", bytes(range(20)))

    data = video_with_handler(fixed_header + private)
    patches = metadata.location_free_patches(data, "video/mp4")
    assert patches is not None
    clean = b"".join(metadata.patched((data,), 0, patches))
    assert len(clean) == len(data)
    assert private not in clean and b"vide" in clean
    assert clean.endswith(bytes(range(20)))
    start = data.index(private) + 3
    fragment = b"".join(metadata.patched((data[start : start + 10],), start, patches))
    assert fragment == clean[start : start + 10]

    bad_headers = (
        fixed_header[:23],
        b"\x01" + fixed_header[1:],
        b"\x00\x00\x00\x01" + fixed_header[4:],
        fixed_header[:4] + b"gps!" + fixed_header[8:],
        fixed_header[:12] + b"private-data",
    )
    for bad_header in bad_headers:
        assert metadata.location_free_patches(video_with_handler(bad_header), "video/mp4") is None


@pytest.mark.parametrize(
    ("kind", "playback_child"),
    [(b"mvex", b"trex"), (b"mfra", b"tfra"), (b"edts", b"elst"), (b"tref", b"hint"), (b"tapt", b"clef")],
)
def test_shared_videos_reject_unvalidated_containers(
    owner: TestClient, kind: bytes, playback_child: bytes
) -> None:
    album = create_album(owner)
    private = box(b"udta", box(b"\xa9xyz", b"+48.8584+002.2945/"))
    for contents in (b"", box(playback_child, bytes(24)), private):
        container = box(kind, contents)
        if kind == b"mfra":
            data = place_video() + container
        else:
            handler = box(b"mdia", box(b"hdlr", bytes(8) + b"vide" + bytes(13)))
            movie = container if kind == b"mvex" else box(b"trak", handler + container)
            data = box(b"ftyp", b"mp42" + bytes(4)) + box(b"moov", movie) + box(b"mdat", bytes(range(20)))
        assert metadata.location_free_patches(data, "video/mp4") is None
        media = upload(owner, album, f"{kind.decode()}.mp4", data).json()["id"]
        share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
        assert open_link(owner, share["link"]).status_code == 200
        url = f"/api/shared/{share['id']}/media/{media}/view"
        assert owner.get(url).status_code == 415
        assert owner.get(url, headers={"Range": "bytes=0-9"}).status_code == 415


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("kind", [b"avc1", b"mp4a"])
def test_shared_videos_reject_es_descriptors(owner: TestClient, nested: bool, kind: bytes) -> None:
    private = b"private-camera/+48.8584+002.2945.mp4"
    descriptor = b"\x00\x01\x40" + bytes([len(private)]) + private
    esds = box(b"esds", bytes(4) + b"\x03" + bytes([len(descriptor)]) + descriptor)
    entry = box(kind, bytes(78 if kind == b"avc1" else 28) + (box(b"wave", esds) if nested else esds))
    description = box(b"stsd", bytes(4) + struct.pack(">I", 1) + entry)
    data = place_video(b"vide" if kind == b"avc1" else b"soun", box(b"minf", box(b"stbl", description)))
    assert metadata.location_free_patches(data, "video/mp4") is None

    album = create_album(owner)
    media = upload(owner, album, "descriptor.mp4", data).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    url = f"/api/shared/{share['id']}/media/{media}/view"
    for headers in ({}, {"Range": "bytes=0-9"}):
        response = owner.get(url, headers=headers)
        assert response.status_code == 415
        assert private not in response.content


@pytest.mark.parametrize("kind", [b"hvc1", b"hev1", b"hev2"])
@pytest.mark.parametrize("private", [b"", b"camera/+48.8584+002.2945"])
def test_shared_videos_reject_unvalidated_hevc_configurations(
    owner: TestClient, kind: bytes, private: bytes
) -> None:
    header = bytearray(23)
    header[0] = 1
    header[13], header[15], header[16], header[17], header[18], header[21] = (
        0xF0,
        0xFC,
        0xFC,
        0xF8,
        0xF8,
        0x0F,
    )
    arrays = b""
    if private:
        header[22] = 1
        sei = b"\x4e\x01\x05" + bytes([16 + len(private)]) + bytes(range(16)) + private + b"\x80"
        arrays = b"\x27\x00\x01" + struct.pack(">H", len(sei)) + sei
    config = box(b"hvcC", bytes(header) + arrays)
    entry = box(kind, bytes(78) + config)
    description = box(b"stsd", bytes(4) + struct.pack(">I", 1) + entry)
    data = place_video(media=box(b"minf", box(b"stbl", description)))
    assert metadata.location_free_patches(data, "video/mp4") is None

    album = create_album(owner)
    media = upload(owner, album, "hevc.mp4", data).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    url = f"/api/shared/{share['id']}/media/{media}/view"
    offset = data.index(private) if private else 0
    for headers in ({}, {"Range": f"bytes={offset}-{offset + 9}"}):
        response = owner.get(url, headers=headers)
        assert response.status_code == 415
        if private:
            assert private not in response.content


@pytest.mark.parametrize(
    ("kind", "child"),
    [
        (b"av01", b""),
        (b"dav1", b""),
        (b"vvc1", b""),
        (b"vvi1", b""),
        (b"avc1", b"av1C"),
        (b"avc1", b"vvcC"),
        (b"avc1", b"av01"),
        (b"avc1", b"vvc1"),
        (b"encv", b""),
        (b"encv", b"av01"),
        (b"encv", b"dav1"),
        (b"encv", b"vvc1"),
        (b"encv", b"vvi1"),
    ],
)
def test_shared_videos_reject_unvalidated_av1_vvc(owner: TestClient, kind: bytes, child: bytes) -> None:
    private = b"private-camera/+48.8584+002.2945"
    if child in (b"av01", b"dav1", b"vvc1", b"vvi1"):
        extra = box(b"sinf", box(b"frma", child))
    elif child:
        extra = box(child, private)
    else:
        extra = b""
    entry = box(kind, bytes(78) + extra)
    description = box(b"stsd", bytes(4) + struct.pack(">I", 1) + entry)
    data = place_video(media=box(b"minf", box(b"stbl", description)))
    data += box(b"mdat", private)
    assert metadata.location_free_patches(data, "video/mp4") is None

    album = create_album(owner)
    media = upload(owner, album, "codec.mp4", data).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    url = f"/api/shared/{share['id']}/media/{media}/view"
    start = data.rindex(private)
    for headers in ({}, {"Range": f"bytes={start}-{start + 9}"}):
        response = owner.get(url, headers=headers)
        assert response.status_code == 415
        assert private not in response.content


@pytest.mark.parametrize("layout", ["iods", "schm", "sinf/schm"])
@pytest.mark.parametrize("contents", ["empty", "no-url", "private-url"])
def test_shared_videos_reject_unvalidated_url_boxes(owner: TestClient, layout: str, contents: str) -> None:
    private = b"https://private.example/camera/+48.8584+002.2945.mp4"
    if layout == "iods":
        descriptor = b"\x00\x5f" + bytes([len(private)]) + private
        payload = bytes(4) + b"\x10" + bytes([len(descriptor)]) + descriptor
        if contents == "no-url":
            payload = bytes(4) + b"\x10\x07\x00\x4f" + b"\xff" * 5
    else:
        payload = b"\x00\x00\x00\x01cenc\x00\x01\x00\x00" + private + b"\x00"
        if contents == "no-url":
            payload = bytes(4) + b"cenc\x00\x01\x00\x00"
    if contents == "empty":
        payload = b""

    url_box = box(b"iods" if layout == "iods" else b"schm", payload)
    if layout == "iods":
        track = box(b"trak", box(b"mdia", box(b"hdlr", bytes(8) + b"vide" + bytes(13))))
        data = box(b"ftyp", b"mp42" + bytes(4)) + box(b"moov", track + url_box) + box(b"mdat", bytes(20))
    else:
        entry = box(b"avc1", bytes(78) + (box(b"sinf", url_box) if layout == "sinf/schm" else url_box))
        description = box(b"stsd", bytes(4) + struct.pack(">I", 1) + entry)
        data = place_video(media=box(b"minf", box(b"stbl", description)))
    assert metadata.location_free_patches(data, "video/mp4") is None

    album = create_album(owner)
    media = upload(owner, album, "url-box.mp4", data).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    url = f"/api/shared/{share['id']}/media/{media}/view"
    start = data.index(private) if contents == "private-url" else 0
    for headers in ({}, {"Range": f"bytes={start}-{start + 9}"}):
        response = owner.get(url, headers=headers)
        assert response.status_code == 415
        assert private not in response.content


def test_shared_videos_reject_flac_metadata(owner: TestClient) -> None:
    private = b"GPS=+48.8584+002.2945/private-file"
    comment = struct.pack("<I", 0) + struct.pack("<I", 1) + struct.pack("<I", len(private)) + private
    streaminfo = b"\x00\x00\x00\x22" + bytes(34)
    flac = box(b"dfLa", bytes(4) + streaminfo + b"\x84" + len(comment).to_bytes(3, "big") + comment)
    entry = box(b"fLaC", bytes(28) + flac)
    description = box(b"stsd", bytes(4) + struct.pack(">I", 1) + entry)
    data = place_video(b"soun", box(b"minf", box(b"stbl", description)))
    assert metadata.location_free_patches(data, "video/mp4") is None

    album = create_album(owner)
    media = upload(owner, album, "flac.mp4", data).json()["id"]
    share = owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json()
    assert open_link(owner, share["link"]).status_code == 200
    url = f"/api/shared/{share['id']}/media/{media}/view"
    start = data.index(private)
    for headers in ({}, {"Range": f"bytes={start}-{start + 9}"}):
        response = owner.get(url, headers=headers)
        assert response.status_code == 415
        assert private not in response.content


def test_video_cleaning_blanks_metadata_nested_in_moof_traf() -> None:
    private = b"fragment-metadata-location" * 1024
    fragment = box(
        b"moof",
        box(b"traf", box(b"tfhd", bytes(16)) + box(b"udta", private)),
    )
    data = place_video() + fragment
    patches = metadata.location_free_patches(data, "video/mp4")
    assert patches is not None
    assert any(isinstance(replacement, int) and replacement >= len(private) for _, replacement in patches)
    assert all(isinstance(replacement, (bytes, int)) for _, replacement in patches)
    clean = b"".join(metadata.patched((data,), 0, patches))
    assert private not in clean
    assert b"traf" in clean
    assert b"tfhd" in clean
    for kind in (b"sbgp", b"sgpd"):
        unsafe_fragment = box(
            b"moof",
            box(b"traf", box(b"tfhd", bytes(16)) + box(kind, bytes(16))),
        )
        assert metadata.location_free_patches(place_video() + unsafe_fragment, "video/mp4") is None


def test_video_cleaning_bounds_patch_count() -> None:
    many_unknown_boxes = b"".join(box(b"loca", b"x" * 8) for _ in range(2100))
    assert metadata.location_free_patches(place_video() + many_unknown_boxes, "video/mp4") is None

    prefix = bytes(78)
    entries = b"".join(box(b"avc1", prefix + box(b"loca", b"x" * 8)) for _ in range(2100))
    nested = box(b"stsd", bytes(4) + struct.pack(">I", 2100) + entries)
    unsafe = place_video(media=box(b"minf", box(b"vmhd", bytes(12)) + box(b"stbl", nested)))
    assert metadata.location_free_patches(unsafe, "video/mp4") is None


def test_video_cleaning_refuses_ambiguous_sample_metadata() -> None:
    prefix = bytearray(78)
    prefix[42:50] = b"private!"
    entry = box(
        b"avc1",
        bytes(prefix) + box(b"avcC", b"codec") + box(b"udta", b"private") + box(b"colr", b"profprivate"),
    )
    sample_description = box(b"stsd", bytes(4) + struct.pack(">I", 1) + entry)
    sample_table = box(b"stbl", sample_description)
    minf = box(b"minf", box(b"vmhd", bytes(12)) + sample_table)
    data = place_video(media=minf)
    patches = metadata.location_free_patches(data, "video/mp4")
    assert patches is not None
    clean = b"".join(metadata.patched((data,), 0, patches))
    assert b"private" not in clean and b"avcC" in clean

    unknown_entry = box(b"loca", bytes(78))
    unsafe_description = box(b"stsd", bytes(4) + struct.pack(">I", 1) + unknown_entry)
    for kind in (b"sbgp", b"sgpd"):
        ambiguous = box(b"stbl", sample_description + box(kind, bytes(16)))
        unsafe_data = place_video(media=box(b"minf", box(b"vmhd", bytes(12)) + ambiguous))
        assert metadata.location_free_patches(unsafe_data, "video/mp4") is None
    unsafe_data = place_video(media=box(b"minf", box(b"vmhd", bytes(12)) + box(b"stbl", unsafe_description)))
    assert metadata.location_free_patches(unsafe_data, "video/mp4") is None


def test_video_cleaning_refuses_external_data_references() -> None:
    external_url = box(b"url ", bytes(4) + b"https://private.example/video")
    references = box(b"dref", bytes(4) + struct.pack(">I", 1) + external_url)
    media_info = box(b"minf", box(b"dinf", references))
    assert metadata.location_free_patches(place_video(media=media_info), "video/mp4") is None

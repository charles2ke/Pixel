"""Search, timeline, map, date corrections, trash, favourites, capacity and share links."""

from __future__ import annotations

import io
import json
import struct
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from pixel import images, metadata, store
from pixel.config import Settings
from tests.conftest import AUDIT_REPO, DATA_REPO, FRIEND, OWNER, SHARE, STRANGER, jpeg, make_client, sign_in
from tests.fake_github import FakeGitHub
from tests.test_api import create_album, exif, movie, photo, upload

Github = tuple[FakeGitHub, str]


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


@pytest.mark.parametrize(
    "changes",
    [
        {},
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
    full: Settings, owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixel import shares

    album = create_album(owner)
    media = upload(owner, album, "a.jpg", jpeg(), jpeg()).json()["id"]
    first, second = (owner.post(f"/api/albums/{album}/shares", json={"days": 1}).json() for _ in range(2))
    for share in (first, second):  # open and warm the cache, in the same server
        assert open_link(owner, share["link"]).status_code == 200
        assert owner.get(f"/api/shared/{share['id']}/media/{media}/thumb").status_code == 200

    assert owner.delete(f"/api/shares/{first['id']}").status_code == 200
    assert owner.get(f"/api/shared/{first['id']}/media/{media}/thumb").status_code == 404
    assert open_link(owner, first["link"]).status_code == 404
    assert owner.get(f"/api/shared/{second['id']}/media/{media}/thumb").status_code == 200
    states = {share["id"]: share["active"] for share in owner.get("/api/shares").json()["shares"]}
    assert states == {first["id"]: False, second["id"]: True}

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=1, seconds=1)

    monkeypatch.setattr(shares, "datetime", Later)
    assert owner.get(f"/api/shared/{second['id']}/media/{media}/thumb").status_code == 404
    assert open_link(owner, second["link"]).status_code == 404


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


def test_video_cleaning_refuses_damaged_files() -> None:
    data = place_video()
    assert metadata.location_free_patches(data, "video/mp4")
    assert metadata.location_free_patches(data + b"junk", "video/mp4") is None
    assert metadata.location_free_patches(data[:60], "video/mp4") is None
    assert metadata.location_free_patches(b"\x1a\x45\xdf\xa3 LOCATION", "video/webm") is None

"""End-to-end tests for what goes beyond single albums: search, timeline, map,
favourites, correcting dates, the trash, storage and expiring share links.

Screenshots continue the numbering of ``test_manage.py``.
"""

from __future__ import annotations

import io
import re
import struct
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from PIL import Image

pytest.importorskip("playwright")

from playwright.sync_api import Browser, Page, Route, expect  # noqa: E402

from pixel.app import create_app  # noqa: E402
from pixel.config import Settings  # noqa: E402
from tests.conftest import AUDIT, AUDIT_REPO, DATA_REPO, FRIEND, OWNER, SHARE  # noqa: E402
from tests.e2e.test_manage import (  # noqa: E402
    CSRF,
    DESKTOP,
    dated_photo,
    make_album,
    open_album,
    signed_in,
    tile_titles,
    upload_photo,
    wait_for_photo,
)
from tests.e2e.test_ui import IPHONE_UA, new_context, photo, shot  # noqa: E402
from tests.fake_github import FakeGitHub, ServerThread, build_app  # noqa: E402


@pytest.fixture
def stack() -> Iterator[tuple[FakeGitHub, str]]:
    """A server of its own for every test, because these views show the whole library."""
    state = FakeGitHub()
    state.add_user(OWNER, "charles2ke")
    state.add_user(FRIEND, "friend")
    state.add_user(AUDIT, "pixel-audit-bot")
    state.add_user(SHARE, "pixel-share-bot")
    roles = {"charles2ke": "admin", "friend": "read", "pixel-share-bot": "read"}
    state.add_repo(DATA_REPO, private=True, roles=roles)
    state.add_repo(AUDIT_REPO, private=True, roles={"charles2ke": "admin", "pixel-audit-bot": "write"})
    with ServerThread(build_app(state)) as github:
        settings = Settings(
            repo=DATA_REPO,
            api_url=github.url,
            raw_url=github.url + "/raw",
            audit_repo=AUDIT_REPO,
            audit_token=AUDIT,
            audit_flush_seconds=1,
            share_token=SHARE,
            map_enabled=True,
        )
        with ServerThread(create_app(settings)) as pixel:
            yield state, pixel.url


def placed_photo(seed: int, latitude: float, longitude: float) -> bytes:
    """``photo(seed)`` with EXIF saying where it was taken."""

    def degrees(value: float) -> tuple[float, float, float]:
        minutes = abs(value) % 1 * 60
        return float(int(abs(value))), float(int(minutes)), round(minutes % 1 * 60, 2)

    exif = Image.Exif()
    gps = exif.get_ifd(0x8825)
    gps[1], gps[2] = "N" if latitude >= 0 else "S", degrees(latitude)
    gps[3], gps[4] = "E" if longitude >= 0 else "W", degrees(longitude)
    buffer = io.BytesIO()
    Image.open(io.BytesIO(photo(seed))).save(buffer, "JPEG", quality=88, exif=exif.tobytes())
    return buffer.getvalue()


def audited(page: Page) -> list[str]:
    """The events in the visitor log, newest first."""
    return [entry["event"] for entry in page.request.get("/api/audit").json()["events"]]


def test_search_and_timeline_span_albums(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    page.evaluate(
        "() => Object.defineProperty(URLSearchParams.prototype, 'size', { configurable: true, value: undefined })"
    )
    summer = make_album(page, "Summer")
    winter = make_album(page, "Winter")
    upload_photo(page, summer, "beach.jpg", dated_photo(0, "2024:07:14 12:00:00"), 0)
    upload_photo(page, summer, "harbour.jpg", dated_photo(1, "2024:07:20 09:30:00"), 1)
    upload_photo(page, winter, "ski-lift.jpg", dated_photo(2, "2025:01:05 10:00:00"), 2)

    page.goto("/#/")
    page.locator("#timeline-link").click()
    expect(page.locator("section[data-month] h2")).to_have_text(["January 2025", "July 2024"])
    assert tile_titles(page) == ["ski-lift · Winter", "harbour · Summer", "beach · Summer"]
    shot(page, "33-timeline")

    page.goto("/#/")
    page.locator("#search-link").click()
    page.locator("#search-submit").click()
    expect(page.locator("#toast")).to_have_text("Type something to look for, or choose dates.")
    page.locator("#search-text").fill("summer BEACH")
    page.locator("#search-submit").click()
    expect(page.locator("#search-summary")).to_have_text("1 photo or video, newest first.")
    assert tile_titles(page) == ["beach · Summer"]

    # The words and dates are in the address, so a search can be reloaded.
    page.locator("#search-text").fill("")
    page.locator("#search-from").fill("2024-07-15")
    page.locator("#search-to").fill("2025-01-31")
    page.locator("#search-submit").click()
    expect(page.locator("#search-summary")).to_have_text("2 photos and videos, newest first.")
    page.reload()
    expect(page.locator("#search-summary")).to_have_text("2 photos and videos, newest first.")
    assert tile_titles(page) == ["ski-lift · Winter", "harbour · Summer"]
    shot(page, "34-search")

    page.locator(".tile").first.click()
    expect(page).to_have_url(re.compile(rf"#/album/{winter}/"))
    expect(page.locator("#lightbox-caption")).to_contain_text("ski-lift")
    page.locator("#lightbox-close").click()

    page.goto("/#/search?q=nothing-like-this")
    expect(page.locator("#search-summary")).to_have_text("Nothing found.")
    context.close()

    # Without access to the repository none of it answers.
    visitor = new_context(browser, base, viewport=DESKTOP)
    page = visitor.new_page()
    for path in ("timeline", "search?q=beach", "map"):
        page.goto(f"/#/{path}")
        expect(page.get_by_role("heading", name="This album is private")).to_be_visible()
        assert page.request.get(f"/api/{path}").status == 401
    visitor.close()


def test_map_gathers_photos_by_place(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    problems: list[str] = []
    page.on("console", lambda message: message.type == "error" and problems.append(message.text))
    album = make_album(page, "Travels", photos=1)
    page.goto("/#/map")
    expect(page.locator(".empty")).to_contain_text("Nothing on the map yet")

    places = {
        "eiffel": (48.8584, 2.2945),
        "louvre": (48.8606, 2.3376),
        "nairobi": (-1.2921, 36.8219),
        "new-york": (40.6892, -74.0445),
    }
    for seed, (name, place) in enumerate(places.items()):
        upload_photo(page, album, f"{name}.jpg", placed_photo(seed, *place), seed)
    page.reload()
    markers = page.locator(".marker")
    expect(markers).to_have_count(3)
    expect(page.locator("#map-summary")).to_have_text("4 photos and videos on this part of the map.")
    page.wait_for_load_state("networkidle")
    shot(page, "35-map")

    # Zooming in on the two photos in Paris separates them.
    page.get_by_role("button", name="Zoom in on 2 photos and videos").click()
    expect(markers).to_have_count(2)
    expect(page.locator("#map-summary")).to_have_text(
        "2 photos and videos on this part of the map (4 in all)."
    )
    assert sorted(tile_titles(page)) == ["eiffel · Travels", "louvre · Travels"]
    box = page.locator("#map").bounding_box()
    assert box
    page.mouse.move(box["x"] + 200, box["y"] + 200)
    page.mouse.down()
    page.mouse.move(box["x"] + 900, box["y"] + 200, steps=4)
    page.mouse.up()
    expect(markers).to_have_count(0)
    page.locator("#map-all").click()
    expect(markers).to_have_count(3)
    map = page.locator("#map")
    assert map.get_attribute("tabindex") == "0"
    assert map.get_attribute("aria-label") == "Map of photos and videos"
    assert map.get_attribute("aria-describedby") == "map-instructions"
    expect(page.locator("#map-instructions")).to_have_text(
        "Tab to focus the map, then use arrow keys to pan."
    )
    page.get_by_role("link", name="‹ Albums").focus()
    page.keyboard.press("Tab")
    expect(map).to_be_focused()
    assert map.evaluate("(node) => node.matches(':focus-visible')")
    assert map.evaluate("(node) => getComputedStyle(node).outlineStyle") == "solid"
    for key in ("ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"):
        previous = map.get_attribute("viewBox")
        page.keyboard.press(key)
        assert map.get_attribute("viewBox") != previous
    for key, axis, at_start in (
        ("ArrowLeft", 0, True),
        ("ArrowUp", 1, True),
        ("ArrowRight", 0, False),
        ("ArrowDown", 1, False),
    ):
        for _ in range(50):
            view = tuple(float(value) for value in (map.get_attribute("viewBox") or "").split())
            limit = 360 if axis == 0 else 180
            at_edge = view[axis] < 1e-6 if at_start else view[axis] + view[axis + 2] > limit - 1e-6
            if at_edge:
                break
            page.keyboard.press(key)
        assert at_edge
        previous = map.get_attribute("viewBox")
        page.keyboard.press(key)
        assert map.get_attribute("viewBox") == previous
    assert not problems
    context.close()


def test_dates_are_corrected_for_one_photo_and_a_selection(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    state, base = stack
    context, page = signed_in(browser, base)
    album = make_album(page, "Trip")
    for seed, (name, taken) in enumerate(
        [("one", "2024:05:01 10:00:00"), ("two", "2024:05:02 10:00:00"), ("three", "2024:05:03 10:00:00")]
    ):
        upload_photo(page, album, f"{name}.jpg", dated_photo(seed, taken), seed)
    originals = {path: data for path, data in state.files(DATA_REPO).items() if path.startswith("media/")}
    open_album(page, album, 3)
    assert tile_titles(page) == ["one", "two", "three"]

    page.locator(".tile").first.click()
    wait_for_photo(page)
    page.locator("#lightbox-info-toggle").click()
    page.locator("#info-dates").click()
    expect(page.locator("#dates-taken")).to_have_value("2024-05-01T10:00")
    page.locator("#dates-taken").fill("2024-06-01T18:30")
    shot(page, "36-fix-date")
    page.locator("#dates-submit").click()
    expect(page.locator("#toast")).to_have_text("Corrected 1 photo or video")
    expect(page.locator("#lightbox-info")).to_contain_text("(corrected)")
    page.locator("#lightbox-close").click()
    assert tile_titles(page) == ["two", "three", "one"]

    page.locator("#select-button").click()
    page.locator(".tile").nth(0).click()
    page.locator(".tile").nth(1).click()
    page.locator("#selection-dates").click()
    page.locator("#dates-mode").select_option("shift")
    page.locator("#dates-days").fill("60")

    def lose_answer(route: Route) -> None:
        route.fetch()  # the server applies the correction, but the browser never hears of it
        route.abort()

    page.route("**/api/media/dates", lose_answer, times=1)
    page.locator("#dates-submit").click()
    expect(page.locator("#dates-error")).to_be_visible()
    page.locator("#dates-submit").click()
    expect(page.locator("#toast")).to_have_text("Corrected 2 photos and videos")
    expect(page.locator(".tile").first).to_have_attribute("title", "one")
    page.goto("/#/timeline")
    expect(page.locator("section[data-month] h2")).to_have_text(["July 2024", "June 2024"])

    open_album(page, album, 3)
    page.locator("#select-button").click()
    page.locator("#select-all").click()
    page.locator("#selection-dates").click()
    page.locator("#dates-mode").select_option("reset")
    page.locator("#dates-submit").click()
    expect(page.locator("#toast")).to_have_text("Corrected 3 photos and videos")
    expect(page.locator(".tile").first).to_have_attribute("title", "one")
    files = state.files(DATA_REPO)
    assert originals and all(files.get(path) == data for path, data in originals.items())
    context.close()


def test_timeline_months_stay_descending_across_pages(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    _, base = stack
    context, page = signed_in(browser, base, timezone_id="America/Los_Angeles")
    video = {
        "id": "video",
        "title": "video",
        "album": "album",
        "album_title": "Test",
        "kind": "video",
        "taken_at": "2024-08-01T01:00:00Z",
        "has_thumb": False,
    }
    photo_item = {
        "id": "photo",
        "title": "camera",
        "album": "album",
        "album_title": "Test",
        "kind": "photo",
        "taken_at": "2024-08-01T00:00:00",
        "has_thumb": False,
    }

    def timeline_page(route: Route) -> None:
        request = route.request
        item, next_page = (video, 1) if "start=1" not in request.url else (photo_item, None)
        route.fulfill(json={"items": [item], "total": 2, "next": next_page})

    page.route("**/api/timeline*", timeline_page)
    page.goto("/#/timeline")
    expect(page.locator("section[data-month] h2")).to_have_text(["July 2024"])
    page.locator("#timeline-more").click()
    expect(page.locator("section[data-month] h2")).to_have_text(["August 2024", "July 2024"])
    context.close()


def test_setting_a_video_date_starts_from_the_time_shown(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    """Videos store UTC; the field must hold the viewer's local time, as the page shows it."""
    _, base = stack
    context, page = signed_in(browser, base, timezone_id="Europe/Paris")
    album = make_album(page, "Clips")
    recorded = int(
        (datetime(2024, 7, 14, 16, 32, tzinfo=UTC) - datetime(1904, 1, 1, tzinfo=UTC)).total_seconds()
    )
    header = struct.pack(">I4sIII", 108, b"mvhd", 0, recorded, recorded) + bytes(88)
    data = struct.pack(">I4s4sI", 16, b"ftyp", b"mp42", 0) + struct.pack(">I4s", 116, b"moov") + header
    upload = page.request.post(
        f"/api/albums/{album}/media",
        multipart={"file": {"name": "clip.mp4", "mimeType": "video/mp4", "buffer": data}},
        headers=CSRF,
    )
    assert upload.json()["taken_at"] == "2024-07-14T16:32:00Z"
    open_album(page, album, 1)
    page.locator("#select-button").click()
    page.locator(".tile").click()
    page.locator("#selection-dates").click()
    expect(page.locator("#dates-summary")).to_contain_text("6:32")
    expect(page.locator("#dates-taken")).to_have_value("2024-07-14T18:32")
    page.locator("#dates-taken").fill("2023-07-14T18:32")
    page.locator("#dates-submit").click()
    expect(page.locator("#toast")).to_have_text("Corrected 1 photo or video")
    items = page.request.get(f"/api/albums/{album}").json()["items"]
    assert items[0]["taken_at"].startswith("2023-07-14T18:32") and not items[0]["taken_at"].endswith("Z")
    context.close()


def test_favourites_trash_and_storage(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    album = make_album(page, "Garden", photos=3)
    ids = open_album(page, album, 3)

    page.locator(".tile").first.click()
    heart = page.locator("#lightbox-favourite")
    expect(heart).to_be_enabled()
    heart.click()
    expect(heart).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("ArrowRight")
    expect(heart).to_have_attribute("aria-pressed", "false")
    page.goto("/#/favourites")
    expect(page.locator(".tile")).to_have_count(1)
    assert page.locator(".tile").get_attribute("data-id") == ids[0]
    shot(page, "37-favourites")

    open_album(page, album, 3)
    page.locator("#select-button").click()
    page.locator("#select-all").click()
    prompts: list[str] = []
    page.once("dialog", lambda dialog: (prompts.append(dialog.message), dialog.accept()))
    page.locator("#selection-delete").click()
    expect(page.locator("#toast")).to_have_text("Moved 3 photos and videos to the trash")
    assert "restore from the trash for 30 days" in prompts[0]

    page.goto("/#/favourites")
    expect(page.locator(".tile")).to_have_count(0)
    page.goto("/#/trash")
    rows = page.locator(".row")
    expect(rows).to_have_count(3)
    page.wait_for_load_state("networkidle")
    shot(page, "38-trash")
    page.get_by_role("button", name="Restore garden-0").click()
    expect(page.locator("#toast")).to_have_text("Restored 1 photo or video")
    expect(rows).to_have_count(2)
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Delete garden-1 permanently").click()
    expect(page.locator("#toast")).to_have_text("Permanently deleted 1 photo or video")
    expect(rows).to_have_count(1)
    assert open_album(page, album, 1) == [ids[0]]
    page.locator(".tile").first.click()
    heart = page.locator("#lightbox-favourite")
    expect(heart).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("Escape")

    page.goto("/#/storage")
    expect(page.locator("#storage-level")).to_contain_text("GitHub recommends")
    expect(page.get_by_role("link", name="Garden", exact=True)).to_be_visible()
    shot(page, "39-storage")
    assert {"trash_media", "restore_media", "purge_media"} <= set(audited(page))
    context.close()

    # A viewer cannot change anything, so none of this is offered.
    context, page = signed_in(browser, base, FRIEND)
    expect(page.locator("#timeline-link")).to_be_visible()
    for link in ("favourites", "trash", "storage", "shares"):
        expect(page.locator(f"#{link}-link")).to_have_count(0)
    context.close()


def test_share_link_opens_without_github_until_revoked(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
    album = make_album(page, "Wedding", photos=3)
    make_album(page, "Private")
    open_album(page, album, 3)
    page.locator("#album-menu summary").click()
    page.get_by_role("button", name="🌐 Share outside GitHub").click()
    page.locator("#share-days").select_option("30")
    page.locator("#share-submit").click()
    expect(page.locator("#share-link")).to_be_visible()
    link = page.locator("#share-link").input_value()
    assert link.startswith(f"{base}/#/shared/")
    page.locator("#share-copy").click()
    expect(page.locator("#share-copy")).to_have_text("Copied")
    assert page.evaluate("() => navigator.clipboard.readText()") == link
    shot(page, "40-share-link")
    page.locator("#share-dialog [data-close]").click()

    phone = new_context(
        browser, base, viewport={"width": 390, "height": 844}, is_mobile=True, user_agent=IPHONE_UA
    )
    guest = phone.new_page()
    addresses: list[str] = []
    guest.on("request", lambda request: addresses.append(request.url))
    guest.goto(link)
    expect(guest.get_by_role("heading", name="Wedding")).to_be_visible()
    expect(guest.locator(".tile")).to_have_count(3)
    for control in ("#select-button", "#album-menu", "#upload-input"):
        expect(guest.locator(control)).to_have_count(0)
    guest.wait_for_load_state("networkidle")
    assert not [url for url in addresses if "/api/session" in url]
    shot(guest, "41-shared-album")
    guest.locator(".tile").first.click()
    wait_for_photo(guest)
    for control in ("download", "delete", "share", "info-toggle", "favourite"):
        expect(guest.locator(f"#lightbox-{control}")).to_be_hidden()
    guest.keyboard.press("i")
    expect(guest.locator("#lightbox-info")).to_be_hidden()
    shot(guest, "42-shared-photo")
    guest.go_back()
    expect(guest.locator("#lightbox")).to_be_hidden()
    expect(guest.get_by_role("heading", name="Wedding")).to_be_visible()

    shared_id = link.split("#/shared/", 1)[1].split("/", 1)[0]
    media_id = guest.locator(".tile").first.get_attribute("data-id")
    assert media_id
    guest.evaluate("(hash) => { location.hash = hash; }", f"#/shared/{shared_id}/invalid/{media_id}")
    expect(guest.get_by_role("heading", name="This link does not work")).to_be_visible()
    expect(guest.locator("#lightbox")).to_be_hidden()

    # The secret stays out of request addresses, and the link opens nothing else.
    secret = link.rsplit("/", 1)[1]
    assert not [url for url in addresses if secret in url.split("#")[0]]
    assert guest.request.get(f"/api/albums/{album}").status == 401
    assert guest.request.get("/api/timeline").status == 401

    guest.goto(link)
    expect(guest.get_by_role("heading", name="Wedding")).to_be_visible()

    page.goto("/#/shares")
    expect(page.locator(".row")).to_contain_text("Wedding")
    shot(page, "43-share-links")
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Revoke").click()
    expect(page.locator(".row")).to_contain_text("revoked")
    guest.reload()
    expect(guest.get_by_role("heading", name="This link does not work")).to_be_visible()
    shot(guest, "44-revoked-link")
    phone.close()

    assert {"create_share", "open_share", "view_shared_media", "revoke_share", "share_denied"} <= set(
        audited(page)
    )
    context.close()


@pytest.mark.parametrize("photo_link", [False, True])
def test_shared_route_survives_session_failure_and_navigation_retries(
    stack: tuple[FakeGitHub, str], browser: Browser, photo_link: bool
) -> None:
    _, base = stack
    context = new_context(browser, base)
    page = context.new_page()
    session_requests: list[str] = []
    page.on(
        "request",
        lambda request: session_requests.append(request.url) if "/api/session" in request.url else None,
    )
    page.route(
        "**/api/session*", lambda route: route.fulfill(status=503, json={"detail": "session failed"}), times=1
    )

    def open_share(route: Route) -> None:
        assert route.request.post_data_json == {"secret": "secret"}
        route.fulfill(
            json={
                "title": "Shared album",
                "expires_at": "2030-01-01T00:00:00Z",
                "items": [{"id": "photo", "title": "Shared photo", "kind": "photo"}],
            }
        )

    page.route("**/api/shared/link/open", open_share)
    link = "/#/shared/link/secret" + ("/photo" if photo_link else "")
    page.goto(link)
    expect(page.get_by_role("heading", name="Shared album")).to_be_visible()
    if photo_link:
        expect(page.locator("#lightbox")).to_be_visible()
        expect(page.locator("#lightbox-share")).to_be_hidden()
    page.wait_for_load_state("networkidle")
    assert session_requests == []

    page.evaluate("() => { location.hash = '#/'; }")
    expect(page.get_by_role("heading", name="Pixel is unavailable")).to_be_visible()
    assert len(session_requests) == 1
    page.evaluate("(hash) => { location.hash = hash; }", link.split("#", 1)[1])
    expect(page.get_by_role("heading", name="Shared album")).to_be_visible()
    assert len(session_requests) == 1
    page.evaluate("() => { location.hash = '#/'; }")
    expect(page.get_by_role("heading", name="This album is private")).to_be_visible()
    expect(page.locator("#repo-badge")).to_be_visible()
    assert len(session_requests) == 2
    context.close()


def test_delayed_session_does_not_block_or_replace_shared_route(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    _, base = stack
    context = new_context(browser, base)
    page = context.new_page()
    page.add_init_script("""(() => {
      const originalFetch = window.fetch;
      let first = true;
      window.sessionCalls = 0;
      window.fetch = (...args) => {
        if (args[0].startsWith('/api/session')) {
          window.sessionCalls += 1;
          if (!first) return originalFetch(...args);
          first = false;
          return new Promise((resolve) => {
            window.failSession = () => resolve(new Response(JSON.stringify({detail: 'session failed'}), {
              status: 503, headers: {'Content-Type': 'application/json'}
            }));
          });
        }
        return originalFetch(...args);
      };
    })();""")
    page.route(
        "**/api/shared/link/open",
        lambda route: route.fulfill(
            json={
                "title": "Shared album",
                "expires_at": "2030-01-01T00:00:00Z",
                "items": [{"id": "photo", "title": "Shared photo", "kind": "photo"}],
            }
        ),
    )
    page.goto("/#/shared/link/secret")
    expect(page.get_by_role("heading", name="Shared album")).to_be_visible()
    expect(page.locator(".tile")).to_have_count(1)
    assert page.evaluate("() => window.sessionCalls") == 0
    page.evaluate("() => { location.hash = '#/'; }")
    page.wait_for_function("() => routedHash === '#/' && state.view === null && window.sessionCalls === 1")
    expect(page.locator(".tile")).to_have_count(0)
    page.evaluate("() => { location.hash = '#/shared/link/secret'; }")
    expect(page.get_by_role("heading", name="Shared album")).to_be_visible()
    page.evaluate("() => window.failSession()")
    page.wait_for_function("() => sessionLoading === null")
    expect(page.get_by_role("heading", name="Shared album")).to_be_visible()
    page.evaluate("() => { location.hash = '#/'; }")
    expect(page.get_by_role("heading", name="This album is private")).to_be_visible()
    assert page.evaluate("() => window.sessionCalls") == 2
    context.close()


def test_repository_boot_session_failure_can_be_retried(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    _, base = stack
    context = new_context(browser, base)
    page = context.new_page()
    page.route(
        "**/api/session*", lambda route: route.fulfill(status=401, json={"detail": "session failed"}), times=1
    )
    page.route(
        "**/api/shared/link/open",
        lambda route: route.fulfill(
            json={
                "title": "Shared album",
                "expires_at": "2030-01-01T00:00:00Z",
                "items": [],
            }
        ),
    )
    page.goto("/#/")
    expect(page.get_by_role("heading", name="Pixel is unavailable")).to_be_visible()
    page.evaluate("() => { location.hash = '#/shared/link/secret'; }")
    expect(page.get_by_role("heading", name="Shared album")).to_be_visible()
    page.evaluate("() => { location.hash = '#/'; }")
    expect(page.get_by_role("heading", name="This album is private")).to_be_visible()
    context.close()


def test_heic_photos_show_a_jpeg_preview(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    pillow_heif = pytest.importorskip("pillow_heif")
    _, base = stack
    context, page = signed_in(browser, base)
    album = make_album(page, "iPhone")
    buffer = io.BytesIO()
    pillow_heif.from_pillow(Image.open(io.BytesIO(photo(1)))).save(buffer, quality=60)
    upload = page.request.post(
        f"/api/albums/{album}/media",
        multipart={"file": {"name": "live.heic", "mimeType": "image/heic", "buffer": buffer.getvalue()}},
        headers=CSRF,
    )
    assert upload.status == 201, upload.text()
    open_album(page, album, 1)
    expect(page.locator(".tile img")).to_be_visible()
    page.locator(".tile").click()
    wait_for_photo(page)
    expect(page.locator("#lightbox-stage img")).to_have_attribute("src", re.compile(r"/preview$"))
    assert page.locator("#lightbox-stage img").evaluate("(image) => image.naturalWidth") == 1200
    shot(page, "45-heic-preview")
    context.close()

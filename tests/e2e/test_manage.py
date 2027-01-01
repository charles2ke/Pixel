"""End-to-end tests for organising an album: editing, captions, covers, links
to a photo, selecting, moving, ZIP downloads, slideshows, pasted and retried
uploads, filtering the visitor log, sorting by when photos were taken,
memories, zooming, sharing links and files the album already holds.

Screenshots continue the numbering of ``test_ui.py``.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

pytest.importorskip("playwright")

from playwright.sync_api import Browser, BrowserContext, Locator, Page, Route, expect  # noqa: E402

from pixel.app import create_app  # noqa: E402
from pixel.config import Settings  # noqa: E402
from tests.conftest import AUDIT, AUDIT_REPO, DATA_REPO, FRIEND, OWNER  # noqa: E402
from tests.e2e.test_ui import IPHONE_UA, new_context, photo, shot, sign_in  # noqa: E402
from tests.fake_github import FakeGitHub, ServerThread, build_app  # noqa: E402

DESKTOP = {"width": 1280, "height": 860}
CSRF = {"X-Pixel": "1"}

PASTE_SCREENSHOT = """async () => {
  const canvas = document.createElement('canvas');
  canvas.width = 640; canvas.height = 400;
  const ctx = canvas.getContext('2d');
  ctx.fillStyle = '#4b7bec'; ctx.fillRect(0, 0, 640, 400);
  ctx.fillStyle = '#fff'; ctx.font = 'bold 64px sans-serif'; ctx.fillText('Pasted', 200, 220);
  const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/png'));
  const data = new DataTransfer();
  data.items.add(new File([blob], 'image.png', { type: 'image/png' }));
  // false when Pixel took the paste (it calls preventDefault)
  return document.dispatchEvent(new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }));
}"""


@pytest.fixture(scope="module")
def stack() -> Iterator[tuple[FakeGitHub, str]]:
    state = FakeGitHub()
    state.add_user(OWNER, "charles2ke")
    state.add_user(FRIEND, "friend")
    state.add_user(AUDIT, "pixel-audit-bot")
    state.add_repo(DATA_REPO, private=True, roles={"charles2ke": "admin", "friend": "read"})
    state.add_repo(AUDIT_REPO, private=True, roles={"charles2ke": "admin", "pixel-audit-bot": "write"})
    with ServerThread(build_app(state)) as github:
        settings = Settings(
            repo=DATA_REPO,
            api_url=github.url,
            raw_url=github.url + "/raw",
            audit_repo=AUDIT_REPO,
            audit_token=AUDIT,
            audit_flush_seconds=1,
        )
        with ServerThread(create_app(settings)) as pixel:
            yield state, pixel.url


def thumbnail(seed: int) -> bytes:
    image = Image.open(io.BytesIO(photo(seed)))
    image.thumbnail((480, 480))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=80)
    return buffer.getvalue()


def signed_in(
    browser: Browser, base: str, token: str = OWNER, **kwargs: object
) -> tuple[BrowserContext, Page]:
    context = new_context(browser, base, **{"viewport": DESKTOP, **kwargs})
    page = context.new_page()
    page.goto("/")
    sign_in(page, token)
    expect(page.locator("#user-chip")).to_be_visible()
    return context, page


def upload_photo(page: Page, album: str, name: str, data: bytes, seed: int) -> None:
    """Upload a JPEG through the API, with the thumbnail of ``photo(seed)``."""
    upload = page.request.post(
        f"/api/albums/{album}/media",
        multipart={
            "file": {"name": name, "mimeType": "image/jpeg", "buffer": data},
            "thumb": {"name": "thumb.jpg", "mimeType": "image/jpeg", "buffer": thumbnail(seed)},
        },
        headers=CSRF,
    )
    assert upload.status == 201, upload.text()


def make_album(page: Page, title: str, photos: int = 0) -> str:
    """Create an album holding ``photos`` JPEGs through the API; returns its id."""
    response = page.request.post("/api/albums", data={"title": title}, headers=CSRF)
    assert response.status == 201, response.text()
    album = response.json()["id"]
    stem = title.lower().replace(" ", "-")
    for seed in range(photos):
        upload_photo(page, album, f"{stem}-{seed}.jpg", photo(seed), seed)
    return album


def dated_photo(seed: int, taken: str, offset: str | None = None) -> bytes:
    """``photo(seed)`` with EXIF saying when it was taken, as a camera writes it."""
    exif = Image.Exif()
    camera = exif.get_ifd(0x8769)
    camera[0x9003] = taken  # DateTimeOriginal
    if offset:
        camera[0x9011] = offset  # OffsetTimeOriginal
    buffer = io.BytesIO()
    Image.open(io.BytesIO(photo(seed))).save(buffer, "JPEG", quality=88, exif=exif.tobytes())
    return buffer.getvalue()


def tile_titles(page: Page) -> list[str]:
    return page.locator(".tile").evaluate_all("(tiles) => tiles.map((tile) => tile.title)")


def photo_point(image: Locator, x: float, y: float) -> list[float]:
    """The spot of the photo under the page point x, y, as fractions of its width and height."""
    return image.evaluate(
        "(image, [x, y]) => { const box = image.getBoundingClientRect();"
        " return [(x - box.left) / box.width, (y - box.top) / box.height]; }",
        [x, y],
    )


def touchscreen(page: Page) -> Callable[..., None]:
    """Multi-touch through the DevTools protocol: ``send("touchStart", (x, y), (x, y))``."""
    session = page.context.new_cdp_session(page)

    def send(kind: str, *points: tuple[float, float]) -> None:
        touches = [{"x": x, "y": y, "id": finger} for finger, (x, y) in enumerate(points)]
        session.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": touches})

    return send


def open_album(page: Page, album: str, count: int) -> list[str]:
    """Show an album; returns the ids of its photos and videos in order."""
    page.goto(f"/#/album/{album}")
    tiles = page.locator(".tile")
    expect(tiles).to_have_count(count)
    return [tiles.nth(i).get_attribute("data-id") or "" for i in range(count)]


def wait_for_photo(page: Page) -> None:
    image = page.locator("#lightbox-stage img")
    expect(image).to_have_js_property("complete", True)
    expect(image).not_to_have_js_property("naturalWidth", 0)


def zip_names(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert all(archive.read(name)[:3] == b"\xff\xd8\xff" for name in names)
        return sorted(names)


def test_owner_edits_album_and_photo_details(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    album = make_album(page, "Road trip", photos=3)
    first, second, third = open_album(page, album, 3)
    expect(page.get_by_text("3 items", exact=True)).to_be_visible()

    page.locator("#album-menu summary").click()
    page.get_by_role("button", name="✎ Edit album").click()
    expect(page.get_by_role("heading", name="Edit album")).to_be_visible()
    expect(page.get_by_label("Title")).to_have_value("Road trip")
    page.get_by_label("Title").fill("Road trip 2026")
    page.get_by_label("Description").fill("Coast to coast")
    page.get_by_role("button", name="Save").click()
    expect(page.locator("#toast")).to_have_text("Album saved")
    expect(page.get_by_role("heading", name="Road trip 2026", level=1)).to_be_visible()
    expect(page.locator("#view")).to_contain_text("Coast to coast")

    # Opening a photo gives it its own link.
    page.locator(".tile").first.click()
    expect(page).to_have_url(re.compile(rf"#/album/{album}/{first}$"))
    page.keyboard.press("i")
    panel = page.locator("#lightbox-info")
    expect(panel).to_be_visible()
    expect(page.locator("#lightbox-info-toggle")).to_have_attribute("aria-expanded", "true")
    expect(panel).to_contain_text("road-trip-0.jpg")
    expect(panel).to_contain_text("@charles2ke")
    page.locator("#info-edit").click()
    page.locator("#info-title-input").fill("Golden hour")
    page.locator("#info-description-input").fill("First night\nby the sea")
    page.locator("#info-save").click()
    expect(page.locator("#toast")).to_have_text("Saved")
    expect(page.locator("#info-heading")).to_have_text("Golden hour")
    expect(page.locator("#lightbox-description")).to_have_js_property("innerText", "First night\nby the sea")
    expect(page.locator("#lightbox-caption")).to_contain_text("Golden hour")
    expect(page.locator(f'.tile[data-id="{first}"]')).to_have_attribute("title", "Golden hour")

    # The first upload is the cover; make the second photo the cover instead.
    expect(page.locator("#info-cover")).to_be_disabled()
    page.keyboard.press("ArrowRight")
    expect(page).to_have_url(re.compile(rf"#/album/{album}/{second}$"))
    expect(page.locator("#info-cover")).to_have_text("☆ Set as album cover")
    page.locator("#info-cover").click()
    expect(page.locator("#toast")).to_have_text("Album cover updated")
    expect(page.locator("#info-cover")).to_have_text("★ Album cover")
    expect(page.locator("#info-cover")).to_be_disabled()
    page.keyboard.press("ArrowLeft")
    wait_for_photo(page)
    shot(page, "15-photo-details-and-caption")

    # The link survives a reload; closing returns to the album.
    page.reload()
    expect(page.locator("#lightbox")).to_be_visible()
    expect(page.locator("#lightbox-caption")).to_contain_text("Golden hour")
    expect(page.locator("#lightbox-description")).to_have_js_property("innerText", "First night\nby the sea")
    page.keyboard.press("Escape")
    expect(page.locator("#lightbox")).to_be_hidden()
    expect(page).to_have_url(re.compile(rf"#/album/{album}$"))

    # Back closes the viewer and forward opens it again.
    page.locator(f'.tile[data-id="{third}"]').click()
    expect(page).to_have_url(re.compile(rf"#/album/{album}/{third}$"))
    page.go_back()
    expect(page.locator("#lightbox")).to_be_hidden()
    expect(page).to_have_url(re.compile(rf"#/album/{album}$"))
    page.go_forward()
    expect(page.locator("#lightbox")).to_be_visible()
    expect(page.locator("#lightbox-caption")).to_contain_text("3/3")
    page.keyboard.press("Escape")
    expect(page.locator("#lightbox")).to_be_hidden()

    # A link to a photo that is gone says so.
    page.goto(f"/#/album/{album}/01J00000000000000000000000")
    expect(page.locator("#toast")).to_have_text("That photo or video is no longer in this album.")
    expect(page.locator("#lightbox")).to_be_hidden()
    expect(page).to_have_url(re.compile(rf"#/album/{album}$"))

    page.get_by_role("link", name="‹ Albums").click()
    card = page.locator(".album-card", has_text="Road trip 2026")
    expect(card).to_contain_text("3 items")
    expect(card).to_contain_text("Coast to coast")
    expect(card.locator(".album-cover img")).to_have_attribute("src", f"/api/media/{second}/thumb")
    shot(page, "16-albums-with-counts")
    context.close()


def test_owner_selects_downloads_moves_and_deletes(
    stack: tuple[FakeGitHub, str], browser: Browser, tmp_path: Path
) -> None:
    state, base = stack
    context, page = signed_in(browser, base)
    keepers = make_album(page, "Keepers")
    inbox = make_album(page, "Inbox", photos=7)
    ids = open_album(page, inbox, 7)
    tiles = page.locator(".tile")
    titles = [tiles.nth(i).get_attribute("title") for i in range(7)]

    page.locator("#select-button").click()
    expect(page.locator("#selection-bar")).to_be_visible()
    expect(page.locator("#selection-count")).to_have_text("None selected")
    expect(page.locator("#selection-move")).to_be_disabled()
    tiles.nth(0).click()
    tiles.nth(2).click(modifiers=["Shift"])
    expect(page.locator("#selection-count")).to_have_text("3 selected")
    expect(page.locator(".tile.selected")).to_have_count(3)
    expect(page.locator("#lightbox")).to_be_hidden()
    shot(page, "17-select-photos")

    with page.expect_download() as selection:
        page.locator("#selection-download").click()
    expect(page.locator("#toast")).to_have_text("Downloading 3 photos and videos as a ZIP file…")
    assert selection.value.suggested_filename == "Inbox.zip"
    selection.value.save_as(tmp_path / "selection.zip")
    assert zip_names(tmp_path / "selection.zip") == sorted(f"{title}.jpg" for title in titles[:3])

    page.locator("#selection-move").click()
    expect(page.locator("#move-dialog")).to_be_visible()
    expect(page.locator("#move-summary")).to_have_text("Move 3 photos and videos out of “Inbox”.")
    page.locator("#move-target").select_option(label="Keepers")
    shot(page, "18-move-to-another-album")
    page.locator("#move-submit").click()
    expect(page.locator("#move-dialog")).to_be_hidden()
    expect(page.locator("#toast")).to_have_text("Moved 3 photos and videos to “Keepers”")
    expect(tiles).to_have_count(4)
    expect(page.locator("#selection-bar")).to_be_hidden()
    expect(page.locator("#select-button")).to_have_text("Select")

    # One photo can be moved from the viewer's details panel too.
    tiles.first.click()
    expect(page).to_have_url(re.compile(rf"#/album/{inbox}/{ids[3]}$"))
    page.locator("#lightbox-info-toggle").click()
    page.locator("#info-move").click()
    expect(page.locator("#move-summary")).to_have_text("Move 1 photo or video out of “Inbox”.")
    page.locator("#move-target").select_option(label="Keepers")
    page.locator("#move-submit").click()
    expect(page.locator("#toast")).to_have_text("Moved 1 photo or video to “Keepers”")
    expect(page.locator("#lightbox")).to_be_hidden()
    expect(page).to_have_url(re.compile(rf"#/album/{inbox}$"))
    expect(tiles).to_have_count(3)

    # Deleting from the viewer goes back to the album, too.
    tiles.first.click()
    expect(page).to_have_url(re.compile(rf"#/album/{inbox}/{ids[4]}$"))
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#lightbox-delete").click()
    expect(page.locator("#toast")).to_have_text("Moved to the trash")
    expect(page.locator("#lightbox")).to_be_hidden()
    expect(page).to_have_url(re.compile(rf"#/album/{inbox}$"))
    expect(tiles).to_have_count(2)

    page.locator("#select-button").click()
    page.locator("#select-all").click()
    expect(page.locator("#selection-count")).to_have_text("2 selected")
    expect(page.locator("#select-all")).to_have_text("Select none")
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#selection-delete").click()
    expect(page.locator("#toast")).to_have_text("Moved 2 photos and videos to the trash")
    expect(tiles).to_have_count(0)
    expect(page.locator(".drop-zone")).to_be_visible()

    assert sorted(open_album(page, keepers, 4)) == sorted(ids[:4])
    page.locator("#album-menu summary").click()
    with page.expect_download() as everything:
        page.get_by_role("link", name="⬇ Download all (ZIP)").click()
    everything.value.save_as(tmp_path / "keepers.zip")
    assert zip_names(tmp_path / "keepers.zip") == sorted(f"{title}.jpg" for title in titles[:4])

    expect(page.locator("#album-menu")).not_to_have_attribute("open", "")
    page.locator("#album-menu summary").click()
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="🗑 Delete album").click()
    expect(page.locator("#toast")).to_have_text("Album deleted, 4 photos and videos moved to the trash")
    expect(page.get_by_role("heading", name="Albums")).to_be_visible()
    expect(page.locator(".album-card", has_text="Inbox")).to_be_visible()
    expect(page.locator(".album-card", has_text="Keepers")).to_have_count(0)

    # The seven photos are only in the trash, and emptying it leaves nothing of them
    # in the repository's current files.
    left = [path for path in state.files(DATA_REPO) for media in ids if media in path]
    assert left and all("trash" in path for path in left)
    page.locator("#trash-link").click()
    expect(page.locator(".row")).to_have_count(7)
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#trash-empty").click()
    expect(page.locator("#toast")).to_have_text("Permanently deleted 7 photos and videos")
    assert not [path for path in state.files(DATA_REPO) for media in ids if media in path]
    context.close()


def test_slideshow_plays_the_album_once(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context = new_context(browser, base, viewport=DESKTOP)
    page = context.new_page()
    page.clock.install()
    page.goto("/")
    sign_in(page, OWNER)
    expect(page.locator("#user-chip")).to_be_visible()
    album = make_album(page, "Slides", photos=3)
    open_album(page, album, 3)

    caption = page.locator("#lightbox-caption")
    play = page.locator("#lightbox-play")
    page.locator("#slideshow-button").click()
    expect(caption).to_contain_text("1/3")
    expect(play).to_have_attribute("aria-label", "Pause slideshow")
    wait_for_photo(page)
    page.clock.fast_forward(5000)
    expect(caption).to_contain_text("2/3")

    play.click()
    expect(play).to_have_attribute("aria-label", "Play slideshow")
    page.clock.fast_forward(15000)
    expect(caption).to_contain_text("2/3")

    play.click()
    expect(play).to_have_attribute("aria-label", "Pause slideshow")
    wait_for_photo(page)
    page.clock.fast_forward(5000)
    expect(caption).to_contain_text("3/3")
    wait_for_photo(page)
    page.clock.fast_forward(5000)
    expect(page.locator("#toast")).to_have_text("End of slideshow")
    expect(play).to_have_attribute("aria-label", "Play slideshow")
    expect(caption).to_contain_text("3/3")
    context.close()


def test_owner_pastes_and_retries_uploads(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    album = make_album(page, "Clipboard")
    open_album(page, album, 0)
    expect(page.locator(".drop-zone")).to_contain_text("paste")

    assert page.evaluate(PASTE_SCREENSHOT) is False
    expect(page.locator(".tile")).to_have_count(1)
    expect(page.locator(".tile")).to_have_attribute("title", re.compile(r"^pasted-\d{8}-\d{6}$"))
    expect(page.locator("#toast")).to_have_text("1 file uploaded")

    def unavailable(route: Route) -> None:
        route.fulfill(
            status=503, content_type="application/json", body='{"detail": "GitHub is busy, try again"}'
        )

    page.route("**/api/albums/*/media", unavailable)
    page.locator("#upload-input").set_input_files(
        [
            {"name": "retry-me.jpg", "mimeType": "image/jpeg", "buffer": photo(1)},
            {"name": "notes.txt", "mimeType": "text/plain", "buffer": b"not a photo"},
        ]
    )
    rows = page.locator("#upload-progress li")
    retried = rows.filter(has_text="retry-me.jpg")
    refused = rows.filter(has_text="notes.txt")
    expect(retried).to_contain_text("GitHub is busy, try again")
    expect(refused).to_contain_text("Not a photo or video")
    expect(refused.get_by_role("button", name="Retry", exact=True)).to_have_count(0)
    expect(page.locator(".upload-summary")).to_contain_text("2 files not uploaded")
    shot(page, "19-upload-retry")

    page.unroute("**/api/albums/*/media")
    retried.get_by_role("button", name="Retry", exact=True).click()
    expect(page.locator(".tile")).to_have_count(2)
    expect(retried).to_have_count(0)
    expect(page.locator(".upload-summary")).to_be_hidden()
    page.get_by_role("button", name="Dismiss notes.txt").click()
    expect(rows).to_have_count(0)
    context.close()


def test_upload_tasks_do_not_cross_authenticated_sessions(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    album = make_album(page, "Session uploads")
    open_album(page, album, 0)
    page.evaluate(
        "() => { window.__pixelThumbResolvers = []; "
        "window.makeThumb = () => new Promise((resolve) => window.__pixelThumbResolvers.push(resolve)); }"
    )
    requests = 0

    def unexpected_upload(route: Route) -> None:
        nonlocal requests
        requests += 1
        route.fulfill(status=503, content_type="application/json", body='{"detail": "unexpected upload"}')

    page.route("**/api/albums/*/media", unexpected_upload)
    page.locator("#upload-input").set_input_files(
        [{"name": f"pending-{i}.jpg", "mimeType": "image/jpeg", "buffer": photo(i)} for i in range(4)]
    )
    expect(page.locator("#upload-progress li")).to_have_count(4)
    page.wait_for_function("window.__pixelThumbResolvers.length === 3")

    page.locator("#signout-button").click()
    expect(page.get_by_role("button", name="Sign in").first).to_be_visible()
    sign_in(page, OWNER)
    expect(page.locator("#user-chip")).to_contain_text("@charles2ke")
    open_album(page, album, 0)
    page.evaluate("() => window.__pixelThumbResolvers.forEach((resolve) => resolve(null))")
    page.wait_for_timeout(100)

    assert requests == 0
    expect(page.locator("#upload-progress li")).to_have_count(0)
    context.close()


def test_viewer_can_select_and_download_but_not_change(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    _, base = stack
    owner, page = signed_in(browser, base)
    album = make_album(page, "Shared", photos=2)
    owner.close()

    context, page = signed_in(browser, base, FRIEND)
    open_album(page, album, 2)
    page.locator("#album-menu summary").click()
    expect(page.locator("#album-menu .menu-item")).to_have_text(["🔗 Share link", "⬇ Download all (ZIP)"])
    page.keyboard.press("Escape")
    expect(page.locator("#album-menu")).not_to_have_attribute("open", "")

    page.locator("#select-button").click()
    page.locator(".tile").first.click()
    expect(page.locator("#selection-download")).to_be_enabled()
    expect(page.locator("#selection-move")).to_have_count(0)
    expect(page.locator("#selection-delete")).to_have_count(0)
    page.keyboard.press("Escape")
    expect(page.locator("#selection-bar")).to_be_hidden()
    assert page.evaluate(PASTE_SCREENSHOT) is True

    page.locator(".tile").first.click()
    page.locator("#lightbox-info-toggle").click()
    expect(page.locator("#info-heading")).to_have_text("shared-0")
    expect(page.locator("#lightbox-info button")).to_have_count(0)
    context.close()


def test_selection_and_details_fit_an_iphone(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context, page = signed_in(
        browser,
        base,
        viewport={"width": 390, "height": 844},
        device_scale_factor=3,
        is_mobile=True,
        has_touch=True,
        user_agent=IPHONE_UA,
    )
    album = make_album(page, "Phone", photos=4)
    page.locator("#ios-hint-close").tap()
    open_album(page, album, 4)
    tiles = page.locator(".tile")
    page.wait_for_function(
        "() => [...document.querySelectorAll('.tile img')].every((i) => i.complete && i.naturalWidth > 0)"
    )

    page.locator("#select-button").tap()
    tiles.nth(1).tap()
    tiles.nth(3).tap()
    expect(page.locator("#selection-count")).to_have_text("2 selected")
    expect(page.locator("#selection-bar")).to_be_in_viewport()
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
    shot(page, "20-iphone-select")

    page.get_by_role("button", name="Stop selecting").tap()
    tiles.first.tap()
    page.locator("#lightbox-info-toggle").tap()
    expect(page.locator("#lightbox-info")).to_be_in_viewport()
    expect(page.locator("#info-edit")).to_be_in_viewport()
    wait_for_photo(page)
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
    shot(page, "21-iphone-photo-details")
    context.close()


def test_visitor_log_filters_and_loads_older_events(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    album = make_album(page, "Popular")
    for _ in range(105):
        assert page.request.get(f"/api/albums/{album}").ok

    page.goto("/#/audit")
    rows = page.locator("table.audit tbody tr")
    expect(rows).to_have_count(100)
    expect(page.locator("#audit-summary")).to_have_text("Newest 100 events, stored in your audit repository.")
    page.locator("#audit-more").click()
    expect(rows.nth(100)).to_be_visible()

    page.get_by_label("Event").select_option("view_album")
    page.get_by_label("Who").fill("charles2ke")
    page.get_by_role("button", name="Filter").click()
    expect(page.locator("#audit-summary")).to_have_text("100 matching events, newest first.")
    expect(rows).to_have_count(100)
    assert set(rows.locator("td:nth-child(2)").all_text_contents()) == {"view album"}
    assert set(rows.locator("td:nth-child(3)").all_text_contents()) == {"@charles2ke"}
    expect(rows.first).to_contain_text("“Popular”")
    shot(page, "22-visitor-log-filters")
    page.locator("#audit-more").click()
    expect(rows.nth(104)).to_be_visible()

    page.get_by_role("button", name="Clear").click()
    expect(page.get_by_label("Event")).to_have_value("")
    expect(page.get_by_role("button", name="Clear")).to_have_count(0)
    expect(rows).to_have_count(100)
    context.close()


ZOOMED = re.compile(r"\bzoomed\b")

# What Safari on a Mac sends for a trackpad pinch at x, y; Chromium has no
# GestureEvent. Returns which of the events the page prevented.
SAFARI_PINCH = """([x, y, scales]) => {
  const image = document.querySelector('#lightbox-stage img');
  const send = (type, scale) => {
    const event = new UIEvent(type, { bubbles: true, cancelable: true });
    Object.defineProperties(event, { scale: { value: scale }, clientX: { value: x }, clientY: { value: y } });
    return !image.dispatchEvent(event);
  };
  return [
    send('gesturestart', 1),
    ...scales.map((scale) => send('gesturechange', scale)),
    send('gestureend', scales.at(-1)),
  ];
}"""


def test_photos_sort_by_when_they_were_taken(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    # A viewer far from where the photos were taken still sees the camera's time.
    context, page = signed_in(browser, base, locale="en-US", timezone_id="America/New_York")
    album = make_album(page, "Holidays by date")
    upload_photo(page, album, "harbour.jpg", dated_photo(0, "2023:08:20 07:15:00", "+01:00"), 0)
    upload_photo(page, album, "mountains.jpg", dated_photo(1, "2021:05:01 09:30:00"), 1)
    upload_photo(page, album, "lake.jpg", dated_photo(2, "2022:12:24 16:45:00"), 2)
    upload_photo(page, album, "screenshot.jpg", photo(3), 3)  # no date: it counts from its upload

    open_album(page, album, 4)
    order = page.get_by_label("Sort photos and videos")
    expect(order).to_have_value("oldest")
    assert tile_titles(page) == ["mountains", "lake", "harbour", "screenshot"]
    order.select_option(label="Newest first")
    assert tile_titles(page) == ["screenshot", "harbour", "lake", "mountains"]
    expect(order).to_be_focused()

    page.reload()
    expect(page.locator(".tile")).to_have_count(4)
    expect(order).to_have_value("newest")
    assert tile_titles(page) == ["screenshot", "harbour", "lake", "mountains"]
    shot(page, "23-sorted-newest-first")
    order.select_option(label="Recently added")
    assert tile_titles(page) == ["screenshot", "lake", "mountains", "harbour"]
    order.select_option(label="Oldest first")
    assert tile_titles(page) == ["mountains", "lake", "harbour", "screenshot"]

    # The viewer steps through the photos in the same order.
    page.locator(".tile").nth(2).click()
    caption = page.locator("#lightbox-caption")
    expect(caption).to_contain_text("harbour · ")
    expect(caption).to_contain_text("3/4")
    page.locator("#lightbox-info-toggle").click()
    expect(page.locator("#lightbox-info dt").first).to_have_text("Taken")
    taken = page.evaluate("() => new Date(2023, 7, 20, 7, 15, 0).toLocaleString()")
    expect(page.locator("#lightbox-info dd").first).to_have_text(taken)
    wait_for_photo(page)
    shot(page, "24-photo-taken-date")
    page.keyboard.press("ArrowRight")
    expect(caption).to_contain_text("screenshot · ")
    expect(page.locator("#lightbox-info dt").first).to_have_text("File")
    page.keyboard.press("ArrowRight")
    expect(caption).to_contain_text("mountains · ")
    expect(caption).to_contain_text("1/4")
    context.close()


def test_camera_times_are_consistent_across_viewer_timezones(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    _, base = stack
    owner, page = signed_in(browser, base)
    album = make_album(page, "Time zones")
    upload_photo(page, album, "without-offset.jpg", dated_photo(0, "2024:03:10 09:00:00"), 0)
    upload_photo(page, album, "with-offset.jpg", dated_photo(1, "2024:03:10 10:00:00", "+02:00"), 1)
    upload_photo(page, album, "gap-offset.jpg", dated_photo(2, "2024:03:10 02:30:00", "+01:00"), 2)
    upload_photo(page, album, "gap-naive.jpg", dated_photo(3, "2024:03:10 02:30:00"), 3)

    for zone in ("America/New_York", "Europe/Paris"):
        context, viewer = signed_in(browser, base, locale="en-US", timezone_id=zone)
        open_album(viewer, album, 4)
        assert tile_titles(viewer) == ["gap-offset", "gap-naive", "with-offset", "without-offset"]
        viewer.get_by_label("Sort photos and videos").select_option("newest")
        assert tile_titles(viewer) == ["without-offset", "with-offset", "gap-naive", "gap-offset"]
        for title in ("gap-offset", "gap-naive"):
            viewer.locator(f'.tile[title="{title}"]').click()
            viewer.locator("#lightbox-info-toggle").click()
            expect(viewer.locator("#lightbox-info dd").first).to_have_text("3/10/2024, 2:30:00 AM")
            viewer.keyboard.press("Escape")
        assert viewer.evaluate(
            "() => formatTaken('2024-03-10T02:30:00Z') === new Date('2024-03-10T02:30:00Z').toLocaleString()"
        )
        context.close()
    owner.close()


def test_memories_show_this_day_this_month_and_years_back(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    _, base = stack
    context = new_context(browser, base, viewport=DESKTOP, locale="en-GB", timezone_id="Europe/London")
    page = context.new_page()
    # No other test has photos taken in October, so these are the only memories.
    page.clock.set_fixed_time(datetime(2026, 10, 14, 9, 0, tzinfo=UTC))
    page.goto("/")
    sign_in(page, OWNER)
    expect(page.locator("#user-chip")).to_be_visible()
    album = make_album(page, "Octobers")
    upload_photo(page, album, "first-snow.jpg", dated_photo(0, "2024:10:14 09:00:00"), 0)
    upload_photo(page, album, "market.jpg", dated_photo(1, "2025:10:14 18:00:00", "+02:00"), 1)
    upload_photo(page, album, "lights.jpg", dated_photo(2, "2025:10:24 20:00:00"), 2)
    upload_photo(page, album, "skating.jpg", dated_photo(3, "2021:10:02 11:00:00"), 3)
    upload_photo(page, album, "summer.jpg", dated_photo(0, "2025:07:14 12:00:00"), 0)

    page.goto("/#/")
    with page.expect_request(re.compile(r"/api/memories\?")) as memory_request:
        page.locator("#memories-link").click()
    assert "timezone=Europe%2FLondon" in memory_request.value.url
    expect(page).to_have_url(re.compile(r"#/memories$"))
    expect(page.get_by_role("heading", name="Memories", exact=True)).to_be_visible()
    day = page.locator("#on-this-day")
    month = page.locator("#this-month")
    expect(day.locator(".tile")).to_have_count(2)
    assert day.locator(".tile").evaluate_all("(t) => t.map((n) => n.title)") == [
        "market · Octobers",
        "first-snow · Octobers",
    ]
    expect(day.locator("h3")).to_have_text(["1 year ago · 14 October 2025", "2 years ago · 14 October 2024"])
    assert month.locator(".tile").evaluate_all("(t) => t.map((n) => n.title)") == [
        "lights · Octobers",
        "skating · Octobers",
    ]
    expect(month.locator("h3")).to_have_text(["1 year ago · October 2025", "5 years ago · October 2021"])
    chips = page.locator(".memory-years .chip")
    expect(chips).to_have_text(["All years", "1 year ago", "2 years ago", "5 years ago"])
    expect(chips.first).to_have_attribute("aria-current", "page")
    page.wait_for_function(
        "() => [...document.querySelectorAll('.tile img')].every((i) => i.complete && i.naturalWidth > 0)"
    )
    expect(page.locator("#toast")).to_be_hidden(timeout=10000)
    shot(page, "29-memories-on-this-day-and-this-month", full_page=True)

    chips.filter(has_text="2 years ago").click()
    expect(page).to_have_url(re.compile(r"#/memories/2$"))
    expect(page.get_by_role("heading", name="Memories · 2 years ago")).to_be_visible()
    expect(day.locator(".tile")).to_have_count(1)
    expect(day.locator(".tile")).to_have_attribute("title", "first-snow · Octobers")
    expect(month).to_contain_text("Nothing else from October 2 years ago.")

    years = page.get_by_label("Years back")
    expect(years).to_have_value("2")
    years.fill("5")
    page.locator("#memory-years-show").click()
    expect(page).to_have_url(re.compile(r"#/memories/5$"))
    expect(day).to_contain_text("Nothing from 14 October 5 years ago.")
    expect(month.locator(".tile")).to_have_count(1)
    expect(month.locator(".tile")).to_have_attribute("title", "skating · Octobers")
    shot(page, "30-memories-five-years-back")

    years.fill("3")
    years.press("Enter")
    expect(page).to_have_url(re.compile(r"#/memories/3$"))
    expect(page.locator("main .tile")).to_have_count(0)
    years.fill("")
    years.press("Enter")
    expect(page).to_have_url(re.compile(r"#/memories$"))
    expect(page.locator("main .tile")).to_have_count(4)

    # A memory opens in its album's viewer.
    day.locator(".tile").first.click()
    expect(page.locator("#lightbox")).to_be_visible()
    expect(page.locator("#lightbox-caption")).to_contain_text("market · ")
    expect(page).to_have_url(re.compile(rf"#/album/{album}/[^/]+$"))
    page.keyboard.press("Escape")
    page.go_back()
    expect(page).to_have_url(re.compile(r"#/memories$"))
    expect(day.locator(".tile")).to_have_count(2)
    page.set_viewport_size({"width": 390, "height": 844})
    expect(page.locator(".memory-years")).to_be_visible()
    assert page.evaluate("() => document.documentElement.scrollWidth") <= 390
    shot(page, "31-memories-on-a-phone")
    context.close()


def test_memories_use_historical_time_zone_in_browser(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    from tests.test_api import movie

    _, base = stack
    context = new_context(browser, base, viewport=DESKTOP, locale="en-GB", timezone_id="Europe/London")
    page = context.new_page()
    page.clock.set_fixed_time(datetime(2026, 10, 14, 9, 0, tzinfo=UTC))
    page.goto("/")
    sign_in(page, OWNER)
    expect(page.locator("#user-chip")).to_be_visible()
    album = make_album(page, "Time zones")
    upload = page.request.post(
        f"/api/albums/{album}/media",
        multipart={
            "file": {
                "name": "winter.mp4",
                "mimeType": "video/mp4",
                "buffer": movie(datetime(2025, 10, 31, 23, 30, tzinfo=UTC)),
            },
            "thumb": {"name": "thumb.jpg", "mimeType": "image/jpeg", "buffer": thumbnail(0)},
        },
        headers=CSRF,
    )
    assert upload.status == 201, upload.text()
    page.goto("/#/memories")
    expect(page.locator("#this-month .tile[title='winter · Time zones']")).to_be_visible()
    shot(page, "32-memories-historical-time-zone")
    context.close()


def test_photos_zoom_and_pan_with_a_mouse_and_keys(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context, page = signed_in(browser, base, reduced_motion="reduce")
    album = make_album(page, "Details", photos=2)
    open_album(page, album, 2)
    page.locator(".tile").first.click()
    wait_for_photo(page)
    image = page.locator("#lightbox-stage img")
    caption = page.locator("#lightbox-caption")
    box = image.bounding_box()
    assert box
    x, y = box["x"] + box["width"] * 0.4, box["y"] + box["height"] * 0.45

    # A double click zooms in around the pointer: that spot of the photo stays under it.
    page.mouse.dblclick(x, y, delay=400)
    expect(image).to_have_class(ZOOMED)
    expect(image).to_have_attribute("style", re.compile(r"scale\(2\.5\)"))
    assert photo_point(image, x, y) == pytest.approx([0.4, 0.45], abs=0.003)
    shot(page, "25-photo-zoomed")

    page.mouse.dblclick(x, y, delay=400)
    expect(image).not_to_have_class(ZOOMED)
    page.mouse.dblclick(x, y)
    expect(image).to_have_class(ZOOMED)

    page.keyboard.press("0")
    for _ in range(2):
        image.dispatch_event(
            "pointerdown", {"pointerId": 10, "pointerType": "pen", "clientX": x, "clientY": y}
        )
        image.dispatch_event("pointerup", {"pointerId": 10, "pointerType": "pen", "clientX": x, "clientY": y})
    expect(image).to_have_attribute("style", re.compile(r"scale\(2\.5\)"))
    image.dispatch_event("dblclick", {"clientX": x, "clientY": y})
    expect(image).to_have_attribute("style", re.compile(r"scale\(2\.5\)"))

    # A drag pans the photo with the pointer instead of stepping to the next one.
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x - 150, y - 80, steps=5)
    page.mouse.up()
    assert photo_point(image, x - 150, y - 80) == pytest.approx([0.4, 0.45], abs=0.003)
    expect(caption).to_contain_text("1/2")

    # The wheel pans too, but the zoomed photo always covers the stage.
    page.mouse.wheel(-5000, -5000)
    page.wait_for_function(
        """() => {
          const photo = document.querySelector('#lightbox-stage img').getBoundingClientRect();
          const stage = document.querySelector('#lightbox-stage').getBoundingClientRect();
          return Math.abs(photo.left - stage.left) < 1 && Math.abs(photo.top - stage.top) < 1;
        }"""
    )

    page.keyboard.press("0")
    expect(image).not_to_have_class(ZOOMED)
    expect(image).not_to_have_attribute("style", re.compile("scale"))
    page.keyboard.press("+")
    expect(image).to_have_attribute("style", re.compile(r"scale\(1\.5\)"))
    page.keyboard.press("=")
    expect(image).to_have_attribute("style", re.compile(r"scale\(2\.25\)"))
    page.keyboard.press("-")
    expect(image).to_have_attribute("style", re.compile(r"scale\(1\.5\)"))
    page.keyboard.press("0")
    expect(image).not_to_have_class(ZOOMED)

    # Ctrl + wheel, which is how most browsers report a trackpad pinch, zooms around the pointer.
    page.mouse.move(x, y)
    page.keyboard.down("Control")
    page.mouse.wheel(0, -100)
    page.keyboard.up("Control")
    expect(image).to_have_class(ZOOMED)
    assert photo_point(image, x, y) == pytest.approx([0.4, 0.45], abs=0.003)

    # So does Safari's pinch, relative to the zoom it starts from, instead of zooming the page.
    page.keyboard.press("0")
    expect(image).not_to_have_class(ZOOMED)
    assert page.evaluate(SAFARI_PINCH, [x, y, [1.3, 1.6]]) == [True] * 4
    assert page.evaluate(SAFARI_PINCH, [x, y, [1.5, 1.25]]) == [True] * 4
    expect(image).to_have_attribute("style", re.compile(r"scale\(2\)"))
    assert photo_point(image, x, y) == pytest.approx([0.4, 0.45], abs=0.003)

    # The next photo, and this one when it comes back, start out fitted again.
    page.keyboard.press("ArrowRight")
    expect(caption).to_contain_text("2/2")
    expect(image).not_to_have_class(ZOOMED)
    page.keyboard.press("ArrowLeft")
    expect(caption).to_contain_text("1/2")
    expect(image).not_to_have_class(ZOOMED)
    expect(image).not_to_have_attribute("style", re.compile("scale"))
    page.keyboard.press("+")
    expect(image).to_have_attribute("style", re.compile(r"scale\(1\.5\)"))
    context.close()


def test_photos_pinch_zoom_and_swipe_on_a_phone(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context, page = signed_in(
        browser,
        base,
        viewport={"width": 390, "height": 844},
        device_scale_factor=3,
        is_mobile=True,
        has_touch=True,
        user_agent=IPHONE_UA,
        reduced_motion="reduce",
    )
    album = make_album(page, "Pinch", photos=2)
    page.locator("#ios-hint-close").tap()
    open_album(page, album, 2)
    page.locator(".tile").first.tap()
    wait_for_photo(page)
    image = page.locator("#lightbox-stage img")
    caption = page.locator("#lightbox-caption")
    box = image.bounding_box()
    assert box
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    send = touchscreen(page)

    # Safari's gesture events come with every pinch here, which the fingers already
    # zoom, so they are left to the browser.
    assert page.evaluate(SAFARI_PINCH, [cx, cy, [2.5]]) == [False] * 3
    expect(image).not_to_have_class(ZOOMED)

    # Two fingers spreading from 60 to 150 px apart zoom the photo 2.5 times, not the page.
    send("touchStart", (cx - 30, cy), (cx + 30, cy))
    for spread in (45, 60, 75):
        send("touchMove", (cx - spread, cy), (cx + spread, cy))
    send("touchEnd")
    expect(image).to_have_class(ZOOMED)
    expect(image).to_have_attribute("style", re.compile(r"scale\(2\.5\)"))
    assert photo_point(image, cx, cy) == pytest.approx([0.5, 0.5], abs=0.005)
    assert page.evaluate("() => visualViewport.scale") == 1
    shot(page, "26-iphone-pinch-zoom")

    # Zoomed in, one finger pans the photo rather than swiping to the next one.
    send("touchStart", (cx, cy))
    for step in (40, 80, 120):
        send("touchMove", (cx - step, cy))
    send("touchEnd")
    expect(caption).to_contain_text("1/2")
    assert photo_point(image, cx - 120, cy) == pytest.approx([0.5, 0.5], abs=0.005)

    # A double tap zooms back out; then a swipe steps to the next photo.
    page.touchscreen.tap(cx, cy)
    page.touchscreen.tap(cx, cy)
    expect(image).not_to_have_class(ZOOMED)
    send("touchStart", (cx + 100, cy))
    for step in (50, 0, -50, -100):
        send("touchMove", (cx + step, cy))
    send("touchEnd")
    expect(caption).to_contain_text("2/2")
    wait_for_photo(page)
    page.touchscreen.tap(cx, cy)
    page.touchscreen.tap(cx, cy)
    expect(image).to_have_attribute("style", re.compile(r"scale\(2\.5\)"))
    context.close()


STUB_SHARE = """(fails) => {
  window.shared = [];
  navigator.share = async (data) => {
    window.shared.push(data);
    if (fails) throw new DOMException('Share is not allowed', 'NotAllowedError');
  };
}"""


def test_links_to_albums_and_photos_are_copied_or_shared(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
    album = make_album(page, "Linked", photos=2)
    ids = open_album(page, album, 2)
    copied = f"Link copied — only people with access to {DATA_REPO} can open it"

    # On a computer the link is copied.
    page.locator("#album-menu summary").click()
    page.locator("#album-menu .menu-item", has_text="Share link").click()
    expect(page.locator("#toast")).to_have_text(copied)
    assert page.evaluate("() => navigator.clipboard.readText()") == f"{base}/#/album/{album}"
    shot(page, "27-link-copied")

    page.evaluate("() => navigator.clipboard.writeText('')")
    page.locator(".tile").nth(1).click()
    share = page.locator("#lightbox-share")
    expect(share).to_have_attribute("aria-label", "Share a link to this photo")
    share.click()
    link = f"{base}/#/album/{album}/{ids[1]}"
    page.wait_for_function("(link) => navigator.clipboard.readText().then((text) => text === link)", arg=link)

    # Whoever opens the link sees that photo.
    other = context.new_page()
    other.goto(link)
    expect(other.locator("#lightbox")).to_be_visible()
    expect(other.locator("#lightbox-caption")).to_contain_text("linked-1 · ")
    context.close()

    # A phone opens its share sheet, and copies the link if sharing fails.
    context, page = signed_in(
        browser,
        base,
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        user_agent=IPHONE_UA,
    )
    context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
    page.locator("#ios-hint-close").tap()
    open_album(page, album, 2)
    page.evaluate(STUB_SHARE, False)
    page.locator("#album-menu summary").tap()
    page.locator("#album-menu .menu-item", has_text="Share link").tap()
    page.wait_for_function("() => window.shared.length === 1")
    assert page.evaluate("() => window.shared") == [{"title": "Linked", "url": f"{base}/#/album/{album}"}]

    page.evaluate(STUB_SHARE, True)
    page.locator(".tile").first.tap()
    page.locator("#lightbox-share").tap()
    expect(page.locator("#toast")).to_have_text(copied)
    assert page.evaluate("() => window.shared") == [
        {"title": "linked-0", "url": f"{base}/#/album/{album}/{ids[0]}"}
    ]
    assert page.evaluate("() => navigator.clipboard.readText()") == f"{base}/#/album/{album}/{ids[0]}"
    context.close()


HOLD_SUNSET = """() => {
  const makeThumb = window.makeThumb;
  window.makeThumb = (file) =>
    file.name === 'sunset.jpg'
      ? new Promise((resolve) => (window.releaseSunset = () => resolve(makeThumb(file))))
      : makeThumb(file);
}"""


def test_files_the_album_already_holds_are_not_uploaded_again(
    stack: tuple[FakeGitHub, str], browser: Browser
) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    album = make_album(page, "No doubles")
    open_album(page, album, 0)
    files = page.locator("#upload-input")
    toast = page.locator("#toast")
    rows = page.locator("#upload-progress li")
    beach = {"name": "beach.jpg", "mimeType": "image/jpeg", "buffer": photo(0)}
    files.set_input_files([beach, {"name": "hills.jpg", "mimeType": "image/jpeg", "buffer": photo(1)}])
    expect(toast).to_have_text("2 files uploaded")
    expect(page.locator(".tile")).to_have_count(2)

    # The same photo under another name is recognised; the new one is held back to see it.
    page.evaluate(HOLD_SUNSET)
    files.set_input_files(
        [
            {**beach, "name": "beach (1).jpg"},
            {"name": "sunset.jpg", "mimeType": "image/jpeg", "buffer": photo(2)},
        ]
    )
    again = rows.filter(has_text="beach (1).jpg")
    expect(again).to_contain_text("Already in this album ✓")
    expect(again).to_have_class(re.compile(r"\bduplicate\b"))
    expect(rows.filter(has_text="sunset.jpg")).to_contain_text("Preparing…")
    shot(page, "28-already-in-the-album")
    page.evaluate("() => window.releaseSunset()")
    expect(toast).to_have_text("1 file uploaded, 1 already in the album")
    expect(page.locator(".tile")).to_have_count(3)
    expect(rows).to_have_count(0)

    files.set_input_files([beach])
    expect(toast).to_have_text("That file was already in the album")
    expect(rows).to_have_count(0)
    page.reload()
    expect(page.locator(".tile")).to_have_count(3)
    assert sorted(tile_titles(page)) == ["beach", "hills", "sunset"]
    context.close()


def test_duplicate_only_upload_refreshes_stale_album(stack: tuple[FakeGitHub, str], browser: Browser) -> None:
    _, base = stack
    context, page = signed_in(browser, base)
    album = make_album(page, "Added elsewhere")
    open_album(page, album, 0)
    other, other_page = signed_in(browser, base)
    upload_photo(other_page, album, "elsewhere.jpg", photo(0), 0)
    expect(page.locator(".tile")).to_have_count(0)

    page.locator("#upload-input").set_input_files(
        [{"name": "copy.jpg", "mimeType": "image/jpeg", "buffer": photo(0)}]
    )
    expect(page.locator("#toast")).to_have_text("That file was already in the album")
    expect(page.locator(".tile")).to_have_count(1)
    assert tile_titles(page) == ["elsewhere"]
    expect(page.locator("#upload-progress li")).to_have_count(0)
    other.close()
    context.close()

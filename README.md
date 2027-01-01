# pixel

[![Sponsor](https://img.shields.io/badge/Sponsor-charles2ke-ea4aaa?logo=githubsponsors)](https://github.com/sponsors/charles2ke)

A personal photo and video album whose storage **is a GitHub
repository**, managed through [GitDb](https://github.com/charles2ke/GitDb).

* Photos and videos are committed to your data repository; album and media
  metadata are GitDb documents next to them.
* **Privacy follows the repository's access settings.** Nothing is shared
  that GitHub would not show the visitor: every request is made to GitHub with
  the visitor's own token. The one exception is an album a repository
  admin shares through an expiring link, which is off until you configure it.
* Albums show a thumbnail grid, in the order the photos and videos were taken
  (read from their EXIF data or video header) or the order they were added.
  Tapping a thumbnail opens the full photo, which zooms with a double tap or a
  pinch, or plays the video (streamed with HTTP range requests, so seeking
  works). Albums and photos have links to share, and an album can play as a
  slideshow.
* **Memories** bring back the photos and videos taken *on this day* and *this
  month* in earlier years, across all albums — or only those from any number of
  years back.
* **Find photos across albums:** a timeline of everything by month, search by
  title, caption, file name, album, camera and date, a map (opt-in), and your
  own favourites.
* **Fix wrong dates** for one photo or a whole selection: set the date, shift
  it, or say which time zone the clock was in. The files are never changed.
* **Deleted photos go to the trash** and can be restored for 30 days.
* **Expiring share links** (opt-in) show one album, read-only, to people
  without a GitHub account, until the link expires or you revoke it.
* **Organise from the browser:** edit albums, give photos a title and caption,
  pick the album cover, and select many photos at once to move them to another
  album, delete them or download them as one ZIP file.
* **Downloads follow repository access too** — only visitors who can read the
  repository can download originals.
* **Visitors are audited** (visits, sign-ins, denied access, views, downloads,
  uploads, edits, moves, deletions, restores, share links) into a GitDb collection that only repository
  admins can read — and filter by event or person — in the app.
* Installable as an app (PWA) on Android, iPhone and iPad.

## How access works

| Visitor's access to `PIXEL_REPO` | What they can do in pixel |
| --- | --- |
| No access (private repo, not a collaborator) | Nothing — they are told the album is private |
| No access, but holding a working share link | Look at that one album, nothing else |
| Read (`pull`), or anyone if the repo is public | Browse, search, view, play, watch slideshows and download (also as ZIP) |
| Write (`push`) | …plus create, edit and delete albums; upload, caption, move, re-date and delete photos and videos; restore from the trash or delete for good; mark favourites |
| Admin | …plus read the visitor audit log and the storage page; create and revoke share links |

Visitors sign in by pasting a GitHub token (a fine-grained personal access
token scoped to the data repository with **Contents: read** — or read and
write for uploaders). The token stays on the server in an in-memory session
(HttpOnly, SameSite=Strict cookie); it is never stored in the repo and never
sent back to the browser. Signing in again starts a new session and ends the
previous one. Permissions are re-checked with GitHub every five
minutes, so removing a collaborator or making the repo private takes effect
without restarting pixel. After 10 failed sign-ins in 15 minutes, a visitor's
address has to wait before trying again.

Every response carries a strict Content Security Policy and other security
headers (no framing, no referrer, `same-origin` cross-origin policies, HSTS
over HTTPS), and pixel asks search engines not to index it (`robots.txt` and
`X-Robots-Tag`), even when the repository is public.

To share with family: make the data repository private and invite them as
collaborators with *Read* access. To share with everyone: make it public. To
share one album with someone who has no GitHub account, use an
[expiring share link](#expiring-share-links).

### Expiring share links

Set `PIXEL_SHARE_TOKEN` to a separate fine-grained token with only **Contents:
read-only** on the data repository. Pixel then reads shared albums with that
token, because the people opening a link have none of their own.

* *Share outside GitHub* in an album's ⋯ menu (admins) creates a link that works for 1
  to 365 days. It is shown once: pixel stores only a hash of its secret.
* *Share links* on the albums page (admins) lists every link and revokes them. Expiry and
  revocation are checked on every request.
  Unknown IDs are rejected against a shared index refreshed at most every 30
  seconds (or after a link is created through Pixel). A change through Pixel
  rereads only the links it affects. Uncached lookups share a process-wide
  limit of 30 per 30 seconds; excess lookups return HTTP 429 without affecting
  already cached links.
* Visitors see the album's title and description, and each item's title,
  caption and date (a title that is still the file name shows as *Photo* or *Video*). They get no originals, file names, camera or location.
  Photos are sent as re-encoded JPEGs without their metadata (animated ones as a
  still picture). WebM videos are refused until their metadata can be safely
  sanitized. A video that carries a location track, or whose structure cannot
  be checked, is not sent at all.
  Share links currently reject videos containing `mvex`, `mfra`, `edts`,
  `tref` or `tapt` containers until their children can be validated.
  Videos with `esds` descriptors (including those inside `wave`) are also
  refused until optional descriptor metadata can be safely removed.
  The same restriction applies to `iods` descriptors and `schm` scheme boxes,
  including `schm` inside `sinf`, because they may carry private URLs.
  FLAC-in-MP4 `dfLa` boxes are refused until their metadata can be sanitized.
  HEVC codec configurations (`hvcC`) are also refused until their arrays can be
  checked for private metadata.
  AV1 and VVC sample entries and codec configurations are refused until their
  payloads can be checked for private metadata. Encrypted visual sample entries
  (`encv`) are also refused because their original format may be ambiguous.
  QuickTime MOV files using `mhlr` handler classes or self-contained `alis`
  references are also refused (HTTP 415); these layouts are not yet supported
  by the share-link sanitizer. This restriction does not change repository
  collaborators' access to the original files.
* Opening a link, a refused link and each photo or video viewed are in the
  visitor log, when that is configured.
* Anyone who gets hold of a link can use it, and can save what they see.

## Using pixel

* **Album menu (⋯):** *Share link*, *Download all (ZIP)*, and for uploaders
  *Edit album* (title and description) and *Delete album*. An album that still
  holds photos and videos is only deleted after a confirmation that names how
  many.
* **Order:** *Oldest first* or *Newest first* by when each photo or video was
  taken, or *Recently added*. The choice is remembered in the browser. Items
  without a date taken (see [Supported files](#supported-files)) count from
  when they were uploaded. Camera dates without a time zone are treated as UTC
  for sorting, so their order is the same for every viewer.
* **Memories (✨ on the albums page):** *On this day* shows what was taken on
  today's date in earlier years, *This month* the rest of this month in earlier
  years, each grouped by how many years ago. Pick *1 year ago*, *2 years ago*,
  … or type any number into *Years back* to see only that year
  (`#/memories/<years>` links straight to it). Items count on the day they
  were taken (as the camera's clock showed it; videos in your time zone at the
  time), or were uploaded when they have no date taken (also in your time zone
  at the time). A photo from 29 February shows
  on 28 February in other years. Tapping a memory opens it in its album.
* **Timeline, Search, Map, Favourites** (on the albums page) look across all
  albums, newest first. Items without a date taken count from when they were
  uploaded. Search needs every word to match somewhere in an item's title,
  caption, file name, album or camera; it shows at most 500 results. Its address
  can be bookmarked.
* **Map:** set `PIXEL_MAP=1` to read where photos and videos were taken when
  they are uploaded. Only people who can read the repository see the map, and
  its outlines are part of pixel, so no map service learns anything.
* **Favourites:** ♡ in the viewer, or **f**. Everyone with write access has
  their own; they are stored in the repository, so its readers can see them on
  GitHub.
* **Fix date taken** (in the photo's details, or for a selection): *Set the date
  and time*, *Move the time forward or back*, *Set the time zone of the clock*,
  or *Go back to the date in the file*. The correction is stored next to the
  photo's details and used in albums, the timeline, search and Memories.
* **Trash:** deleted photos, videos and albums' contents can be restored until
  `PIXEL_TRASH_DAYS` have passed, or deleted for good earlier. Restoring brings
  back the album too if it is gone. Expired items are removed when someone with
  write access opens the albums page.
* **Storage** (admins): how full the repository is, how much room is left, and
  the largest albums and files, with a warning when it grows past what GitHub
  recommends.
* **Select:** tap or click photos (Shift-click selects a range, *Select all*
  everything) to download them as one ZIP file or, with write access, move them
  to another album, fix their dates or delete them. Esc leaves select mode.
* **Viewer:** ← / → or swipe to step through the album, **i** shows the details
  (when it was taken, file, type, size, uploader, upload date; uploaders can
  edit the title and caption, set the album cover or move the photo), 🔗 shares
  a link to it, ▶ starts a slideshow, Esc closes.
  The slideshow shows each photo for 4 seconds, plays videos to the end, keeps
  the screen awake where the browser allows it, and stops after the last item.
* **Zoom:** double-click or double-tap a photo to zoom in where you point, and
  again to zoom back out. Pinch on a touch screen or trackpad, or use Ctrl +
  wheel, to zoom further (up to 8×); **+**, **−** and **0** zoom in, out and
  back. Drag or scroll to look around a zoomed photo. A swipe that starts on a
  zoomed photo pans it instead of stepping to the next one.
* **Links:** an open photo's address (`#/album/<album>/<photo>`) opens that
  photo again — after a reload, with the back button, or for anyone else with
  access. *Share link* and 🔗 open the share sheet on phones and tablets, and
  copy the link on computers. A link only opens for people who can read the
  repository.
* **Uploads:** drop files on the album, use **Upload**, or paste an image
  (Ctrl/⌘+V) while the album is open. Three files upload at a time; failed
  uploads stay listed with *Retry*. The first upload becomes the album cover.
  A file the album already holds (the same contents, whatever its name) is not
  stored again; it is listed as *Already in this album*.
* **Visitors** (admins): filter by event and by login or IP address, and use
  *Load older* to page back through the log.

## Repository layout

```
data/albums/…              GitDb documents: title, description, cover
data/media/…               GitDb documents: album, filename, type, size, paths
data/trash/…              GitDb documents of deleted photos and videos
data/favourites/…         GitDb documents: whose favourites, which photos
data/shares/…             GitDb documents: album, expiry, hash of the secret
data/_index/media/album.json
media/<album>/<id>.<ext>   the original photo or video
media/<album>/<id>.thumb.jpg
media/_trash/…             files of deleted photos and videos
```

The audit log is stored in `data/audit/…` of `PIXEL_AUDIT_REPO`, which must be a
separate repository (pixel refuses to start otherwise) so album viewers cannot
read visitors' IP addresses. Only the origin and path of a visitor's referrer
are recorded, never its query or fragment. Set `PIXEL_AUDIT_ANONYMIZE_IP=1` to
keep only the network part of IP addresses (IPv4 /24, IPv6 /48).

## Setup

1. Create the data repository on GitHub (for example `charles2ke/pixel-data`),
   initialised with a README so the `main` branch exists.
2. Create a **private** audit repository (for example `charles2ke/pixel-audit`)
   and a fine-grained token with *Contents: read and write* on it only. Audit
   entries include visitor IP addresses and user agents; pixel logs a warning
   at startup if the audit repository is public.
3. Install and run (Python 3.11+):

   ```sh
   python -m venv .venv && . .venv/bin/activate
   pip install -r requirements.txt   # or: pip install -e .
   cp .env.example .env              # edit, then export the variables
   uvicorn pixel.app:app --host 0.0.0.0 --port 8000
   ```

   Serve it over **HTTPS** (for example behind Caddy or nginx, with
   `PIXEL_TRUST_PROXY=1`) — installation on phones, service workers and
   secure cookies all require it. Run a **single** worker process: sessions are
   in memory and writes are serialised in-process.

### Deploying

GitHub Pages only serves static files, so it cannot run pixel. The
[Pages workflow](https://github.com/charles2ke/pixel/blob/main/.github/workflows/pages.yml) publishes this README as the
project page on every push to `main`. To turn it on, go to **Settings → Pages**
and set **Source** to **GitHub Actions**.

Run the app itself on any host that runs containers (Render, Fly.io, Railway,
a VPS, …). The
[container image workflow](https://github.com/charles2ke/pixel/blob/main/.github/workflows/docker-publish.yml)
publishes a ready-made image for `linux/amd64` and `linux/arm64` to GitHub
Packages:

```sh
docker run -p 8000:8000 --env-file .env ghcr.io/charles2ke/pixel:latest
```

| Tag | Built from |
| --- | --- |
| `latest`, `main` | The newest commit on `main` |
| `v*` | A `v*` git tag created after this workflow was added (pushed, or created with a new GitHub release) |
| `sha-<commit>` | A single commit (short SHA) |

A new package starts out **private**, even when the repository is public. To
let anyone pull it without signing in, open it from the repository's
**Packages** list, choose **Package settings**, and under **Danger Zone** use
**Change visibility → Public** (a public package cannot be made private again).

Or build the image yourself from the included `Dockerfile`:

```sh
docker build -t pixel .
docker run -p 8000:8000 --env-file .env pixel
```

The container listens on `$PORT` (default `8000`) with a single worker. Put it
behind HTTPS and set `PIXEL_TRUST_PROXY=1` when a proxy terminates TLS.

### Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIXEL_REPO` | *(required)* | `owner/name` of the data repository |
| `PIXEL_BRANCH` | `main` | Branch to read and write |
| `PIXEL_DATA_ROOT` | `data` | GitDb root folder |
| `PIXEL_MEDIA_ROOT` | `media` | Folder for photo/video files |
| `PIXEL_MAX_UPLOAD_MB` | `50` | Largest accepted upload (GitHub's hard limit is 100 MB per file) |
| `PIXEL_SHARE_TOKEN` | *(none)* | Read-only token for [expiring share links](#expiring-share-links); without it they are off |
| `PIXEL_MAP` | `0` | Read locations from uploads and show the map |
| `PIXEL_TRASH_DAYS` | `30` | Days deleted photos and videos can be restored (at least 1) |
| `PIXEL_AUDIT_REPO` | *(required with a token)* | Private repository for the visitor audit log; must differ from `PIXEL_REPO` |
| `PIXEL_AUDIT_BRANCH` | `PIXEL_BRANCH` | Branch for the audit log |
| `PIXEL_AUDIT_TOKEN` | *(none)* | Token used to write audit entries; without it events only go to the server log |
| `PIXEL_AUDIT_FLUSH_SECONDS` | `10` | How often buffered audit events are committed |
| `PIXEL_AUDIT_ANONYMIZE_IP` | `0` | Audit only the network part of IP addresses (IPv4 /24, IPv6 /48) |
| `PIXEL_TRUST_PROXY` | `0` | Use `X-Forwarded-For` / `X-Forwarded-Proto` from a single reverse proxy (the last `X-Forwarded-For` address is the visitor's) |
| `PIXEL_COOKIE_SECURE` | auto | Force the `Secure` cookie flag on/off (auto = on for HTTPS) |
| `PIXEL_API_URL`, `PIXEL_RAW_URL` | GitHub | Override GitHub endpoints (used by the tests) |

## Installing on phones and tablets

* **Android (Chrome):** open the site and tap **Install**, or menu ⋮ →
  *Install app* / *Add to Home screen*.
* **iPhone / iPad (Safari):** tap **Share** → **Add to Home Screen**. pixel
  shows a hint with these steps on iOS.

The installed app opens full-screen. The service worker caches only the app
shell; photos, videos and API responses are never stored by it. (The
browser may keep a photo it already showed in its private HTTP cache for up to
five minutes.) Revoking access on GitHub therefore also applies to installed
devices.

## Supported files

JPEG, PNG, GIF, WebP, HEIC/HEIF, AVIF photos and MP4, MOV, M4V, WebM, 3GP
videos. The type is detected from the file contents, not the name; anything
else (including SVG and HTML) is rejected. Thumbnails are generated in the
browser at upload time. HEIC/HEIF photos are shown as a JPEG preview made by the
server, so they display everywhere; *Download* still gives the original. Some MOV
videos only play in browsers that support them (for example Safari): pixel does
not convert videos.

When a photo was taken is read at upload from its EXIF data (JPEG, PNG, WebP,
HEIC/HEIF, AVIF), and when a video was recorded from its movie header (MP4,
MOV, M4V, 3GP). GIF and WebM files carry no such date.

## Limitations

* Git keeps history: deleting a photo for good removes it from the trash and
  the branch, but it remains in the repository's commit history. Deleting
  therefore does not make the repository smaller.
* GitHub limits files to 100 MB and recommends repositories stay well under a
  few GB; this is meant for a personal album, not a backup of everything.
* Anonymous visitors of a public repository are served through
  `raw.githubusercontent.com`, which can lag a few minutes behind new uploads.
* Moves and deletions of a selection are sent 100 at a time (the server takes
  at most 500 per request), and each request is a few commits, so very large
  selections take a while. Moving reuses the stored files, so nothing is
  uploaded again.
* A ZIP of a selection holds at most 500 photos and videos; *Download all*
  has no limit. ZIP files are streamed while the originals are read from
  GitHub and are not compressed further (photos and videos already are).
* Memories, the timeline, search, the map and the storage page read the details
  of every photo and video in the repository, so they take longer to open than
  an album in a very large collection.
* The map only knows photos and videos uploaded while `PIXEL_MAP` was on.
  Locations are stored in the repository, where its readers can see them (as
  they can in the original files).
* A filtered visitor-log page looks through at most 1,000 events; *Load older*
  continues from there.
* Photos and videos uploaded before pixel read dates taken have none, so they
  sort by upload time until you set one with *Fix date taken*. Uploading the
  same file again does not add one, because the album already holds it.
* A photo's date taken is shown in the camera's clock time, as cameras record
  it. A video's is recorded in UTC and shown in the viewer's time zone. Some
  phones write local time into videos instead, so those sort a few hours off
  until you use *Fix date taken → Set the time zone of the clock*.
* Only identical files are recognised as already in an album, and only within
  that album. An edited or re-encoded copy is a new photo.
* One server process only (see Setup).

## Development

```sh
pip install -e ".[dev]"
python -m playwright install chromium
ruff check . && ruff format --check .
pytest -q                     # API tests + Playwright end-to-end tests
```

The tests run against an in-process fake GitHub (`tests/fake_github.py`) that
enforces private/public repositories and collaborator permissions. The
Playwright tests save screenshots to `test-results/screenshots`
(override with `PIXEL_SCREENSHOTS`); CI uploads them as the
`playwright-screenshots` artifact.

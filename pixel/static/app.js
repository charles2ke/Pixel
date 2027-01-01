"use strict";

// Pixel front end. Every photo, video and album is fetched from the Pixel
// server, which reads the GitDb repository with the visitor's own GitHub
// credentials — so what shows up here is exactly what GitHub allows.

const $ = (selector) => document.querySelector(selector);
const state = {
  session: null,
  sessionGeneration: 0,
  albums: [],
  album: null,
  items: [],
  index: -1,
  view: null, // "albums", "album", "shared", "memories", "audit"… once that view has rendered
  shared: null, // the share link that is open: { id, secret }
  favourites: null, // ids of the visitor's favourites, once loaded
  selecting: false,
  selected: new Set(),
  anchor: -1,
  busy: false,
  info: false,
  playing: false,
  pushedViewer: false,
  sort: "oldest", // see SORTS
};

const BULK_CHUNK = 100; // ids per move or delete request
const UPLOAD_CONCURRENCY = 3;
const SLIDE_MS = 4000;
const AUDIT_PAGE = 100;
const MAX_ZOOM = 8;
const TAP_ZOOM = 2.5; // a double tap or double click zooms this far in
const SORT_KEY = "pixel-sort";
const SORTS = [
  ["oldest", "Oldest first"],
  ["newest", "Newest first"],
  ["added", "Recently added"],
];
const AUDIT_EVENTS = [
  "visit",
  "sign_in",
  "sign_in_failed",
  "sign_in_denied",
  "sign_in_throttled",
  "sign_out",
  "view_album",
  "view_media",
  "view_memories",
  "view_timeline",
  "view_map",
  "search",
  "download",
  "download_album",
  "upload",
  "create_album",
  "update_album",
  "trash_album",
  "delete_album",
  "update_media",
  "correct_dates",
  "move_media",
  "trash_media",
  "delete_media",
  "restore_media",
  "purge_media",
  "purge_expired",
  "create_share",
  "revoke_share",
  "open_share",
  "view_shared_media",
  "share_denied",
  "access_denied",
];

// ------------------------------------------------------------------ helpers
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function api(path, options = {}) {
  const init = { credentials: "same-origin", ...options, headers: { "X-Pixel": "1", ...(options.headers || {}) } };
  if (init.json !== undefined) {
    init.body = JSON.stringify(init.json);
    init.headers["Content-Type"] = "application/json";
    delete init.json;
  }
  const response = await fetch(path, init);
  let payload = null;
  try {
    payload = await response.json();
  } catch (_) {
    payload = null;
  }
  if (!response.ok) throw new ApiError(response.status, (payload && payload.detail) || `Request failed (${response.status})`);
  return payload;
}

let toastTimer = null;
function toast(message, kind = "info") {
  const node = $("#toast");
  node.textContent = message;
  node.dataset.kind = kind;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (node.hidden = true), 4000);
}

function formatBytes(bytes) {
  if (!bytes && bytes !== 0) return "";
  const units = ["B", "KB", "MB", "GB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit ? 1 : 0)} ${units[unit]}`;
}

function formatDate(value) {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

// Cameras record their own clock time, often with no time zone: show it as it
// was, not converted to the viewer's time zone. Videos record UTC instead.
function formatTaken(value) {
  if (!value || value.endsWith("Z")) return formatDate(value);
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})/.exec(value);
  if (!match) return value;
  return new Date(`${match[0]}Z`).toLocaleString(undefined, { timeZone: "UTC" });
}

const clamp = (value, low, high) => Math.min(high, Math.max(low, value));

function plural(count, word) {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

function things(count) {
  return count === 1 ? "1 photo or video" : `${count} photos and videos`;
}

function chunked(list, size) {
  const chunks = [];
  for (let start = 0; start < list.length; start += size) chunks.push(list.slice(start, start + size));
  return chunks;
}

function isTyping(target) {
  return !!target && (target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName));
}

function decodePart(value) {
  try {
    return decodeURIComponent(value);
  } catch (_) {
    return value;
  }
}

// Where a photo or video is read from: "thumb", or "view" for what is shown full
// size. Visitors with a share link have their own addresses, and HEIC photos are
// shown as a JPEG preview because most browsers cannot display them.
function mediaUrl(item, what) {
  const id = encodeURIComponent(item.id);
  if (state.shared) return `/api/shared/${encodeURIComponent(state.shared.id)}/media/${id}/${what}`;
  if (what === "view") what = /^image\/hei[cf]$/.test(item.mime || "") ? "preview" : "original";
  return `/api/media/${id}/${what}`;
}

const access = () => (state.session && state.session.access) || {};

// ------------------------------------------------------------------ history
// Bumped on every navigation, so a slow response cannot replace a newer view.
let routeTicket = 0;
// The hash on screen. hashchange and popstate usually both fire for one navigation.
let routedHash = null;
// Set while closing the viewer with history.back(): a photo opened before the
// browser has gone back is opened once it has.
let viewerBack = null;

const albumHash = (id) => `#/album/${encodeURIComponent(id)}`;
const mediaHash = (albumId, mediaId) => `${albumHash(albumId)}/${encodeURIComponent(mediaId)}`;
const isMediaHash = () => /^#\/(?:album\/[^/]+|shared\/[^/]+\/[^/]+)\/[^/]+$/.test(location.hash);
const sharedHash = ({ id, secret }) => `#/shared/${encodeURIComponent(id)}/${encodeURIComponent(secret)}`;
// The link to the album on screen, whether it is opened by a member or through a share link.
const openHash = () => (state.shared ? sharedHash(state.shared) : state.album ? albumHash(state.album.id) : null);
const memoriesHash = (years) => (years ? `#/memories/${years}` : "#/memories");

function setHash(hash, replace = false) {
  if (location.hash !== hash) history[replace ? "replaceState" : "pushState"](null, "", hash);
  routedHash = location.hash;
}

function onNavigate() {
  if (location.hash !== routedHash) route();
}

function rerender() {
  state.view = null;
  return route();
}

// ------------------------------------------------------------------ session
function sessionIdentity(session) {
  return session && session.signed_in && session.user ? session.user.login : null;
}

async function loadSession(visit = false) {
  const session = await api(`/api/session${visit ? "?visit=1" : ""}`);
  const previous = state.session;
  const identityChanged = sessionIdentity(previous) !== sessionIdentity(session);
  const favouritesChanged = identityChanged || previous?.access?.can_write !== session.access?.can_write;
  if (favouritesChanged) {
    state.sessionGeneration += 1;
    state.favourites = null;
  }
  if (previous && identityChanged) clearUploadState();
  state.session = session;
  renderChrome();
  const current = state.items[state.index];
  if (favouritesChanged && current && !$("#lightbox").hidden) renderFavourite(current);
}

let sessionLoading = null;
function ensureSession() {
  if (!sessionLoading) {
    sessionLoading = loadSession(true).finally(() => (sessionLoading = null));
  }
  return sessionLoading;
}

function renderChrome() {
  const session = state.session;
  const badge = $("#repo-badge");
  badge.hidden = false;
  badge.textContent = `${session.access.private ? "🔒 " : ""}${session.repo}`;
  badge.title = session.access.private ? "Private repository" : "Public repository";
  document.querySelectorAll(".repo-name").forEach((node) => (node.textContent = session.repo));
  $("#signin-button").hidden = session.signed_in;
  $("#signout-button").hidden = !session.signed_in;
  $("#audit-link").hidden = !(session.signed_in && session.access.is_admin && session.audit_enabled);
  const chip = $("#user-chip");
  chip.hidden = !session.signed_in;
  chip.replaceChildren();
  if (session.signed_in) {
    chip.append(el("span", { text: `@${session.user.login}` }));
    chip.append(el("span", { class: "role", text: session.access.is_admin ? "admin" : session.access.can_write ? "editor" : "viewer" }));
  }
}

function openSignIn() {
  $("#signin-error").hidden = true;
  $("#token-input").value = "";
  $("#signin-dialog").showModal();
  $("#token-input").focus();
}

async function signIn(event) {
  event.preventDefault();
  const button = $("#signin-submit");
  button.disabled = true;
  try {
    await api("/api/login", { method: "POST", json: { token: $("#token-input").value } });
    clearUploadState();
    $("#token-input").value = "";
    $("#signin-dialog").close();
    await loadSession();
    toast(`Signed in as @${state.session.user.login}`);
    rerender();
  } catch (error) {
    const node = $("#signin-error");
    node.textContent = error.message;
    node.hidden = false;
  } finally {
    button.disabled = false;
  }
}

async function signOut() {
  await api("/api/logout", { method: "POST" }).catch(() => null);
  clearUploadState();
  await loadSession();
  toast("Signed out");
  setHash("#/");
  rerender();
}

// ------------------------------------------------------------------- views
function setView(...children) {
  $("#view").replaceChildren(...children.filter(Boolean));
}

function loading(text = "Loading…") {
  setView(el("p", { class: "muted center", text }));
}

function errorView(error) {
  if (error.status === 401) {
    setView(
      el(
        "section",
        { class: "empty" },
        el("div", { class: "empty-icon", text: "🔒" }),
        el("h1", { text: "This album is private" }),
        el("p", { class: "muted", text: `Only people with access to ${state.session.repo} on GitHub can see these photos and videos.` }),
        el("button", { class: "button", type: "button", onclick: openSignIn, text: "Sign in with GitHub" }),
      ),
    );
    return;
  }
  setView(
    el(
      "section",
      { class: "empty" },
      el("div", { class: "empty-icon", text: error.status === 403 ? "⛔" : "⚠️" }),
      el("h1", { text: error.status === 403 ? "No access" : "Something went wrong" }),
      el("p", { class: "muted", text: error.message }),
      el("a", { class: "button ghost", href: "#/", text: "Back to albums" }),
    ),
  );
}

async function showAlbums() {
  const ticket = routeTicket;
  loading();
  const { albums } = await api("/api/albums");
  if (ticket !== routeTicket) return;
  state.albums = albums;
  state.view = "albums";
  const header = el(
    "div",
    { class: "view-header" },
    el("h1", { text: "Albums" }),
    el(
      "div",
      { class: "header-actions" },
      access().can_write ? el("button", { class: "button", type: "button", onclick: () => openAlbumDialog(), text: "+ New album" }) : null,
    ),
  );
  if (!albums.length) {
    setView(
      header,
      libraryNav(false),
      el(
        "section",
        { class: "empty" },
        el("div", { class: "empty-icon", text: "🖼️" }),
        el("p", { class: "muted", text: access().can_write ? "Create your first album to start uploading photos and videos." : "No albums yet." }),
      ),
    );
    return;
  }
  const grid = el(
    "div",
    { class: "album-grid" },
    albums.map((album) =>
      el(
        "a",
        { class: "album-card", href: albumHash(album.id) },
        el(
          "div",
          { class: "album-cover" },
          album.cover
            ? el("img", { src: `/api/media/${encodeURIComponent(album.cover)}/thumb`, alt: "", loading: "lazy", onerror: (e) => e.target.remove() })
            : null,
        ),
        el(
          "div",
          { class: "album-meta" },
          el("h2", { text: album.title }),
          album.description ? el("p", { class: "muted", text: album.description }) : null,
          typeof album.count === "number" ? el("p", { class: "muted count", text: plural(album.count, "item") }) : null,
        ),
      ),
    ),
  );
  setView(header, libraryNav(true), grid);
}

// Links to everything beyond the albums that this visitor can open.
function libraryNav(hasAlbums) {
  const { can_write: canWrite, is_admin: isAdmin } = access();
  const links = [
    hasAlbums && ["timeline-link", "#/timeline", "🗓 Timeline"],
    hasAlbums && ["search-link", "#/search", "🔍 Search"],
    hasAlbums && ["memories-link", memoriesHash(), "✨ Memories"],
    hasAlbums && state.session.map_enabled && ["map-link", "#/map", "🗺 Map"],
    hasAlbums && canWrite && ["favourites-link", "#/favourites", "♥ Favourites"],
    canWrite && ["trash-link", "#/trash", "🗑 Trash"],
    isAdmin && state.session.sharing_enabled && ["shares-link", "#/shares", "🌐 Share links"],
    isAdmin && ["storage-link", "#/storage", "💾 Storage"],
  ].filter(Boolean);
  return links.length ? el("nav", { class: "chips library-nav", "aria-label": "Library" }, links.map(([id, href, text]) => el("a", { id, class: "chip", href, text }))) : null;
}

// Loads an album. A quiet refresh keeps the page (and any open viewer) in place.
async function showAlbum(id, quiet = false) {
  const ticket = routeTicket;
  if (!quiet) loading();
  const album = await api(`/api/albums/${encodeURIComponent(id)}`);
  if (ticket !== routeTicket) return;
  const viewing = $("#lightbox").hidden ? null : state.items[state.index];
  state.album = album;
  state.items = sortItems(album.items);
  state.anchor = -1;
  const present = new Set(album.items.map((item) => item.id));
  for (const selected of [...state.selected]) if (!present.has(selected)) state.selected.delete(selected);
  state.view = "album";
  renderAlbum();
  if (viewing) {
    const index = state.items.findIndex((item) => item.id === viewing.id);
    if (index < 0) closeLightbox();
    else {
      state.index = index;
      renderViewerText();
    }
  }
}

function renderAlbum() {
  const album = state.album;
  const items = state.items;
  const canWrite = access().can_write;
  if (!items.length) resetSelection();
  const active = document.activeElement;
  const focusedId = active && active.classList && active.classList.contains("tile") ? active.dataset.id : null;
  const header = el(
    "div",
    { class: "view-header" },
    el(
      "div",
      { class: "view-title" },
      el("a", { class: "back", href: "#/", text: "‹ Albums" }),
      el("h1", { text: album.title }),
      album.description ? el("p", { class: "muted", text: album.description }) : null,
    ),
    el(
      "div",
      { class: "header-actions" },
      items.length > 1 ? el("button", { id: "slideshow-button", class: "button ghost", type: "button", onclick: startSlideshow, text: "▶ Slideshow" }) : null,
      items.length ? el("button", { id: "select-button", class: "button ghost", type: "button", onclick: () => setSelecting(!state.selecting), text: "Select" }) : null,
      albumMenu(album, canWrite),
      canWrite ? el("label", { class: "button", for: "upload-input", text: "⬆ Upload" }) : null,
      canWrite
        ? el("input", { type: "file", id: "upload-input", accept: "image/*,video/*", multiple: true, hidden: true, onchange: onUploadInput })
        : null,
    ),
  );
  const content = items.length
    ? [
        el(
          "div",
          { class: "album-toolbar" },
          el("p", { class: "muted small", text: plural(items.length, "item") }),
          items.length > 1
            ? el(
                "select",
                { id: "sort-select", class: "sort-select", "aria-label": "Sort photos and videos", onchange: (event) => setSort(event.target.value) },
                SORTS.map(([value, label]) => el("option", { value, selected: value === state.sort, text: label })),
              )
            : null,
        ),
        el("div", { id: "media-grid", class: "media-grid" }, items.map((item, index) => tile(item, index))),
        selectionBar(canWrite),
      ]
    : [
        el(
          "section",
          { class: "empty drop-zone" },
          el("div", { class: "empty-icon", text: "📷" }),
          el("p", { class: "muted", text: canWrite ? "Upload photos and videos to fill this album — or drop or paste them here." : "This album is empty." }),
        ),
      ];
  setView(header, canWrite ? uploadPanel(album.id).section : null, ...content);
  updateSelection();
  if (canWrite) enableDrop();
  if (focusedId) {
    const node = document.querySelector(`.tile[data-id="${CSS.escape(focusedId)}"]`);
    if (node) node.focus({ preventScroll: true });
  }
}

function albumMenu(album, canWrite) {
  const entries = [
    el("button", { class: "menu-item", type: "button", onclick: () => shareLink(album.title, albumHash(album.id)), text: "🔗 Share link" }),
    state.items.length
      ? el("a", { class: "menu-item", href: `/api/albums/${encodeURIComponent(album.id)}/download`, download: "", text: "⬇ Download all (ZIP)" })
      : null,
    access().is_admin && state.session.sharing_enabled
      ? el("button", { class: "menu-item", type: "button", onclick: () => openShareDialog(album), text: "🌐 Share outside GitHub" })
      : null,
    canWrite ? el("button", { class: "menu-item", type: "button", onclick: () => openAlbumDialog(album), text: "✎ Edit album" }) : null,
    canWrite ? el("button", { class: "menu-item danger", type: "button", onclick: () => deleteAlbum(album), text: "🗑 Delete album" }) : null,
  ].filter(Boolean);
  return el(
    "details",
    { id: "album-menu", class: "menu" },
    el("summary", { class: "button ghost", "aria-label": "More album actions", title: "More album actions", text: "⋯" }),
    el("div", { class: "menu-list" }, entries),
  );
}

// ------------------------------------------------------------------ sorting
function savedSort() {
  try {
    const saved = localStorage.getItem(SORT_KEY);
    return SORTS.some(([value]) => value === saved) ? saved : "oldest";
  } catch (_) {
    return "oldest"; // storage can be off limits, as in some private windows
  }
}

// Treat camera times without an offset as UTC for sorting, regardless of the viewer's time zone.
function takenTime(item) {
  const taken = item.taken_at || "";
  const time = Date.parse(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(taken) ? `${taken}Z` : taken);
  return Number.isNaN(time) ? Date.parse(item.created_at || "") || 0 : time;
}

function sortItems(items) {
  const byId = (a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0); // ids follow the upload order
  const sorted = [...items];
  if (state.sort === "added") return sorted.sort((a, b) => byId(b, a));
  const direction = state.sort === "newest" ? -1 : 1;
  return sorted.sort((a, b) => direction * (takenTime(a) - takenTime(b) || byId(a, b)));
}

function setSort(value) {
  if (!SORTS.some(([key]) => key === value)) return;
  state.sort = value;
  try {
    localStorage.setItem(SORT_KEY, value);
  } catch (_) {
    // the order then lasts until the page is reloaded
  }
  if (state.view !== "album") return;
  state.items = sortItems(state.items);
  state.anchor = -1;
  renderAlbum();
  $("#sort-select").focus();
}

function closeMenus(event) {
  document.querySelectorAll("details.menu[open]").forEach((menu) => {
    if (!menu.contains(event.target)) menu.open = false;
    else if (event.target.closest(".menu-item")) setTimeout(() => (menu.open = false));
  });
}

function tileLabel(item) {
  if (state.selecting) return `Select ${item.title}`;
  return `${item.kind === "video" ? "Play video" : "View photo"} ${item.title}`;
}

function tile(item, index) {
  return el(
    "button",
    {
      class: `tile ${item.kind}`,
      type: "button",
      "aria-label": tileLabel(item),
      title: item.title,
      onclick: (event) => onTileClick(event, index),
      "data-id": item.id,
      "data-index": String(index),
    },
    item.has_thumb
      ? el("img", { src: mediaUrl(item, "thumb"), alt: item.title, loading: "lazy" })
      : el("span", { class: "placeholder", text: item.kind === "video" ? "🎬" : "🖼️" }),
    item.kind === "video" ? el("span", { class: "play", "aria-hidden": "true", text: "▶" }) : null,
    el("span", { class: "check", "aria-hidden": "true" }),
  );
}

function refreshTile(item) {
  const node = document.querySelector(`.tile[data-id="${CSS.escape(item.id)}"]`);
  if (!node) return;
  node.title = item.title;
  node.setAttribute("aria-label", tileLabel(item));
  const image = node.querySelector("img");
  if (image) image.alt = item.title;
}

// --------------------------------------------------------------- selection
function selectionBar(canWrite) {
  return el(
    "div",
    { id: "selection-bar", class: "selection-bar", role: "toolbar", "aria-label": "Selected photos and videos", hidden: true },
    el("span", { id: "selection-count", class: "selection-count", "aria-live": "polite" }),
    el("button", { id: "select-all", class: "button ghost", type: "button", onclick: toggleSelectAll, text: "Select all" }),
    el("span", { class: "spacer" }),
    el("button", { id: "selection-download", class: "button ghost", type: "button", "data-needs-selection": true, onclick: downloadSelection, text: "⬇ Download" }),
    canWrite
      ? el("button", { id: "selection-move", class: "button ghost", type: "button", "data-needs-selection": true, onclick: () => openMove(selectedIds()), text: "Move to…" })
      : null,
    canWrite
      ? el("button", { id: "selection-dates", class: "button ghost", type: "button", "data-needs-selection": true, onclick: () => openDates(selectedIds()), text: "🕑 Fix dates" })
      : null,
    canWrite
      ? el("button", { id: "selection-delete", class: "button danger", type: "button", "data-needs-selection": true, onclick: deleteSelection, text: "🗑 Delete" })
      : null,
    el("button", { class: "icon-button", type: "button", "aria-label": "Stop selecting", title: "Stop selecting", onclick: () => setSelecting(false), text: "✕" }),
  );
}

function selectedIds() {
  return state.items.filter((item) => state.selected.has(item.id)).map((item) => item.id);
}

function resetSelection() {
  state.selecting = false;
  state.selected.clear();
  state.anchor = -1;
}

function setSelecting(on) {
  if (on) state.selecting = true;
  else resetSelection();
  updateSelection();
}

function trashNote() {
  return `You can restore from the trash for ${plural(state.session.trash_days, "day")}.`;
}

function setBusy(on) {
  state.busy = on;
  updateSelection();
}

function updateSelection() {
  const grid = $("#media-grid");
  if (grid) {
    grid.classList.toggle("selecting", state.selecting);
    grid.querySelectorAll(".tile").forEach((node) => {
      const item = state.items[Number(node.dataset.index)];
      if (!item) return;
      const picked = state.selecting && state.selected.has(item.id);
      node.classList.toggle("selected", picked);
      if (state.selecting) node.setAttribute("aria-pressed", String(picked));
      else node.removeAttribute("aria-pressed");
      node.setAttribute("aria-label", tileLabel(item));
    });
  }
  const bar = $("#selection-bar");
  if (bar) {
    const count = state.selected.size;
    bar.hidden = !state.selecting;
    $("#selection-count").textContent = count ? `${count} selected` : "None selected";
    const all = $("#select-all");
    all.textContent = count && count === state.items.length ? "Select none" : "Select all";
    all.disabled = state.busy;
    bar.querySelectorAll("[data-needs-selection]").forEach((button) => (button.disabled = state.busy || !count));
  }
  const toggle = $("#select-button");
  if (toggle) toggle.textContent = state.selecting ? "Cancel" : "Select";
}

function onTileClick(event, index) {
  if (!state.selecting) {
    openLightbox(index);
    return;
  }
  const item = state.items[index];
  if (!item) return;
  if (event.shiftKey && state.anchor >= 0 && state.anchor < state.items.length) {
    const [from, to] = state.anchor < index ? [state.anchor, index] : [index, state.anchor];
    state.items.slice(from, to + 1).forEach((entry) => state.selected.add(entry.id));
  } else if (state.selected.has(item.id)) state.selected.delete(item.id);
  else state.selected.add(item.id);
  state.anchor = index;
  updateSelection();
}

function toggleSelectAll() {
  if (state.selected.size === state.items.length) state.selected.clear();
  else state.items.forEach((item) => state.selected.add(item.id));
  updateSelection();
}

function startDownload(url) {
  const link = el("a", { href: url, download: "", hidden: true });
  document.body.append(link);
  link.click();
  link.remove();
}

async function downloadSelection() {
  const ids = selectedIds();
  if (!ids.length || !state.album) return;
  let url = `/api/albums/${encodeURIComponent(state.album.id)}/download`;
  if (ids.length < state.items.length) {
    try {
      ({ url } = await api(url, { method: "POST", json: { ids } }));
    } catch (error) {
      toast(error.message, "error");
      return;
    }
  }
  startDownload(url);
  toast(`Downloading ${things(ids.length)} as a ZIP file…`);
}

// After a bulk change: leave select mode if it all worked and reload the album.
function refreshAfterBulk(albumId, finished) {
  if (state.view !== "album" || !state.album || state.album.id !== albumId) return Promise.resolve();
  if (finished) {
    if (!$("#lightbox").hidden) closeLightbox();
    setSelecting(false);
  }
  return showAlbum(albumId, true).catch(errorView);
}

async function deleteSelection() {
  const ids = selectedIds();
  if (!ids.length || state.busy || !state.album) return;
  const prompt = `Delete ${things(ids.length)} from “${state.album.title}”? ${trashNote()}`;
  if (!confirm(prompt)) return;
  const albumId = state.album.id;
  let done = 0;
  let deleted = 0;
  let failure = null;
  setBusy(true);
  try {
    for (const chunk of chunked(ids, BULK_CHUNK)) {
      if (ids.length > BULK_CHUNK) toast(`Deleting… ${done} of ${ids.length} done`);
      const result = await api(`/api/albums/${encodeURIComponent(albumId)}/media/delete`, { method: "POST", json: { ids: chunk } });
      done += chunk.length;
      deleted += result.deleted;
    }
  } catch (error) {
    failure = error;
  } finally {
    setBusy(false);
  }
  if (failure) toast(done ? `Deleted ${done} of ${ids.length}, then: ${failure.message}` : failure.message, "error");
  else toast(`Moved ${things(deleted)} to the trash`);
  await refreshAfterBulk(albumId, !failure);
}

// --------------------------------------------------------------------- move
let moveIds = [];
let moveSource = null;
let moving = false;

async function openMove(ids) {
  if (!ids.length || !state.album || moving) return;
  const source = state.album;
  let albums;
  try {
    ({ albums } = await api("/api/albums"));
  } catch (error) {
    toast(error.message, "error");
    return;
  }
  const others = albums.filter((album) => album.id !== source.id);
  if (!others.length) {
    toast("Create another album first, then move photos and videos into it.", "error");
    return;
  }
  moveIds = ids;
  moveSource = source;
  $("#move-target").replaceChildren(...others.map((album) => el("option", { value: album.id, text: album.title })));
  $("#move-summary").textContent = `Move ${things(ids.length)} out of “${source.title}”.`;
  $("#move-error").hidden = true;
  setMoveBusy(false);
  $("#move-dialog").showModal();
  $("#move-target").focus();
}

function setMoveBusy(on) {
  moving = on;
  const submit = $("#move-submit");
  submit.disabled = on;
  submit.textContent = on ? "Moving…" : "Move";
  $("#move-target").disabled = on;
  $("#move-dialog [data-close]").disabled = on;
  setBusy(on);
}

async function submitMove(event) {
  event.preventDefault();
  if (moving || !moveSource || !moveIds.length) return;
  const select = $("#move-target");
  const target = select.value;
  const targetTitle = select.selectedOptions[0] ? select.selectedOptions[0].textContent : "";
  const source = moveSource;
  const ids = moveIds;
  const summary = $("#move-summary");
  let done = 0;
  let moved = 0;
  $("#move-error").hidden = true;
  setMoveBusy(true);
  try {
    for (const chunk of chunked(ids, BULK_CHUNK)) {
      if (ids.length > BULK_CHUNK) summary.textContent = `Moving… ${done} of ${ids.length} done`;
      const result = await api(`/api/albums/${encodeURIComponent(source.id)}/media/move`, { method: "POST", json: { ids: chunk, album: target } });
      done += chunk.length;
      moved += result.moved;
    }
  } catch (error) {
    // Whatever was moved stays moved; a retry only sends the rest.
    moveIds = ids.slice(done);
    setMoveBusy(false);
    summary.textContent = `Move ${things(moveIds.length)} out of “${source.title}”.`;
    const node = $("#move-error");
    node.textContent = done ? `Moved ${done} of ${ids.length}, then: ${error.message}` : error.message;
    node.hidden = false;
    if (done) refreshAfterBulk(source.id, false);
    return;
  }
  setMoveBusy(false);
  $("#move-dialog").close();
  toast(`Moved ${things(moved)} to “${targetTitle}”`);
  refreshAfterBulk(source.id, true);
}

// ------------------------------------------------------------------ albums
let editingAlbum = null;

function openAlbumDialog(album = null) {
  editingAlbum = album;
  $("#album-error").hidden = true;
  $("#album-form").reset();
  $("#album-title").textContent = album ? "Edit album" : "New album";
  $("#album-submit").textContent = album ? "Save" : "Create";
  if (album) {
    $("#album-name").value = album.title;
    $("#album-description").value = album.description || "";
  }
  $("#album-dialog").showModal();
  $("#album-name").focus();
}

async function saveAlbum(event) {
  event.preventDefault();
  const button = $("#album-submit");
  const fields = { title: $("#album-name").value, description: $("#album-description").value };
  button.disabled = true;
  try {
    if (editingAlbum) {
      const updated = await api(`/api/albums/${encodeURIComponent(editingAlbum.id)}`, { method: "PATCH", json: fields });
      $("#album-dialog").close();
      toast("Album saved");
      if (state.view === "album" && state.album && state.album.id === updated.id) {
        Object.assign(state.album, updated);
        renderAlbum();
      }
    } else {
      const album = await api("/api/albums", { method: "POST", json: fields });
      $("#album-dialog").close();
      location.hash = albumHash(album.id);
    }
  } catch (error) {
    const node = $("#album-error");
    node.textContent = error.message;
    node.hidden = false;
  } finally {
    button.disabled = false;
  }
}

async function deleteAlbum(album) {
  const count = state.album && state.album.id === album.id ? state.items.length : 0;
  const prompt = count
    ? `Delete the album “${album.title}” and its ${things(count)}? ${trashNote()}`
    : `Delete the album “${album.title}”?`;
  if (!confirm(prompt)) return;
  try {
    const query = count ? "?with_media=true" : "";
    const result = await api(`/api/albums/${encodeURIComponent(album.id)}${query}`, { method: "DELETE" });
    toast(result.deleted ? `Album deleted, ${things(result.deleted)} moved to the trash` : "Album deleted");
    location.hash = "#/";
  } catch (error) {
    toast(error.message, "error");
  }
}

// ----------------------------------------------------------------- uploads
function withTimeout(promise, ms) {
  return Promise.race([promise, new Promise((resolve) => setTimeout(() => resolve(null), ms))]);
}

function canvasToJpeg(source, width, height) {
  const max = 480;
  const scale = Math.min(1, max / Math.max(width, height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(width * scale));
  canvas.height = Math.max(1, Math.round(height * scale));
  canvas.getContext("2d").drawImage(source, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve) => canvas.toBlob((blob) => resolve(blob), "image/jpeg", 0.82));
}

async function imageThumb(file) {
  const url = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.decoding = "async";
    image.src = url;
    await image.decode();
    return await canvasToJpeg(image, image.naturalWidth, image.naturalHeight);
  } catch (_) {
    return null; // e.g. HEIC outside Safari: the album shows a placeholder
  } finally {
    URL.revokeObjectURL(url);
  }
}

function videoThumb(file) {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(file);
    const video = document.createElement("video");
    const done = (value) => {
      URL.revokeObjectURL(url);
      video.removeAttribute("src");
      video.load();
      resolve(value);
    };
    video.muted = true;
    video.playsInline = true;
    video.preload = "auto";
    video.addEventListener("loadeddata", () => {
      const target = Number.isFinite(video.duration) ? Math.min(1, video.duration / 4) : 0;
      if (target > 0) video.currentTime = target;
      else canvasToJpeg(video, video.videoWidth, video.videoHeight).then(done, () => done(null));
    });
    video.addEventListener("seeked", () => canvasToJpeg(video, video.videoWidth, video.videoHeight).then(done, () => done(null)));
    video.addEventListener("error", () => done(null));
    video.src = url;
  });
}

async function makeThumb(file) {
  if (file.type.startsWith("video/")) return withTimeout(videoThumb(file), 8000);
  return withTimeout(imageThumb(file), 8000);
}

function send(albumId, file, thumb, onProgress, task) {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    form.append("file", file, file.name);
    if (thumb) form.append("thumb", thumb, "thumb.jpg");
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/albums/${encodeURIComponent(albumId)}/media`);
    xhr.setRequestHeader("X-Pixel", "1");
    xhr.upload.addEventListener("progress", (event) => event.lengthComputable && onProgress(event.loaded / event.total));
    xhr.addEventListener("load", () => {
      let payload = null;
      try {
        payload = JSON.parse(xhr.responseText);
      } catch (_) {
        payload = null;
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(payload);
      else reject(new ApiError(xhr.status, (payload && payload.detail) || `Upload failed (${xhr.status})`));
    });
    xhr.addEventListener("error", () => reject(new ApiError(0, "Network error")));
    xhr.addEventListener("abort", () => reject(new Error("Upload canceled")));
    task.abort = () => xhr.abort();
    xhr.send(form);
  });
}

// Uploads run a few at a time; each album keeps its own list of progress rows
// so leaving and coming back to an album still shows what is happening.
const FINAL_UPLOAD_ERRORS = [404, 413, 415, 422];
const uploadQueue = [];
const uploadPanels = new Map();
const uploadTasks = new WeakMap();
const uploadedSince = new Map();
const skippedSince = new Map(); // files the album already held
const activeUploadTasks = new Set();
let uploadsActive = 0;
let uploadSessionVersion = 0;

function isCurrentUploadTask(task) {
  return !task.cancelled && task.sessionVersion === uploadSessionVersion;
}

function clearUploadState() {
  uploadSessionVersion += 1;
  uploadQueue.length = 0;
  for (const task of activeUploadTasks) {
    task.cancelled = true;
    if (task.abort) task.abort();
  }
  activeUploadTasks.clear();
  for (const panel of uploadPanels.values()) panel.section.remove();
  uploadPanels.clear();
  uploadedSince.clear();
  skippedSince.clear();
}

function uploadPanel(albumId) {
  let panel = uploadPanels.get(albumId);
  if (!panel) {
    const list = el("ul", { id: "upload-progress", class: "upload-progress" });
    const summary = el("div", { class: "upload-summary", hidden: true });
    panel = { section: el("section", { id: "uploads", class: "uploads", "aria-label": "Uploads" }, list, summary), list, summary };
    uploadPanels.set(albumId, panel);
  }
  return panel;
}

function uploadProblem(file) {
  if (!/^(image|video)\//.test(file.type) && !/\.(heic|heif|mov|mp4|m4v|webm|3gp|avif)$/i.test(file.name)) return "Not a photo or video";
  const max = state.session.max_upload_bytes;
  if (max && file.size > max) return `Too large (max ${formatBytes(max)})`;
  return null;
}

function onUploadInput(event) {
  uploadFiles(event.target.files);
  event.target.value = ""; // so choosing the same file again uploads it again
}

function uploadFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length || !state.album) return;
  const albumId = state.album.id;
  const panel = uploadPanel(albumId);
  for (const file of files) {
    const bar = el("progress", { max: "1", value: "0" });
    const status = el("span", { class: "muted small status", text: "Waiting…" });
    const actions = el("span", { class: "row-actions" });
    const row = el("li", {}, el("span", { class: "name", title: file.name, text: file.name }), bar, status, actions);
    panel.list.append(row);
    const task = { file, albumId, row, bar, status, actions, retryable: true, sessionVersion: uploadSessionVersion };
    uploadTasks.set(row, task);
    const problem = uploadProblem(file);
    if (problem) failUpload(task, problem, false);
    else uploadQueue.push(task);
  }
  pumpUploads();
}

function pumpUploads() {
  while (uploadsActive < UPLOAD_CONCURRENCY && uploadQueue.length) {
    const task = uploadQueue.shift();
    if (!isCurrentUploadTask(task)) continue;
    uploadsActive += 1;
    activeUploadTasks.add(task);
    runUpload(task).finally(() => {
      uploadsActive -= 1;
      activeUploadTasks.delete(task);
      pumpUploads();
      if (!uploadsActive && !uploadQueue.length) uploadsIdle();
    });
  }
}

async function runUpload(task) {
  const { file, albumId, row, bar, status } = task;
  try {
    status.textContent = "Preparing…";
    const thumb = await makeThumb(file);
    if (!isCurrentUploadTask(task)) return;
    status.textContent = "Uploading…";
    const saved = await send(albumId, file, thumb, (fraction) => {
      if (!isCurrentUploadTask(task)) return;
      bar.value = fraction;
      if (fraction >= 1) status.textContent = "Saving to GitHub…";
    }, task);
    if (!isCurrentUploadTask(task)) return;
    bar.value = 1;
    row.classList.add("done");
    const duplicate = !!(saved && saved.duplicate);
    row.classList.toggle("duplicate", duplicate);
    status.textContent = duplicate ? "Already in this album ✓" : "Saved to GitHub ✓";
    const counts = duplicate ? skippedSince : uploadedSince;
    counts.set(albumId, (counts.get(albumId) || 0) + 1);
  } catch (error) {
    if (isCurrentUploadTask(task)) failUpload(task, error.message, !FINAL_UPLOAD_ERRORS.includes(error.status));
  } finally {
    task.abort = null;
  }
}

function failUpload(task, message, retryable) {
  task.status.textContent = message;
  task.retryable = retryable;
  task.row.classList.add("failed");
  task.actions.replaceChildren(
    ...[
      retryable ? el("button", { class: "link-button", type: "button", onclick: () => retryUploads([task]), text: "Retry" }) : null,
      el("button", { class: "icon-button small", type: "button", "aria-label": `Dismiss ${task.file.name}`, onclick: () => dismissUpload(task), text: "✕" }),
    ].filter(Boolean),
  );
  updateUploadSummary(task.albumId);
}

function failedUploads(albumId) {
  const panel = uploadPanels.get(albumId);
  if (!panel) return [];
  return Array.from(panel.list.querySelectorAll("li.failed"), (row) => uploadTasks.get(row)).filter(Boolean);
}

function retryUploads(tasks) {
  for (const task of tasks) {
    if (!isCurrentUploadTask(task) || !task.retryable || !task.row.classList.contains("failed")) continue;
    task.row.classList.remove("failed");
    task.actions.replaceChildren();
    task.status.textContent = "Waiting…";
    task.bar.value = 0;
    uploadQueue.push(task);
    updateUploadSummary(task.albumId);
  }
  pumpUploads();
}

function dismissUpload(task) {
  task.row.remove();
  updateUploadSummary(task.albumId);
}

function updateUploadSummary(albumId) {
  const panel = uploadPanels.get(albumId);
  if (!panel) return;
  const failed = failedUploads(albumId);
  panel.summary.hidden = failed.length < 2;
  if (panel.summary.hidden) return;
  panel.summary.replaceChildren(
    ...[
      el("span", { class: "muted small", text: `${plural(failed.length, "file")} not uploaded` }),
      failed.some((task) => task.retryable)
        ? el("button", { class: "link-button", type: "button", onclick: () => retryUploads(failedUploads(albumId)), text: "Retry failed" })
        : null,
      el("button", { class: "link-button", type: "button", onclick: () => failedUploads(albumId).forEach(dismissUpload), text: "Clear" }),
    ].filter(Boolean),
  );
}

async function uploadsIdle() {
  const counts = new Map(uploadedSince);
  const skipped = new Map(skippedSince);
  uploadedSince.clear();
  skippedSince.clear();
  const sum = (map) => [...map.values()].reduce((total, count) => total + count, 0);
  const total = sum(counts);
  const already = sum(skipped);
  if (!total && !already) return;
  if (!already) toast(`${plural(total, "file")} uploaded`);
  else if (total) toast(`${plural(total, "file")} uploaded, ${already} already in the album`);
  else toast(already === 1 ? "That file was already in the album" : `Those ${already} files were already in the album`);
  const albums = new Set([...counts.keys(), ...skipped.keys()]);
  const doneRows = [...albums].flatMap((albumId) => Array.from(uploadPanel(albumId).list.querySelectorAll("li.done")));
  const current = state.view === "album" && state.album && albums.has(state.album.id) ? state.album.id : null;
  if (current) {
    try {
      await showAlbum(current, true);
    } catch (error) {
      toast(`Uploaded, but the album could not be reloaded: ${error.message}`, "error");
      return;
    }
  }
  doneRows.forEach((row) => row.remove());
}

function warnUploads(event) {
  if (!uploadsActive && !uploadQueue.length) return;
  event.preventDefault();
  event.returnValue = "";
}

// Screenshots pasted from the clipboard usually arrive as "image.png".
function renamePasted(file, index, total) {
  if (file.name && !/^image\.\w+$/i.test(file.name)) return file;
  const now = new Date();
  const pad = (value) => String(value).padStart(2, "0");
  const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  const extension = (file.name.match(/\.(\w+)$/) || [])[1] || (file.type.split("/")[1] || "png").replace(/\W.*$/, "").replace(/^jpeg$/, "jpg");
  const suffix = total > 1 ? `-${index + 1}` : "";
  return new File([file], `pasted-${stamp}${suffix}.${extension}`, { type: file.type, lastModified: file.lastModified });
}

function onPaste(event) {
  if (state.view !== "album" || !state.album || !access().can_write) return;
  if (!$("#lightbox").hidden || document.querySelector("dialog[open]") || isTyping(event.target)) return;
  const files = Array.from((event.clipboardData && event.clipboardData.files) || []);
  if (!files.length) return;
  event.preventDefault();
  uploadFiles(files.map((file, index) => renamePasted(file, index, files.length)));
}

function enableDrop() {
  const view = $("#view");
  view.ondragover = (event) => {
    event.preventDefault();
    view.classList.add("dragging");
  };
  view.ondragleave = () => view.classList.remove("dragging");
  view.ondrop = (event) => {
    event.preventDefault();
    view.classList.remove("dragging");
    uploadFiles(event.dataTransfer.files);
  };
}

function disableDrop() {
  const view = $("#view");
  view.ondragover = view.ondragleave = view.ondrop = null;
}

// ---------------------------------------------------------------- lightbox
let infoEditing = null; // id of the item whose title and caption are being edited

function openLightbox(index, push = true) {
  const item = state.items[index];
  if (!item) return;
  if (viewerBack) {
    viewerBack.reopen = index;
    return;
  }
  const opening = $("#lightbox").hidden;
  state.index = index;
  $("#lightbox").hidden = false;
  document.body.classList.add("no-scroll");
  if (push && opening && openHash()) {
    setHash(`${openHash()}/${encodeURIComponent(item.id)}`);
    state.pushedViewer = true;
  }
  showInfoPanel();
  renderLightbox();
  if (opening) $("#lightbox-close").focus();
}

function closeLightbox(fromRoute = false) {
  stopSlideshow();
  resetZoom();
  const stage = $("#lightbox-stage");
  stage.querySelectorAll("video").forEach((video) => video.pause());
  stage.replaceChildren();
  stage.classList.remove("with-caption");
  $("#lightbox").hidden = true;
  document.body.classList.remove("no-scroll");
  infoEditing = null;
  const item = state.items[state.index];
  const tileNode = item && document.querySelector(`.tile[data-id="${CSS.escape(item.id)}"]`);
  if (tileNode) tileNode.focus();
  state.index = -1;
  if (!fromRoute && openHash() && isMediaHash()) {
    if (state.pushedViewer) {
      viewerBack = { reopen: null };
      history.back();
    } else setHash(openHash(), true);
  }
  state.pushedViewer = false;
}

// Makes the viewer match a link to a photo or video of the album on screen.
function syncViewer(mediaId) {
  const open = !$("#lightbox").hidden;
  if (!mediaId) {
    if (open) closeLightbox(true);
    return;
  }
  const index = state.items.findIndex((item) => item.id === mediaId);
  if (index < 0) {
    if (open) closeLightbox(true);
    toast("That photo or video is no longer in this album.", "error");
    setHash(openHash(), true);
    return;
  }
  if (!open) openLightbox(index, false);
  else if (index !== state.index) {
    state.index = index;
    renderLightbox();
  }
}

function step(delta) {
  if (!state.items.length || $("#lightbox").hidden) return;
  state.index = (state.index + delta + state.items.length) % state.items.length;
  if (openHash()) setHash(`${openHash()}/${encodeURIComponent(state.items[state.index].id)}`, true);
  renderLightbox();
}

function renderLightbox() {
  const item = state.items[state.index];
  if (!item) return closeLightbox();
  clearTimeout(slideTimer);
  infoEditing = null;
  resetZoom();
  const stage = $("#lightbox-stage");
  stage.querySelectorAll("video").forEach((video) => video.pause());
  let media;
  if (item.kind === "video") {
    media = el("video", {
      src: mediaUrl(item, "view"),
      controls: true,
      autoplay: true,
      playsinline: true,
      preload: "metadata",
      poster: item.has_thumb ? mediaUrl(item, "thumb") : null,
      "aria-label": item.title,
    });
    media.addEventListener("error", () => {
      toast(state.shared ? "This video cannot be played through a share link in this browser." : "This video format cannot be played in this browser — use Download.", "error");
      if (state.playing && media.isConnected) slideAfter(SLIDE_MS);
    });
    media.addEventListener("ended", () => state.playing && media.isConnected && slideAfter(600));
  } else {
    media = el("img", { src: mediaUrl(item, "view"), alt: item.title });
    media.addEventListener("load", () => state.playing && media.isConnected && slideAfter(SLIDE_MS));
    media.addEventListener("error", () => {
      if (item.has_thumb && !media.dataset.fallback) {
        media.dataset.fallback = "1";
        media.src = mediaUrl(item, "thumb");
        toast(state.shared ? "This photo can only be shown small here." : "This photo format cannot be shown here — use Download for the original.", "error");
      } else if (state.playing && media.isConnected) slideAfter(SLIDE_MS);
    });
  }
  stage.replaceChildren(media);
  renderViewerText();
  scheduleSlide();
}

// Updates everything around the photo or video without reloading it.
function renderViewerText() {
  const item = state.items[state.index];
  if (!item) return;
  const id = encodeURIComponent(item.id);
  $("#lightbox-caption").textContent = [item.title, formatBytes(item.size), `${state.index + 1}/${state.items.length}`].filter(Boolean).join(" · ");
  const stage = $("#lightbox-stage");
  const media = stage.querySelector("img, video");
  if (media && media.tagName === "IMG") media.alt = item.title;
  else if (media) media.setAttribute("aria-label", item.title);
  let caption = stage.querySelector(".media-caption");
  if (item.description) {
    if (!caption) {
      caption = el("p", { id: "lightbox-description", class: "media-caption" });
      stage.append(caption);
    }
    caption.textContent = item.description;
  } else if (caption) caption.remove();
  stage.classList.toggle("with-caption", !!item.description);
  const download = $("#lightbox-download");
  download.href = `/api/media/${id}/download`;
  download.setAttribute("download", item.filename || "");
  $("#lightbox-share").setAttribute("aria-label", `Share a link to this ${item.kind === "video" ? "video" : "photo"}`);
  // A share link only shows an album: nothing to download, share on or change.
  const guest = !!state.shared;
  download.hidden = guest;
  $("#lightbox-share").hidden = guest;
  $("#lightbox-info-toggle").hidden = guest;
  $("#lightbox-delete").hidden = guest || !access().can_write;
  renderFavourite(item);
  const multiple = state.items.length > 1;
  $("#lightbox-prev").hidden = !multiple;
  $("#lightbox-next").hidden = !multiple;
  $("#lightbox-play").hidden = !multiple;
  updatePlayButton();
  if (state.info && infoEditing !== item.id) renderInfo();
}

async function deleteCurrent() {
  const item = state.items[state.index];
  if (!item || !confirm(`Delete “${item.title}” from the album? ${trashNote()}`)) return;
  try {
    await api(`/api/media/${encodeURIComponent(item.id)}`, { method: "DELETE" });
    const albumId = state.album.id;
    closeLightbox();
    toast("Moved to the trash");
    showAlbum(albumId, true).catch(errorView);
  } catch (error) {
    toast(error.message, "error");
  }
}

// A swipe steps through the album, unless the photo is zoomed in when it
// starts (a drag then pans it) or a second finger joins in (a pinch).
function setupSwipe() {
  const stage = $("#lightbox-stage");
  let startX = null;
  stage.addEventListener("pointerdown", (event) => {
    startX = event.pointerType !== "mouse" && event.isPrimary && zoom.scale === 1 ? event.clientX : null;
  });
  stage.addEventListener("pointerup", (event) => {
    if (startX === null || !event.isPrimary) return;
    const delta = event.clientX - startX;
    startX = null;
    if (Math.abs(delta) > 60) step(delta < 0 ? 1 : -1);
  });
  stage.addEventListener("pointercancel", () => (startX = null));
}

// ------------------------------------------------------------------- zoom
// Photos zoom with a double tap or double click, a pinch, ctrl + wheel (which
// is how most browsers report a trackpad pinch; Safari on a Mac sends gesture
// events) and the + - 0 keys. Once zoomed in, a drag or the wheel pans. The
// zoom lives in a CSS transform on the image.
const zoom = {
  scale: 1,
  x: 0,
  y: 0,
  pointers: new Map(),
  pinch: null,
  pan: null,
  press: null,
  tap: null,
  pointerType: null,
  gesture: null, // the scale a Safari trackpad pinch started from
};

function zoomImage() {
  return $("#lightbox").hidden ? null : $("#lightbox-stage").querySelector("img");
}

// The image's box without the zoom transform, and the stage it must cover.
function zoomBase(image) {
  const stage = image.parentElement;
  const rect = stage.getBoundingClientRect();
  return {
    left: rect.left + image.offsetLeft - stage.offsetLeft,
    top: rect.top + image.offsetTop - stage.offsetTop,
    width: image.offsetWidth,
    height: image.offsetHeight,
    stage: rect,
  };
}

function applyZoom(image, animate) {
  image.classList.toggle("zoomed", zoom.scale > 1);
  image.classList.toggle("gesturing", !animate);
  image.style.transform = zoom.scale > 1 ? `translate(${zoom.x}px, ${zoom.y}px) scale(${zoom.scale})` : "";
}

// Keeps a zoomed photo covering the stage where it is larger than the stage,
// and inside the stage where it is smaller.
function clampZoom(image, base = zoomBase(image)) {
  if (zoom.scale <= 1) {
    zoom.scale = 1;
    zoom.x = zoom.y = 0;
    return;
  }
  const fit = (offset, start, end, origin, size) => {
    const first = start - origin;
    const last = end - origin - size * zoom.scale;
    return clamp(offset, Math.min(first, last), Math.max(first, last));
  };
  zoom.x = fit(zoom.x, base.stage.left, base.stage.right, base.left, base.width);
  zoom.y = fit(zoom.y, base.stage.top, base.stage.bottom, base.top, base.height);
}

// Zooms to `scale`, keeping the part of the photo under (x, y) where it is.
function zoomAt(image, scale, x, y, animate = true) {
  const base = zoomBase(image);
  const u = (x - base.left - zoom.x) / zoom.scale;
  const v = (y - base.top - zoom.y) / zoom.scale;
  const target = clamp(scale, 1, MAX_ZOOM);
  zoom.scale = target < 1.02 ? 1 : target;
  zoom.x = x - base.left - u * zoom.scale;
  zoom.y = y - base.top - v * zoom.scale;
  clampZoom(image, base);
  applyZoom(image, animate);
  if (zoom.scale > 1) stopSlideshow();
}

// Zooms around the middle of the stage, for the keyboard.
function zoomCentered(scale) {
  const image = zoomImage();
  if (!image) return;
  const { stage } = zoomBase(image);
  zoomAt(image, scale, (stage.left + stage.right) / 2, (stage.top + stage.bottom) / 2);
}

function resetZoom() {
  Object.assign(zoom, { scale: 1, x: 0, y: 0, pinch: null, pan: null, press: null, tap: null, pointerType: null, gesture: null });
  zoom.pointers.clear();
  const image = zoomImage();
  if (image) applyZoom(image, false);
}

function startPinch(image) {
  const [a, b] = [...zoom.pointers.values()];
  const base = zoomBase(image);
  const middle = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
  zoom.pinch = {
    distance: Math.hypot(a.x - b.x, a.y - b.y) || 1,
    scale: zoom.scale,
    // The point of the unzoomed photo between the fingers, which stays between them.
    u: (middle.x - base.left - zoom.x) / zoom.scale,
    v: (middle.y - base.top - zoom.y) / zoom.scale,
  };
  zoom.pan = zoom.press = null;
  stopSlideshow();
}

function onZoomPointerDown(event) {
  const image = zoomImage();
  if (!image || event.target !== image || (event.pointerType === "mouse" && event.button !== 0)) return;
  zoom.pointerType = event.pointerType;
  if (event.pointerType === "mouse") zoom.tap = null;
  zoom.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  try {
    image.setPointerCapture(event.pointerId);
  } catch (_) {
    // nothing to capture, as with synthetic pointers
  }
  if (zoom.pointers.size === 2) startPinch(image);
  else if (zoom.pointers.size === 1) {
    zoom.press = { x: event.clientX, y: event.clientY, moved: false };
    zoom.pan = zoom.scale > 1 ? { x: event.clientX - zoom.x, y: event.clientY - zoom.y } : null;
  }
}

function onZoomPointerMove(event) {
  const image = zoomImage();
  if (!image || !zoom.pointers.has(event.pointerId)) return;
  zoom.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  if (zoom.press && Math.hypot(event.clientX - zoom.press.x, event.clientY - zoom.press.y) > 10) zoom.press.moved = true;
  if (zoom.pinch && zoom.pointers.size >= 2) {
    const [a, b] = [...zoom.pointers.values()];
    const base = zoomBase(image);
    zoom.scale = clamp((zoom.pinch.scale * Math.hypot(a.x - b.x, a.y - b.y)) / zoom.pinch.distance, 1, MAX_ZOOM);
    zoom.x = (a.x + b.x) / 2 - base.left - zoom.pinch.u * zoom.scale;
    zoom.y = (a.y + b.y) / 2 - base.top - zoom.pinch.v * zoom.scale;
    clampZoom(image, base);
    applyZoom(image, false);
  } else if (zoom.pan) {
    zoom.x = event.clientX - zoom.pan.x;
    zoom.y = event.clientY - zoom.pan.y;
    clampZoom(image);
    applyZoom(image, false);
  }
}

function onZoomPointerUp(event) {
  if (!zoom.pointers.delete(event.pointerId)) return;
  const image = zoomImage();
  if (!image) return;
  if (zoom.pinch) {
    if (zoom.pointers.size >= 2) return;
    zoom.pinch = null;
    if (zoom.scale < 1.02) {
      zoom.scale = 1;
      zoom.x = zoom.y = 0;
    }
    // The finger still down carries on as a pan.
    const [rest] = zoom.pointers.values();
    zoom.pan = rest && zoom.scale > 1 ? { x: rest.x - zoom.x, y: rest.y - zoom.y } : null;
    applyZoom(image, !rest);
    return;
  }
  const press = zoom.press;
  zoom.pan = zoom.press = null;
  applyZoom(image, true);
  if (event.type !== "pointerup" || event.pointerType === "mouse" || !press || press.moved || zoom.pointers.size) return;
  const tap = zoom.tap;
  if (tap && event.timeStamp - tap.time < 300 && Math.hypot(event.clientX - tap.x, event.clientY - tap.y) < 30) {
    zoom.tap = null;
    zoomAt(image, zoom.scale > 1 ? 1 : TAP_ZOOM, event.clientX, event.clientY);
  } else zoom.tap = { time: event.timeStamp, x: event.clientX, y: event.clientY };
}

function onZoomDoubleClick(event) {
  const image = zoomImage();
  const pointerType = event.pointerType || zoom.pointerType;
  if (!image || event.target !== image || (pointerType && pointerType !== "mouse") || event.sourceCapabilities?.firesTouchEvents) return;
  zoomAt(image, zoom.scale > 1 ? 1 : TAP_ZOOM, event.clientX, event.clientY);
}

function onZoomWheel(event) {
  const image = zoomImage();
  if (!image) return;
  const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 400 : 1; // lines, pages, pixels
  if (event.ctrlKey) {
    event.preventDefault();
    zoomAt(image, zoom.scale * Math.exp(-clamp(event.deltaY * unit, -25, 25) * 0.01), event.clientX, event.clientY, false);
  } else if (zoom.scale > 1) {
    event.preventDefault();
    zoom.x -= event.deltaX * unit;
    zoom.y -= event.deltaY * unit;
    clampZoom(image);
    applyZoom(image, false);
  }
}

// Safari on a Mac reports a trackpad pinch as gesture events, whose scale is
// the pinch's so far.
function onZoomGesture(event) {
  const image = zoomImage();
  if (!image) return;
  event.preventDefault(); // or Safari zooms the whole page
  if (event.type === "gesturestart") zoom.gesture = zoom.scale;
  else if (event.type === "gestureend") zoom.gesture = null;
  else if (zoom.gesture) zoomAt(image, zoom.gesture * event.scale, event.clientX, event.clientY, false);
}

function setupZoom() {
  const stage = $("#lightbox-stage");
  stage.addEventListener("pointerdown", onZoomPointerDown);
  stage.addEventListener("pointermove", onZoomPointerMove);
  stage.addEventListener("pointerup", onZoomPointerUp);
  stage.addEventListener("pointercancel", onZoomPointerUp);
  stage.addEventListener("dblclick", onZoomDoubleClick);
  stage.addEventListener("wheel", onZoomWheel, { passive: false });
  // Touch screens send gesture events too, alongside the pointers that already
  // zoom the photo, so only a computer without one listens to them.
  if (!navigator.maxTouchPoints) {
    for (const type of ["gesturestart", "gesturechange", "gestureend"]) stage.addEventListener(type, onZoomGesture);
  }
  stage.addEventListener("dragstart", (event) => event.target.tagName === "IMG" && event.preventDefault());
  // A resized window or an opened details panel changes the room the photo has.
  new ResizeObserver(() => {
    const image = zoomImage();
    if (image && zoom.scale > 1) {
      clampZoom(image);
      applyZoom(image, false);
    }
  }).observe(stage);
}

// ------------------------------------------------------------------ sharing
// Phones and tablets open the share sheet; elsewhere the link is copied.
async function shareLink(title, hash) {
  const url = new URL(hash, location.href).href;
  if (navigator.share && matchMedia("(pointer: coarse)").matches) {
    try {
      await navigator.share({ title, url });
      return;
    } catch (error) {
      if (error && error.name === "AbortError") return; // the visitor closed the share sheet
    }
  }
  if (!(await copyText(url))) {
    toast(`Could not copy the link: ${url}`, "error");
    return;
  }
  const session = state.session || {};
  toast(access().private ? `Link copied — only people with access to ${session.repo} can open it` : "Link copied");
}

async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (_) {
    // try the older way below
  }
  const focused = document.activeElement;
  const field = el("textarea", { class: "offscreen", readonly: true, "aria-hidden": "true", tabindex: "-1" });
  field.value = text;
  document.body.append(field);
  field.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } catch (_) {
    copied = false;
  }
  field.remove();
  if (focused && focused.focus) focused.focus({ preventScroll: true });
  return copied;
}

function shareCurrent() {
  const item = state.items[state.index];
  if (item && state.album) shareLink(item.title, mediaHash(state.album.id, item.id));
}

// ------------------------------------------------------------- info panel
function showInfoPanel() {
  $("#lightbox-info").hidden = !state.info || !!state.shared;
  const toggle = $("#lightbox-info-toggle");
  toggle.setAttribute("aria-expanded", String(state.info));
  toggle.classList.toggle("active", state.info);
}

function toggleInfo() {
  if (state.shared) return;
  state.info = !state.info;
  infoEditing = null;
  showInfoPanel();
  if (state.info) renderInfo();
}

function renderInfo() {
  const item = state.items[state.index];
  const panel = $("#lightbox-info");
  infoEditing = null;
  if (!item) {
    panel.replaceChildren();
    return;
  }
  const canWrite = access().can_write;
  const isCover = !!state.album && state.album.cover === item.id;
  const facts = [
    ["Taken", formatTaken(item.taken_at) + (item.taken_corrected ? " (corrected)" : "")],
    ["Camera", item.camera],
    ["File", item.filename],
    ["Type", item.mime || item.kind],
    ["Size", formatBytes(item.size)],
    ["Uploaded by", item.uploaded_by ? `@${item.uploaded_by}` : ""],
    ["Uploaded", formatDate(item.created_at)],
  ].filter(([, value]) => value);
  panel.replaceChildren(
    ...[
      el("h2", { id: "info-heading", text: item.title }),
      item.description
        ? el("p", { class: "info-description", text: item.description })
        : canWrite
          ? el("p", { class: "info-description muted", text: "No caption yet." })
          : null,
      el("dl", { class: "info-list" }, facts.flatMap(([term, value]) => [el("dt", { text: term }), el("dd", { text: value })])),
      canWrite
        ? el(
            "div",
            { class: "info-actions" },
            el("button", { id: "info-edit", class: "button ghost", type: "button", onclick: editInfo, text: "✎ Edit title & caption" }),
            el("button", { id: "info-cover", class: "button ghost", type: "button", disabled: isCover, onclick: setCover, text: isCover ? "★ Album cover" : "☆ Set as album cover" }),
            el("button", { id: "info-move", class: "button ghost", type: "button", onclick: () => openMove([item.id]), text: "Move to…" }),
            el("button", { id: "info-dates", class: "button ghost", type: "button", onclick: () => openDates([item.id]), text: "🕑 Fix date taken" }),
          )
        : null,
    ].filter(Boolean),
  );
}

function editInfo() {
  const item = state.items[state.index];
  if (!item) return;
  infoEditing = item.id;
  const title = el("input", { id: "info-title-input", name: "title", maxlength: "120", required: true, value: item.title });
  const description = el("textarea", { id: "info-description-input", name: "description", maxlength: "1000", rows: "4" });
  description.value = item.description || "";
  const error = el("p", { class: "error", role: "alert", hidden: true });
  const save = el("button", { id: "info-save", class: "button", type: "submit", text: "Save" });
  const form = el(
    "form",
    { class: "info-form", onsubmit: (event) => saveInfo(event, item.id, { title, description, error, save }) },
    el("label", { for: "info-title-input", text: "Title" }),
    title,
    el("label", { for: "info-description-input", text: "Caption" }),
    description,
    error,
    el("div", { class: "actions" }, el("button", { class: "button ghost", type: "button", onclick: renderInfo, text: "Cancel" }), save),
  );
  $("#lightbox-info").replaceChildren(form);
  title.focus();
}

async function saveInfo(event, mediaId, form) {
  event.preventDefault();
  form.save.disabled = true;
  form.error.hidden = true;
  try {
    const updated = await api(`/api/media/${encodeURIComponent(mediaId)}`, {
      method: "PATCH",
      json: { title: form.title.value, description: form.description.value },
    });
    const index = state.items.findIndex((item) => item.id === mediaId);
    if (index >= 0) {
      state.items[index] = { ...state.items[index], ...updated };
      refreshTile(state.items[index]);
    }
    toast("Saved");
    if (infoEditing === mediaId) infoEditing = null;
    if (!$("#lightbox").hidden && index === state.index) renderViewerText();
  } catch (error) {
    form.error.textContent = error.message;
    form.error.hidden = false;
    form.save.disabled = false;
  }
}

async function setCover() {
  const item = state.items[state.index];
  if (!item || !state.album) return;
  const button = $("#info-cover");
  if (button) button.disabled = true;
  try {
    const updated = await api(`/api/albums/${encodeURIComponent(state.album.id)}`, { method: "PATCH", json: { cover: item.id } });
    if (state.view === "album" && state.album && state.album.id === updated.id) Object.assign(state.album, updated);
    toast("Album cover updated");
  } catch (error) {
    toast(error.message, "error");
  }
  if (state.info && infoEditing === null && !$("#lightbox").hidden) renderInfo();
}

// --------------------------------------------------------------- slideshow
// Plays the album once from the start: photos stay up for SLIDE_MS, videos
// play to the end. It stops at the last item rather than looping, because
// every slide is a GitHub request (and a "view" in the visitor log).
let slideTimer = null;
let wakeLock = null;

function startSlideshow() {
  if (!state.items.length) return;
  setSelecting(false);
  state.playing = true;
  requestWakeLock();
  openLightbox(0);
}

function toggleSlideshow() {
  if (state.playing) {
    stopSlideshow();
    return;
  }
  state.playing = true;
  requestWakeLock();
  updatePlayButton();
  if (state.index >= state.items.length - 1) step(1);
  else scheduleSlide();
}

function stopSlideshow() {
  state.playing = false;
  clearTimeout(slideTimer);
  releaseWakeLock();
  updatePlayButton();
}

function updatePlayButton() {
  const button = $("#lightbox-play");
  button.textContent = state.playing ? "⏸" : "▶";
  button.setAttribute("aria-label", state.playing ? "Pause slideshow" : "Play slideshow");
  button.classList.toggle("active", state.playing);
}

function slideAfter(ms) {
  clearTimeout(slideTimer);
  slideTimer = setTimeout(advanceSlide, ms);
}

function scheduleSlide() {
  clearTimeout(slideTimer);
  if (!state.playing) return;
  const media = $("#lightbox-stage").querySelector("img, video");
  if (!media) return;
  if (media.tagName === "VIDEO") {
    const started = media.play();
    if (started)
      started.catch(() => {
        if (!state.playing || !media.isConnected) return;
        media.muted = true; // browsers may refuse to autoplay sound
        media.play().catch(() => state.playing && media.isConnected && slideAfter(SLIDE_MS));
      });
  } else if (media.complete) slideAfter(SLIDE_MS); // otherwise the load event schedules it
}

function advanceSlide() {
  if (!state.playing || $("#lightbox").hidden) return;
  if (state.index >= state.items.length - 1) {
    stopSlideshow();
    toast("End of slideshow");
    return;
  }
  step(1);
}

async function requestWakeLock() {
  if (!("wakeLock" in navigator) || wakeLock) return;
  try {
    const lock = await navigator.wakeLock.request("screen");
    if (!state.playing) {
      lock.release().catch(() => null);
      return;
    }
    wakeLock = lock;
    lock.addEventListener("release", () => {
      if (wakeLock === lock) wakeLock = null;
    });
  } catch (_) {
    wakeLock = null;
  }
}

function releaseWakeLock() {
  if (wakeLock) wakeLock.release().catch(() => null);
  wakeLock = null;
}

// ---------------------------------------------------------------- memories
const MAX_YEARS_BACK = 9999;

function pad2(value) {
  return String(value).padStart(2, "0");
}

// The viewer's own calendar day, as YYYY-MM-DD.
function localDay(date) {
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
}

// Formats a YYYY-MM-DD day without moving it into another time zone.
function formatDay(day, options) {
  return new Date(`${day}T12:00:00Z`).toLocaleDateString(undefined, { timeZone: "UTC", ...options });
}

function yearsAgo(years) {
  return years === 1 ? "1 year ago" : `${years} years ago`;
}

function isLeapYear(year) {
  return (year % 4 === 0 && year % 100 !== 0) || year % 400 === 0;
}

// Whether a memory from `day` falls on `today`; 29 February counts on 28 February in other years.
function onThisDay(day, today) {
  const date = day.slice(5);
  const now = today.slice(5);
  return date === now || (date === "02-29" && now === "02-28" && !isLeapYear(Number(today.slice(0, 4))));
}

function memoryTile(item) {
  const label = `${item.kind === "video" ? "Play video" : "View photo"} ${item.title} from ${item.album_title || "an album"}`;
  return el(
    "a",
    { class: `tile memory ${item.kind}`, href: mediaHash(item.album, item.id), "aria-label": label, title: `${item.title} · ${item.album_title}`, "data-id": item.id },
    item.has_thumb
      ? el("img", { src: mediaUrl(item, "thumb"), alt: item.title, loading: "lazy" })
      : el("span", { class: "placeholder", text: item.kind === "video" ? "🎬" : "🖼️" }),
    item.kind === "video" ? el("span", { class: "play", "aria-hidden": "true", text: "▶" }) : null,
  );
}

// One group per year, the most recent first.
function memoryGroups(items, year, sameDay) {
  const byYear = new Map();
  for (const item of items) {
    const itemYear = Number(item.memory_date.slice(0, 4));
    if (!byYear.has(itemYear)) byYear.set(itemYear, []);
    byYear.get(itemYear).push(item);
  }
  return [...byYear.entries()]
    .sort((a, b) => b[0] - a[0])
    .map(([itemYear, list]) => {
      const when = sameDay
        ? formatDay(list[0].memory_date, { day: "numeric", month: "long", year: "numeric" })
        : formatDay(`${list[0].memory_date.slice(0, 7)}-01`, { month: "long", year: "numeric" });
      return el(
        "div",
        { class: "memory-group", "data-years": String(year - itemYear) },
        el("h3", {}, el("span", { text: yearsAgo(year - itemYear) }), el("span", { class: "muted", text: ` · ${when}` })),
        el("div", { class: "media-grid" }, list.map(memoryTile)),
      );
    });
}

function yearsPicker(available, years) {
  const input = el("input", { id: "memory-years", name: "years", type: "number", min: "1", max: String(MAX_YEARS_BACK), step: "1", inputmode: "numeric", value: years ? String(years) : "", placeholder: "Any" });
  const chip = (value, text) =>
    el("a", { class: `chip${value === years ? " active" : ""}`, href: memoriesHash(value), "aria-current": value === years ? "page" : null, text });
  return el(
    "div",
    { class: "memory-years" },
    el("nav", { class: "chips", "aria-label": "Years with memories" }, chip(null, "All years"), available.map((value) => chip(value, yearsAgo(value)))),
    el(
      "form",
      {
        class: "years-form",
        onsubmit: (event) => {
          event.preventDefault();
          const value = Number(input.value);
          if (input.value === "" || value === 0) location.hash = memoriesHash();
          else if (Number.isInteger(value) && value >= 1 && value <= MAX_YEARS_BACK) location.hash = memoriesHash(value);
          else toast(`Years back must be a whole number from 1 to ${MAX_YEARS_BACK}.`, "error");
        },
      },
      el("label", { for: "memory-years", text: "Years back" }),
      input,
      el("button", { id: "memory-years-show", class: "button ghost", type: "submit", text: "Show" }),
    ),
  );
}

async function showMemories(years) {
  const ticket = routeTicket;
  loading();
  const now = new Date();
  const today = localDay(now);
  const params = new URLSearchParams({ date: today, offset: String(-now.getTimezoneOffset()) });
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (timezone) params.set("timezone", timezone);
  const { items } = await api(`/api/memories?${params}`);
  if (ticket !== routeTicket) return;
  state.view = "memories";
  const year = Number(today.slice(0, 4));
  const age = (item) => year - Number(item.memory_date.slice(0, 4));
  const available = [...new Set(items.map(age))].sort((a, b) => a - b);
  const shown = years ? items.filter((item) => age(item) === years) : items;
  const day = shown.filter((item) => onThisDay(item.memory_date, today));
  const month = shown.filter((item) => !onThisDay(item.memory_date, today));
  const dayName = formatDay(today, { day: "numeric", month: "long" });
  const monthName = formatDay(today, { month: "long" });
  const header = el(
    "div",
    { class: "view-header" },
    el(
      "div",
      { class: "view-title" },
      el("a", { class: "back", href: "#/", text: "‹ Albums" }),
      el("h1", { text: years ? `Memories · ${yearsAgo(years)}` : "Memories" }),
      el("p", { class: "muted", text: years ? `${dayName} and the rest of ${monthName} ${year - years}.` : `${dayName} and the rest of ${monthName} in earlier years.` }),
    ),
  );
  const section = (id, title, list, sameDay, empty) =>
    el(
      "section",
      { id, class: "memories", "aria-labelledby": `${id}-title` },
      el("h2", { id: `${id}-title`, text: title }),
      list.length ? memoryGroups(list, year, sameDay) : el("p", { class: "muted small", text: empty }),
    );
  setView(
    header,
    yearsPicker(available, years),
    section("on-this-day", "On this day", day, true, years ? `Nothing from ${dayName} ${yearsAgo(years)}.` : `Nothing from ${dayName} in earlier years yet.`),
    section("this-month", "This month", month, false, years ? `Nothing else from ${monthName} ${yearsAgo(years)}.` : `Nothing else from ${monthName} in earlier years yet.`),
  );
}

// ----------------------------------------------------------------- library
function libraryHeader(title, text, ...actions) {
  return el(
    "div",
    { class: "view-header" },
    el("div", { class: "view-title" }, el("a", { class: "back", href: "#/", text: "‹ Albums" }), el("h1", { text: title }), text ? el("p", { class: "muted", text }) : null),
    actions.some(Boolean) ? el("div", { class: "header-actions" }, actions) : null,
  );
}

function emptyView(icon, text) {
  return el("section", { class: "empty" }, el("div", { class: "empty-icon", text: icon }), el("p", { class: "muted", text }));
}

// The month a photo or video belongs to: by the camera's own clock when it has
// one, and otherwise (video and upload times are UTC) in the visitor's time zone.
function monthOf(item) {
  const taken = item.taken_at || "";
  if (/^\d{4}-\d{2}/.test(taken) && !taken.endsWith("Z")) return taken.slice(0, 7);
  return localDay(new Date(takenTime(item))).slice(0, 7);
}

async function showTimeline() {
  const ticket = routeTicket;
  loading();
  const first = await api("/api/timeline");
  if (ticket !== routeTicket) return;
  state.view = "timeline";
  const header = libraryHeader("Timeline", first.total ? `${things(first.total)} from every album, newest first.` : null);
  if (!first.total) {
    setView(header, emptyView("🗓", "No photos or videos yet."));
    return;
  }
  const months = new Map();
  const groups = el("div", {});
  const add = (items) => {
    for (const item of items) {
      const month = monthOf(item);
      if (!months.has(month)) {
        const grid = el("div", { class: "media-grid" });
        months.set(month, grid);
        const section = el("section", { class: "memories", "data-month": month }, el("h2", { text: formatDay(`${month}-01`, { month: "long", year: "numeric" }) }), grid);
        const before = [...groups.children].find((existing) => existing.dataset.month < month);
        groups.insertBefore(section, before || null);
      }
      months.get(month).append(memoryTile(item));
    }
  };
  let next = first.next;
  const more = el("button", { id: "timeline-more", class: "button ghost load-more", type: "button", text: "Show older", hidden: next === null });
  more.addEventListener("click", async () => {
    more.disabled = true;
    try {
      const page = await api(`/api/timeline?start=${next}`);
      if (ticket !== routeTicket) return;
      add(page.items);
      next = page.next;
      more.hidden = next === null;
    } catch (error) {
      toast(error.message, "error");
    } finally {
      more.disabled = false;
    }
  });
  add(first.items);
  setView(header, groups, more);
}

async function showSearch(query) {
  const ticket = routeTicket;
  const asked = { q: query.get("q") || "", from: query.get("from") || "", to: query.get("to") || "" };
  const words = el("input", { id: "search-text", name: "q", type: "search", maxlength: "200", value: asked.q, placeholder: "Title, caption, file name, album or camera", autocomplete: "off" });
  const from = el("input", { id: "search-from", name: "from", type: "date", value: asked.from });
  const to = el("input", { id: "search-to", name: "to", type: "date", value: asked.to });
  const form = el(
    "form",
    {
      class: "audit-filters",
      role: "search",
      onsubmit: (event) => {
        event.preventDefault();
        const params = new URLSearchParams();
        if (words.value.trim()) params.set("q", words.value.trim());
        if (from.value) params.set("from", from.value);
        if (to.value) params.set("to", to.value);
        if (!params.toString()) toast("Type something to look for, or choose dates.", "error");
        else location.hash = `#/search?${params}`;
      },
    },
    el("div", { class: "field grow" }, el("label", { for: "search-text", text: "Look for" }), words),
    el("div", { class: "field" }, el("label", { for: "search-from", text: "From" }), from),
    el("div", { class: "field" }, el("label", { for: "search-to", text: "To" }), to),
    el("div", { class: "field-buttons" }, el("button", { id: "search-submit", class: "button", type: "submit", text: "Search" })),
  );
  const results = el("div", { id: "search-results" });
  setView(libraryHeader("Search", "Find photos and videos in every album."), form, results);
  state.view = "search";
  if (!asked.q && !asked.from && !asked.to) {
    words.focus();
    return;
  }
  results.append(el("p", { class: "muted center", text: "Searching…" }));
  const params = new URLSearchParams({ offset: String(-new Date().getTimezoneOffset()) });
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (timezone) params.set("timezone", timezone);
  for (const [key, value] of Object.entries(asked)) if (value) params.set(key, value);
  let found;
  try {
    found = await api(`/api/search?${params}`);
  } catch (error) {
    if (error.status !== 422) throw error;
    if (ticket === routeTicket) results.replaceChildren(el("p", { class: "error", role: "alert", text: error.message }));
    return;
  }
  if (ticket !== routeTicket) return;
  const shown = found.items.length;
  results.replaceChildren(
    el("p", { id: "search-summary", class: "muted small", text: !found.total ? "Nothing found." : shown < found.total ? `The newest ${shown} of ${things(found.total)}.` : `${things(found.total)}, newest first.` }),
    el("div", { class: "media-grid" }, found.items.map(memoryTile)),
  );
}

// -------------------------------------------------------------- favourites
async function loadFavourites(idsOnly = false) {
  const endpoint = idsOnly ? "/api/favourites/ids" : "/api/favourites";
  while (true) {
    const identity = sessionIdentity(state.session);
    const generation = state.sessionGeneration;
    let response;
    try {
      response = await api(endpoint);
    } catch (error) {
      const currentIdentity = sessionIdentity(state.session);
      if (generation !== state.sessionGeneration || identity !== currentIdentity) {
        if (currentIdentity && access().can_write) continue;
        state.favourites = null;
        return [];
      }
      throw error;
    }
    const currentIdentity = sessionIdentity(state.session);
    if (generation !== state.sessionGeneration || identity !== currentIdentity) {
      if (currentIdentity && access().can_write) continue;
      state.favourites = null;
      return [];
    }
    if (idsOnly) {
      state.favourites = new Set(response.ids);
      return response.ids;
    }
    // The full list omits trashed favourites, so it must not replace the ID cache.
    return response.items;
  }
}

async function showFavourites() {
  const ticket = routeTicket;
  loading();
  const items = await loadFavourites();
  if (ticket !== routeTicket) return;
  state.view = "favourites";
  setView(
    libraryHeader("Favourites", items.length ? `${things(items.length)} you marked with a heart.` : null),
    items.length ? el("div", { class: "media-grid" }, items.map(memoryTile)) : emptyView("♡", "Open a photo or video and tap the heart to keep it here."),
  );
}

// Favourites are saved in the data repository, so only people who can write to it have them.
function renderFavourite(item) {
  const button = $("#lightbox-favourite");
  button.hidden = !!state.shared || !access().can_write;
  if (button.hidden) return;
  const marked = !!state.favourites && state.favourites.has(item.id);
  button.textContent = marked ? "♥" : "♡";
  button.setAttribute("aria-pressed", String(marked));
  button.classList.toggle("active", marked);
  button.disabled = !state.favourites;
  if (state.favourites || renderFavourite.loading) return;
  renderFavourite.loading = true;
  loadFavourites(true)
    .catch(() => null) // the heart then stays switched off until the next photo
    .finally(() => {
      renderFavourite.loading = false;
      const current = state.items[state.index];
      if (state.favourites && current && !$("#lightbox").hidden) renderFavourite(current);
    });
}

async function toggleFavourite() {
  const item = state.items[state.index];
  const button = $("#lightbox-favourite");
  if (!item || !state.favourites || button.disabled) return;
  const favourites = state.favourites;
  const favourite = !favourites.has(item.id);
  const identity = sessionIdentity(state.session);
  const generation = state.sessionGeneration;
  const stillCurrent = () =>
    generation === state.sessionGeneration &&
    identity === sessionIdentity(state.session) &&
    state.favourites === favourites;
  const refreshCurrent = () => {
    if (sessionIdentity(state.session) && access().can_write) loadFavourites(true).catch(() => null);
  };
  button.disabled = true;
  try {
    await api(`/api/media/${encodeURIComponent(item.id)}/favourite`, { method: "PUT", json: { favourite } });
    if (!stillCurrent()) refreshCurrent();
    else {
      if (favourite) favourites.add(item.id);
      else favourites.delete(item.id);
      toast(favourite ? "Added to your favourites" : "Removed from your favourites");
    }
  } catch (error) {
    if (stillCurrent()) toast(error.message, "error");
    else refreshCurrent();
  }
  const current = state.items[state.index];
  if (current) renderFavourite(current);
}

// --------------------------------------------------------------------- map
// An equirectangular world (one unit per degree) drawn from a file that comes
// with Pixel, so no map service learns where the photos were taken.
const MAP_WORLD = { x: 0, y: 0, width: 360, height: 180 };
const MAP_MAX_ZOOM = 512;
const MAP_CLUSTER = 22; // clusters gather photos within this share of the map's width

function svg(tag, attrs = {}, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

function mapClusters(points, view) {
  const cell = view.width / MAP_CLUSTER;
  const cells = new Map();
  for (const point of points) {
    if (point.x < view.x || point.x > view.x + view.width || point.y < view.y || point.y > view.y + view.height) continue;
    const key = `${Math.floor(point.x / cell)}:${Math.floor(point.y / cell)}`;
    if (!cells.has(key)) cells.set(key, []);
    cells.get(key).push(point);
  }
  return [...cells.values()];
}

// A view with the map's proportions, inside the world, around the given box.
function mapFrame(x, y, width, height) {
  const w = clamp(Math.max(width, height * 2), MAP_WORLD.width / MAP_MAX_ZOOM, MAP_WORLD.width);
  const h = w / 2;
  return { x: clamp(x + width / 2 - w / 2, 0, MAP_WORLD.width - w), y: clamp(y + height / 2 - h / 2, 0, MAP_WORLD.height - h), width: w, height: h };
}

function mapAround(points) {
  const xs = points.map((point) => point.x);
  const ys = points.map((point) => point.y);
  const [left, right, top, bottom] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
  const margin = Math.max((right - left) * 0.15, (bottom - top) * 0.15, 0.2);
  return mapFrame(left - margin, top - margin, right - left + margin * 2, bottom - top + margin * 2);
}

function renderMap(items) {
  const points = items.map((item) => ({ item, x: item.longitude + 180, y: 90 - item.latitude }));
  const land = new URL("world.svg", document.querySelector('link[rel="stylesheet"][href$="styles.css"]').href).href;
  const markers = svg("g");
  const instructions = el("p", {
    id: "map-instructions",
    class: "muted small",
    text: "Tab to focus the map, then use arrow keys to pan.",
  });
  const map = svg("svg", {
    id: "map",
    class: "map",
    role: "group",
    "aria-label": "Map of photos and videos",
    "aria-describedby": "map-instructions",
    preserveAspectRatio: "xMidYMid meet",
  }, svg("image", { href: land, ...MAP_WORLD }), markers);
  const summary = el("p", { id: "map-summary", class: "muted small", "aria-live": "polite" });
  const grid = el("div", { class: "media-grid" });
  const more = el("button", { class: "button ghost load-more", type: "button", text: "Show more" });
  let view = mapAround(points);
  let listed = [];
  const list = () => {
    const from = grid.children.length;
    grid.append(...listed.slice(from, from + 60).map((point) => memoryTile(point.item)));
    more.hidden = grid.children.length >= listed.length;
  };
  more.addEventListener("click", list);
  const draw = () => {
    map.setAttribute("viewBox", `${view.x} ${view.y} ${view.width} ${view.height}`);
    markers.replaceChildren(
      ...mapClusters(points, view).map((cluster) => {
        const x = cluster.reduce((sum, point) => sum + point.x, 0) / cluster.length;
        const y = cluster.reduce((sum, point) => sum + point.y, 0) / cluster.length;
        const radius = view.width * (cluster.length > 99 ? 0.026 : cluster.length > 9 ? 0.021 : 0.017);
        const label = svg("text", { x, y, "font-size": radius * 0.95, "text-anchor": "middle", "dominant-baseline": "central" });
        label.textContent = String(cluster.length);
        const marker = svg("g", { class: "marker", role: "button", tabindex: "0", "aria-label": `Zoom in on ${things(cluster.length)}` }, svg("circle", { cx: x, cy: y, r: radius, "stroke-width": radius * 0.15 }), label);
        const zoomIn = () => {
          const around = mapAround(cluster);
          move(around.width < view.width ? around : mapFrame(x - view.width / 8, y - view.height / 8, view.width / 4, view.height / 4));
        };
        marker.addEventListener("click", zoomIn);
        marker.addEventListener("keydown", (event) => {
          if (event.key !== "Enter" && event.key !== " ") return;
          event.preventDefault();
          zoomIn();
          map.focus();
        });
        return marker;
      }),
    );
  };
  const describe = () => {
    listed = mapClusters(points, view).flat().sort((a, b) => takenTime(b.item) - takenTime(a.item));
    summary.textContent = `${things(listed.length)} on this part of the map${listed.length < points.length ? ` (${points.length} in all)` : ""}.`;
    grid.replaceChildren();
    list();
  };
  const move = (next) => {
    view = next;
    draw();
    describe();
  };
  const scale = (factor) => {
    const [w, h] = [view.width * factor, view.height * factor];
    move(mapFrame(view.x + (view.width - w) / 2, view.y + (view.height - h) / 2, w, h));
  };
  let drag = null;
  map.setAttribute("tabindex", "0");
  map.addEventListener("keydown", (event) => {
    const direction = {
      ArrowLeft: [-1, 0],
      ArrowRight: [1, 0],
      ArrowUp: [0, -1],
      ArrowDown: [0, 1],
    }[event.key];
    if (!direction || event.target !== map) return;
    event.preventDefault();
    const [dx, dy] = direction;
    move(mapFrame(view.x + dx * view.width * 0.1, view.y + dy * view.height * 0.1, view.width, view.height));
  });
  map.addEventListener("pointerdown", (event) => {
    if (event.isPrimary && event.button === 0) drag = { x: event.clientX, y: event.clientY, view, moved: false };
  });
  map.addEventListener("pointermove", (event) => {
    if (!drag || !event.isPrimary) return;
    const [dx, dy] = [event.clientX - drag.x, event.clientY - drag.y];
    if (!drag.moved && Math.hypot(dx, dy) < 5) return;
    if (!drag.moved) map.setPointerCapture(event.pointerId); // only now, or markers would lose their clicks
    drag.moved = true;
    const unit = drag.view.width / map.clientWidth;
    view = mapFrame(drag.view.x - dx * unit, drag.view.y - dy * unit, drag.view.width, drag.view.height);
    draw();
  });
  const drop = () => {
    if (drag && drag.moved) describe();
    drag = null;
  };
  map.addEventListener("pointerup", drop);
  map.addEventListener("pointercancel", drop);
  move(view);
  const button = (id, label, text, onclick) => el("button", { id, class: "icon-button", type: "button", "aria-label": label, title: label, onclick, text });
  return [
    el(
      "div",
      { class: "map-frame" },
      map,
      el(
        "div",
        { class: "map-buttons" },
        button("map-in", "Zoom in", "+", () => scale(0.5)),
        button("map-out", "Zoom out", "−", () => scale(2)),
        button("map-all", "Show every place", "⤢", () => move(mapAround(points))),
      ),
    ),
    instructions,
    summary,
    grid,
    more,
  ];
}

async function showMap() {
  const ticket = routeTicket;
  loading();
  const { items } = await api("/api/map");
  if (ticket !== routeTicket) return;
  state.view = "map";
  const header = libraryHeader("Map", "Where photos and videos were taken.");
  setView(header, ...(items.length ? renderMap(items) : [emptyView("🗺", "Nothing on the map yet. Photos and videos uploaded with a location in them appear here.")]));
}

// ------------------------------------------------------------------- dates
// A date taken as a datetime-local field wants it, showing the same time as formatTaken().
function clockTime(value) {
  const taken = value || "";
  const time = Date.parse(taken);
  if (!taken.endsWith("Z") || Number.isNaN(time)) return (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.exec(taken) || [""])[0];
  return new Date(time - new Date(time).getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

let datesIds = [];
let fixingDates = false;
// Names one correction, so that saving it again after a lost answer does not apply it twice.
let datesAttempt = { change: "", id: "" };

function openDates(ids) {
  if (!ids.length || !state.album || fixingDates) return;
  datesIds = ids;
  datesAttempt = { change: "", id: "" };
  const item = state.items.find((entry) => entry.id === ids[0]);
  const zones = $("#dates-zones");
  if (!zones.children.length && Intl.supportedValuesOf) zones.append(...["UTC", ...Intl.supportedValuesOf("timeZone")].map((value) => el("option", { value })));
  $("#dates-form").reset();
  $("#dates-summary").textContent = ids.length === 1 && item ? `“${item.title}” — ${item.taken_at ? `taken ${formatTaken(item.taken_at)}` : "no date taken, sorted by its upload time"}.` : `${things(ids.length)} selected.`;
  $("#dates-taken").value = item ? clockTime(item.taken_at) : "";
  $("#dates-zone").value = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  $("#dates-error").hidden = true;
  showDatesMode();
  setDatesBusy(false);
  $("#dates-dialog").showModal();
}

function showDatesMode() {
  const mode = $("#dates-mode").value;
  document.querySelectorAll("#dates-form [data-mode]").forEach((node) => {
    node.hidden = node.dataset.mode !== mode;
    // A field that is out of sight must not hold up the form.
    node.querySelectorAll("input, select").forEach((field) => (field.disabled = node.hidden));
  });
  $("#dates-taken").required = mode === "set";
  $("#dates-zone").required = mode === "zone";
}

function setDatesBusy(on) {
  fixingDates = on;
  const submit = $("#dates-submit");
  submit.disabled = on;
  submit.textContent = on ? "Saving…" : "Save";
  $("#dates-dialog [data-close]").disabled = on;
  setBusy(on);
}

function datesChange() {
  const mode = $("#dates-mode").value;
  if (mode === "set") return { taken_at: $("#dates-taken").value };
  if (mode === "zone") return { timezone: $("#dates-zone").value.trim() };
  if (mode === "reset") return { reset: true };
  const minutes = Number($("#dates-days").value) * 1440 + Number($("#dates-hours").value) * 60 + Number($("#dates-minutes").value);
  return { shift_minutes: minutes * Number($("#dates-direction").value) };
}

async function submitDates(event) {
  event.preventDefault();
  if (fixingDates || !state.album) return;
  const albumId = state.album.id;
  const change = datesChange();
  if (datesAttempt.change !== JSON.stringify(change)) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    datesAttempt = { change: JSON.stringify(change), id: Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("") };
  }
  let done = 0;
  let changed = 0;
  let skipped = 0;
  $("#dates-error").hidden = true;
  setDatesBusy(true);
  try {
    for (const ids of chunked(datesIds, BULK_CHUNK)) {
      const result = await api("/api/media/dates", { method: "POST", json: { ids, ...change, change_id: datesAttempt.id } });
      done += ids.length;
      changed += result.items.length;
      skipped += result.skipped;
    }
  } catch (error) {
    // What was corrected stays so; a retry (a shift, say) must only touch the rest.
    datesIds = datesIds.slice(done);
    setDatesBusy(false);
    const node = $("#dates-error");
    node.textContent = done ? `Corrected ${changed}, then: ${error.message} Save again for the other ${datesIds.length}.` : error.message;
    node.hidden = false;
    if (done) refreshAfterBulk(albumId, false);
    return;
  }
  setDatesBusy(false);
  $("#dates-dialog").close();
  const kept = skipped ? ` — ${things(skipped)} without a date taken left alone` : "";
  toast(changed ? `Corrected ${things(changed)}${kept}` : `Nothing to correct${kept}`);
  if (state.view !== "album" || !state.album || state.album.id !== albumId) return;
  if ($("#lightbox").hidden) setSelecting(false);
  await showAlbum(albumId, true).catch(errorView);
}

// ------------------------------------------------------------------- trash
async function showTrash() {
  const ticket = routeTicket;
  loading();
  const { items, days } = await api("/api/trash");
  if (ticket !== routeTicket) return;
  state.view = "trash";
  const note = `Deleted photos and videos stay here for ${plural(days, "day")}, then they are removed from the repository's current files. Git history keeps earlier commits.`;
  if (!items.length) {
    setView(libraryHeader("Trash", note), emptyView("🗑", "The trash is empty."));
    return;
  }
  const act = async (buttons, ids, action, verb) => {
    buttons.forEach((button) => (button.disabled = true));
    let count = 0;
    try {
      for (const chunk of chunked(ids, BULK_CHUNK)) {
        const result = await api(`/api/trash/${action}`, { method: "POST", json: { ids: chunk } });
        count += action === "restore" ? result.restored : result.deleted;
      }
      toast(`${verb} ${things(count)}`);
    } catch (error) {
      toast(count ? `${verb} ${things(count)}, then: ${error.message}` : error.message, "error");
    }
    if (ticket === routeTicket) rerender();
  };
  const restore = (event, ids) => act([event.currentTarget], ids, "restore", "Restored");
  const purge = (event, ids) => {
    const button = event.currentTarget;
    if (confirm(`Permanently delete ${things(ids.length)}? This cannot be undone in Pixel (git history keeps earlier commits).`)) act([button], ids, "delete", "Permanently deleted");
  };
  const all = items.map((item) => item.id);
  setView(
    libraryHeader(
      "Trash",
      note,
      el("button", { id: "trash-restore-all", class: "button ghost", type: "button", onclick: (event) => restore(event, all), text: "Restore all" }),
      el("button", { id: "trash-empty", class: "button danger", type: "button", onclick: (event) => purge(event, all), text: "Empty trash" }),
    ),
    el(
      "ul",
      { class: "rows" },
      items.map((item) =>
        el(
          "li",
          { class: "row", "data-id": item.id },
          item.has_thumb ? el("img", { class: "row-thumb", src: `/api/trash/${encodeURIComponent(item.id)}/thumb`, alt: "", loading: "lazy" }) : el("span", { class: "row-thumb", "aria-hidden": "true", text: item.kind === "video" ? "🎬" : "🖼️" }),
          el(
            "div",
            { class: "row-text" },
            el("strong", { text: item.title }),
            el("span", { class: "muted small", text: [item.album_title && `from “${item.album_title}”`, item.trashed_by && `deleted by @${item.trashed_by}`, `gone for good after ${formatDate(item.deleted_forever_at)}`].filter(Boolean).join(" · ") }),
          ),
          el(
            "div",
            { class: "row-buttons" },
            el("button", { class: "button ghost", type: "button", "aria-label": `Restore ${item.title}`, onclick: (event) => restore(event, [item.id]), text: "Restore" }),
            el("button", { class: "button ghost danger", type: "button", "aria-label": `Delete ${item.title} permanently`, onclick: (event) => purge(event, [item.id]), text: "Delete" }),
          ),
        ),
      ),
    ),
  );
}

// ----------------------------------------------------------------- storage
async function showStorage() {
  const ticket = routeTicket;
  loading();
  const data = await api("/api/capacity");
  if (ticket !== routeTicket) return;
  state.view = "storage";
  const advice = {
    ok: `GitHub recommends keeping repositories under ${formatBytes(data.recommended_bytes)}.`,
    warning: `This is more than the ${formatBytes(data.recommended_bytes)} GitHub recommends. Stay under ${formatBytes(data.limit_bytes)}.`,
    critical: `This is at or over the ${formatBytes(data.limit_bytes)} GitHub strongly recommends staying under. Start a new repository for new albums.`,
  }[data.level];
  const facts = [
    ["Repository on GitHub", data.repository_bytes === null ? "not reported" : `${formatBytes(data.repository_bytes)} (with history; GitHub updates this with a delay)`],
    ["Photos and videos", `${formatBytes(data.media_bytes)} in ${plural(data.media_count, "file")}`],
    ["Trash", `${formatBytes(data.trash_bytes)} in ${plural(data.trash_count, "file")}`],
    ["Room left", `about ${formatBytes(data.headroom_bytes)}`],
    ["Largest upload", `${formatBytes(data.max_upload_bytes)} per file here; GitHub refuses files over ${formatBytes(data.github_file_bytes)}`],
  ];
  const table = (title, head, rows) =>
    el(
      "section",
      { class: "memories" },
      el("h2", { text: title }),
      el("div", { class: "table-wrap" }, el("table", { class: "audit" }, el("thead", {}, el("tr", {}, head.map((text) => el("th", { text })))), el("tbody", {}, rows))),
    );
  setView(
    libraryHeader("Storage", `How full ${state.session.repo} is.`),
    el(
      "section",
      { id: "storage-level", class: `storage ${data.level}` },
      el("p", {}, el("strong", { text: formatBytes(data.used_bytes) }), ` of ${formatBytes(data.limit_bytes)} used`),
      el("progress", { max: data.limit_bytes, value: Math.min(data.used_bytes, data.limit_bytes), "aria-label": "Repository space used" }),
      el("p", { class: "muted small", text: `${advice} Deleting does not shrink a repository, because git history keeps the files.` }),
      el("dl", { class: "info-list" }, facts.flatMap(([term, value]) => [el("dt", { text: term }), el("dd", { text: value })])),
    ),
    data.albums.length
      ? table("Largest albums", ["Album", "Items", "Size"], data.albums.map((album) => el("tr", {}, el("td", {}, el("a", { href: albumHash(album.id), text: album.title })), el("td", { text: String(album.count) }), el("td", { text: formatBytes(album.bytes) }))))
      : null,
    data.files.length
      ? table("Largest files", ["File", "Album", "Size"], data.files.map((item) => el("tr", {}, el("td", {}, el("a", { href: mediaHash(item.album, item.id), text: item.filename || item.title })), el("td", { text: item.album_title }), el("td", { text: formatBytes(item.size) }))))
      : null,
  );
}

// ------------------------------------------------------------- share links
let sharing = null; // the album the share dialog is about
let shareDialogGeneration = 0;

function openShareDialog(album) {
  sharing = album;
  shareDialogGeneration += 1;
  $("#share-form").reset();
  $("#share-days").value = "7";
  $("#share-summary").textContent = `Anyone with the link can look at “${album.title}” without a GitHub account, until the link expires or you revoke it.`;
  $("#share-new").hidden = false;
  $("#share-result").hidden = true;
  $("#share-error").hidden = true;
  $("#share-submit").hidden = false;
  $("#share-submit").disabled = false;
  $("#share-dialog").showModal();
}

async function submitShare(event) {
  event.preventDefault();
  const submit = $("#share-submit");
  if (!sharing || submit.hidden) return;
  const album = sharing;
  const generation = shareDialogGeneration;
  const isCurrentDialog = () =>
    generation === shareDialogGeneration &&
    sharing === album &&
    $("#share-dialog").open;
  submit.disabled = true;
  $("#share-error").hidden = true;
  try {
    const share = await api(`/api/albums/${encodeURIComponent(album.id)}/shares`, { method: "POST", json: { days: Number($("#share-days").value) } });
    if (!isCurrentDialog()) return;
    $("#share-link").value = new URL(share.link, location.href).href;
    $("#share-expiry").textContent = `Works until ${formatDate(share.expires_at)}. Copy it now: Pixel does not keep the link, so it cannot show it again.`;
    $("#share-new").hidden = true;
    $("#share-result").hidden = false;
    submit.hidden = true;
    $("#share-link").select();
  } catch (error) {
    if (!isCurrentDialog()) return;
    const node = $("#share-error");
    node.textContent = error.message;
    node.hidden = false;
    submit.disabled = false;
  }
}

async function copyShare() {
  const field = $("#share-link");
  let copied = false;
  try {
    await navigator.clipboard.writeText(field.value);
    copied = true;
  } catch (_) {
    field.select(); // a dialog keeps the focus, so the older way works on the field itself
    copied = document.execCommand("copy");
  }
  $("#share-copy").textContent = copied ? "Copied" : "Copy failed";
  setTimeout(() => ($("#share-copy").textContent = "Copy"), 2000);
}

async function showShares() {
  const ticket = routeTicket;
  loading();
  const { shares } = await api("/api/shares");
  if (ticket !== routeTicket) return;
  state.view = "shares";
  const header = libraryHeader("Share links", "Links that show one album to people without a GitHub account. Create them from an album's ⋯ menu.");
  if (!shares.length) {
    setView(header, emptyView("🌐", "No share links yet."));
    return;
  }
  const revoke = async (event, share) => {
    const button = event.currentTarget;
    if (!confirm(`Revoke this link to “${share.album_title || share.album}”? It stops working right away.`)) return;
    button.disabled = true;
    try {
      await api(`/api/shares/${encodeURIComponent(share.id)}`, { method: "DELETE" });
      toast("Share link revoked");
      if (ticket === routeTicket) rerender();
    } catch (error) {
      toast(error.message, "error");
      button.disabled = false;
    }
  };
  const status = (share) => (share.revoked_at ? `revoked ${formatDate(share.revoked_at)}` : share.active ? `works until ${formatDate(share.expires_at)}` : `expired ${formatDate(share.expires_at)}`);
  setView(
    header,
    el(
      "ul",
      { class: "rows" },
      shares.map((share) =>
        el(
          "li",
          { class: `row${share.active ? "" : " inactive"}`, "data-id": share.id },
          el("div", { class: "row-text" }, el("strong", { text: share.album_title || "Deleted album" }), el("span", { class: "muted small", text: [status(share), share.created_by && `created by @${share.created_by}`].filter(Boolean).join(" · ") })),
          share.active ? el("div", { class: "row-buttons" }, el("button", { class: "button ghost danger", type: "button", onclick: (event) => revoke(event, share), text: "Revoke" })) : null,
        ),
      ),
    ),
  );
}

// What someone with a share link sees: the album, and nothing else of Pixel.
async function showShared(link) {
  const ticket = routeTicket;
  loading();
  let album;
  try {
    album = await api(`/api/shared/${encodeURIComponent(link.id)}/open`, { method: "POST", json: { secret: link.secret } });
  } catch (error) {
    if (ticket !== routeTicket) return;
    const gone = error.status === 404 || error.status === 422;
    setView(
      el(
        "section",
        { class: "empty" },
        el("div", { class: "empty-icon", text: gone ? "⌛" : "⚠️" }),
        el("h1", { text: gone ? "This link does not work" : "Something went wrong" }),
        el("p", { class: "muted", text: gone ? "It may have expired or been revoked. Ask whoever sent it for a new one." : error.message }),
      ),
    );
    return;
  }
  if (ticket !== routeTicket) return;
  state.shared = link;
  state.album = null;
  state.items = sortItems(album.items);
  state.view = "shared";
  setView(
    el(
      "div",
      { class: "view-header" },
      el("div", { class: "view-title" }, el("h1", { text: album.title }), album.description ? el("p", { class: "muted", text: album.description }) : null, el("p", { class: "muted small", text: `Shared with you until ${formatDate(album.expires_at)}` })),
      album.items.length > 1 ? el("div", { class: "header-actions" }, el("button", { id: "slideshow-button", class: "button ghost", type: "button", onclick: startSlideshow, text: "▶ Slideshow" })) : null,
    ),
    state.items.length ? el("div", { id: "media-grid", class: "media-grid" }, state.items.map((item, index) => tile(item, index))) : emptyView("📷", "This album is empty."),
  );
  $("#view").focus({ preventScroll: true });
}

// ------------------------------------------------------------- visitor log
const auditFilters = { event: "", who: "" };

function auditQuery(before) {
  const params = new URLSearchParams({ limit: String(AUDIT_PAGE) });
  if (before) params.set("before", before);
  if (auditFilters.event) params.set("event", auditFilters.event);
  if (auditFilters.who) params.set("who", auditFilters.who);
  return api(`/api/audit?${params}`);
}

function auditWhat(event, titles) {
  const album = (id) => `“${titles.get(id) || id}”`;
  return [
    event.album && `album ${album(event.album)}${event.target ? ` → ${album(event.target)}` : ""}`,
    event.media && `media ${event.media}`,
    typeof event.count === "number" && plural(event.count, "item"),
    event.fields && `changed ${event.fields.replace(/,/g, ", ")}`,
    event.size && formatBytes(event.size),
    event.need && `needs ${event.need}`,
    event.share && `share link ${event.share}`,
  ]
    .filter(Boolean)
    .join(" · ");
}

function auditRow(event, titles) {
  return el(
    "tr",
    {},
    el("td", { text: formatDate(event.at || event._created_at) }),
    el("td", {}, el("span", { class: `event event-${event.event}`, text: event.event.replace(/_/g, " ") })),
    el("td", { text: event.login ? `@${event.login}` : event.attempted_login ? `(@${event.attempted_login})` : "anonymous" }),
    el("td", { text: event.ip || "" }),
    el("td", { class: "muted", text: auditWhat(event, titles) }),
    el("td", { class: "muted ua", title: event.user_agent || null, text: event.user_agent || "" }),
  );
}

function auditFilterForm(filtered) {
  const event = el(
    "select",
    { id: "audit-event", name: "event" },
    el("option", { value: "", text: "All events" }),
    AUDIT_EVENTS.map((name) => el("option", { value: name, selected: name === auditFilters.event, text: name.replace(/_/g, " ") })),
  );
  const who = el("input", { id: "audit-who", name: "who", type: "search", value: auditFilters.who, placeholder: "Login or IP address", autocomplete: "off", spellcheck: "false" });
  const apply = (next) => {
    Object.assign(auditFilters, next);
    rerender();
  };
  return el(
    "form",
    {
      class: "audit-filters",
      role: "search",
      onsubmit: (submit) => {
        submit.preventDefault();
        apply({ event: event.value, who: who.value.trim() });
      },
    },
    el("div", { class: "field" }, el("label", { for: "audit-event", text: "Event" }), event),
    el("div", { class: "field grow" }, el("label", { for: "audit-who", text: "Who" }), who),
    el(
      "div",
      { class: "field-buttons" },
      el("button", { id: "audit-filter", class: "button", type: "submit", text: "Filter" }),
      filtered ? el("button", { id: "audit-clear", class: "button ghost", type: "button", onclick: () => apply({ event: "", who: "" }), text: "Clear" }) : null,
    ),
  );
}

async function showAudit() {
  const ticket = routeTicket;
  loading();
  const [page, albums] = await Promise.all([auditQuery(), api("/api/albums").then((data) => data.albums, () => [])]);
  if (ticket !== routeTicket) return;
  state.view = "audit";
  const header = el("div", { class: "view-header" }, el("div", {}, el("a", { class: "back", href: "#/", text: "‹ Albums" }), el("h1", { text: "Visitors" })));
  if (!page.enabled) {
    setView(header, el("p", { class: "muted", text: "Visitor auditing is off. Set PIXEL_AUDIT_TOKEN on the server to turn it on." }));
    return;
  }
  const titles = new Map(albums.map((album) => [album.id, album.title]));
  const filtered = !!(auditFilters.event || auditFilters.who);
  let next = page.next;
  const rows = el("tbody", {}, page.events.map((event) => auditRow(event, titles)));
  const summary = el("p", { id: "audit-summary", class: "muted small" });
  const more = el("button", { id: "audit-more", class: "button ghost load-more", type: "button", text: "Load older" });
  const update = () => {
    const count = rows.children.length;
    if (count) summary.textContent = filtered ? `${plural(count, "matching event")}, newest first.` : `Newest ${plural(count, "event")}, stored in your audit repository.`;
    else if (next) summary.textContent = "No matching events among the newest ones — load older events to keep looking.";
    else summary.textContent = filtered ? "No matching events." : "No events yet.";
    more.hidden = !next;
  };
  more.addEventListener("click", async () => {
    more.disabled = true;
    try {
      const older = await auditQuery(next);
      if (ticket !== routeTicket) return;
      rows.append(...older.events.map((event) => auditRow(event, titles)));
      next = older.next;
      update();
    } catch (error) {
      toast(error.message, "error");
    } finally {
      more.disabled = false;
    }
  });
  update();
  setView(
    header,
    auditFilterForm(filtered),
    summary,
    el(
      "div",
      { class: "table-wrap" },
      el("table", { class: "audit" }, el("thead", {}, el("tr", {}, ["When", "Event", "Who", "Address", "What", "Browser"].map((h) => el("th", { text: h })))), rows),
    ),
    more,
  );
}

// ----------------------------------------------------------------- install
let deferredPrompt = null;

function isIos() {
  const ua = navigator.userAgent;
  return /iPad|iPhone|iPod/.test(ua) || (ua.includes("Macintosh") && navigator.maxTouchPoints > 1);
}

function isStandalone() {
  return window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
}

function setupInstall() {
  window.addEventListener("beforeinstallprompt", (event) => {
    event.preventDefault();
    deferredPrompt = event;
    $("#install-button").hidden = false;
  });
  window.addEventListener("appinstalled", () => {
    $("#install-button").hidden = true;
    deferredPrompt = null;
  });
  $("#install-button").addEventListener("click", async () => {
    if (!deferredPrompt) return;
    deferredPrompt.prompt();
    await deferredPrompt.userChoice.catch(() => null);
    deferredPrompt = null;
    $("#install-button").hidden = true;
  });
  if (isIos() && !isStandalone() && localStorage.getItem("pixel-ios-hint") !== "dismissed") {
    $("#ios-hint").hidden = false;
  }
  $("#ios-hint-close").addEventListener("click", () => {
    $("#ios-hint").hidden = true;
    localStorage.setItem("pixel-ios-hint", "dismissed");
  });
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => null);
  }
}

// ------------------------------------------------------------------ router
async function route() {
  routedHash = location.hash;
  const pendingBack = viewerBack;
  viewerBack = null;
  const hash = location.hash.replace(/^#/, "") || "/";
  const albumMatch = hash.match(/^\/album\/([^/]+)(?:\/([^/]+))?$/);
  const albumId = albumMatch ? decodePart(albumMatch[1]) : null;
  const sharedMatch = hash.match(/^\/shared\/([^/]+)\/([^/]+)(?:\/([^/]+))?$/);
  const opened = (albumMatch && albumMatch[2]) || (sharedMatch && sharedMatch[3]);
  const mediaId = opened ? decodePart(opened) : null;
  const shared = sharedMatch ? { id: decodePart(sharedMatch[1]), secret: decodePart(sharedMatch[2]) } : null;
  const searchMatch = hash.match(/^\/search(?:\?(.*))?$/);
  const memoriesMatch = hash.match(/^\/memories(?:\/([1-9]\d{0,3}))?$/);
  const onScreen =
    (albumId && state.view === "album" && state.album && state.album.id === albumId) ||
    (shared && state.view === "shared" && sharedHash(state.shared) === sharedHash(shared));
  if (onScreen) {
    // Same album: only the photo viewer follows the link (back, forward, reload of a deep link).
    state.pushedViewer = false;
    syncViewer(mediaId);
    if (pendingBack && pendingBack.reopen !== null && $("#lightbox").hidden) openLightbox(pendingBack.reopen);
    return;
  }
  const ticket = ++routeTicket;
  if (!$("#lightbox").hidden) closeLightbox(true);
  disableDrop();
  resetSelection();
  state.view = null;
  state.shared = null;
  try {
    if (shared) {
      await showShared(shared);
      if (ticket === routeTicket && state.view === "shared" && mediaId) syncViewer(mediaId);
      return;
    }
    if (!state.session) {
      loading();
      await ensureSession();
      if (ticket !== routeTicket) return;
    }
    if (!state.session.access.can_view) {
      errorView(new ApiError(state.session.signed_in ? 403 : 401, `@${state.session.user ? state.session.user.login : ""} has no access to ${state.session.repo}.`));
      return;
    }
    if (albumId) await showAlbum(albumId);
    else if (memoriesMatch) await showMemories(memoriesMatch[1] ? Number(memoriesMatch[1]) : null);
    else if (hash === "/timeline") await showTimeline();
    else if (searchMatch) await showSearch(new URLSearchParams(searchMatch[1] || ""));
    else if (hash === "/map") await showMap();
    else if (hash === "/favourites") await showFavourites();
    else if (hash === "/trash") await showTrash();
    else if (hash === "/storage") await showStorage();
    else if (hash === "/shares") await showShares();
    else if (hash === "/audit") await showAudit();
    else await showAlbums();
  } catch (error) {
    if (ticket !== routeTicket) return;
    if (!state.session) {
      setView(el("section", { class: "empty" }, el("h1", { text: "Pixel is unavailable" }), el("p", { class: "muted", text: error.message })));
      return;
    }
    if (error.status === 401 && state.session.signed_in) await loadSession();
    errorView(error);
  }
  if (ticket !== routeTicket) return;
  $("#view").focus({ preventScroll: true });
  if (mediaId && state.view === "album") syncViewer(mediaId);
}

function onKeydown(event) {
  if (document.querySelector("dialog[open]")) return;
  const menu = document.querySelector("details.menu[open]");
  if (event.key === "Escape" && menu) {
    menu.open = false;
    menu.querySelector("summary").focus();
    return;
  }
  if (!$("#lightbox").hidden) {
    if (isTyping(event.target)) {
      if (event.key === "Escape" && infoEditing) {
        event.preventDefault();
        renderInfo();
        $("#lightbox-info-toggle").focus();
      }
      return;
    }
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key === "Escape") closeLightbox();
    else if (event.key === "ArrowLeft") step(-1);
    else if (event.key === "ArrowRight") step(1);
    else if (event.key === "i" || event.key === "I") toggleInfo();
    else if ((event.key === "f" || event.key === "F") && !$("#lightbox-favourite").hidden) toggleFavourite();
    else if (event.key === "+" || event.key === "=") zoomCentered(zoom.scale * 1.5);
    else if (event.key === "-") zoomCentered(zoom.scale / 1.5);
    else if (event.key === "0") zoomCentered(1);
    return;
  }
  if (event.key === "Escape" && state.selecting && !isTyping(event.target)) setSelecting(false);
}

function bind() {
  $("#signin-button").addEventListener("click", openSignIn);
  $("#signout-button").addEventListener("click", signOut);
  $("#signin-form").addEventListener("submit", signIn);
  $("#album-form").addEventListener("submit", saveAlbum);
  $("#move-form").addEventListener("submit", submitMove);
  $("#dates-form").addEventListener("submit", submitDates);
  $("#dates-mode").addEventListener("change", showDatesMode);
  $("#dates-dialog").addEventListener("cancel", (event) => fixingDates && event.preventDefault());
  $("#share-form").addEventListener("submit", submitShare);
  $("#share-copy").addEventListener("click", copyShare);
  $("#lightbox-favourite").addEventListener("click", toggleFavourite);
  $("#move-dialog").addEventListener("cancel", (event) => moving && event.preventDefault());
  document.querySelectorAll("dialog [data-close]").forEach((button) => button.addEventListener("click", () => button.closest("dialog").close()));
  $("#lightbox-close").addEventListener("click", () => closeLightbox());
  $("#lightbox-prev").addEventListener("click", () => step(-1));
  $("#lightbox-next").addEventListener("click", () => step(1));
  $("#lightbox-delete").addEventListener("click", deleteCurrent);
  $("#lightbox-share").addEventListener("click", shareCurrent);
  $("#lightbox-play").addEventListener("click", toggleSlideshow);
  $("#lightbox-info-toggle").addEventListener("click", toggleInfo);
  document.addEventListener("keydown", onKeydown);
  document.addEventListener("paste", onPaste);
  document.addEventListener("click", closeMenus);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && state.playing) requestWakeLock();
  });
  window.addEventListener("hashchange", onNavigate);
  window.addEventListener("popstate", onNavigate);
  window.addEventListener("beforeunload", warnUploads);
  setupSwipe();
  setupZoom();
  setupInstall();
}

async function boot() {
  state.sort = savedSort();
  bind();
  route();
}

document.addEventListener("DOMContentLoaded", boot);

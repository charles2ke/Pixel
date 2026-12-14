// Pixel demo: the Pixel web app with no server behind it.
//
// GitHub Pages only serves static files, so this script stands in for the Pixel
// server. It loads before static/app.js, which runs unchanged, and answers the
// app's /api/ requests in the browser from the sample albums in data.json.
// Changes are kept in this tab's memory only: nothing is uploaded anywhere, and
// reloading the page starts the demo afresh.
"use strict";

(() => {
  const BASE = new URL(".", document.currentScript.src);
  const REPO_URL = "https://github.com/charles2ke/Pixel";
  const MAX_UPLOAD = 50 * 1024 * 1024;
  const MAX_THUMB = 2 * 1024 * 1024;
  const MAX_TITLE = 120;
  const MAX_DESCRIPTION = 1000;
  const MAX_SELECTION = 500;
  const MAX_NAME = 150;
  const SELECTION_TTL = 600 * 1000;
  // The demo's server runs in this tab, so its visitor comes from the loopback address.
  const ADDRESS = "127.0.0.1";
  const ANONYMOUS = { can_view: true, can_write: false, is_admin: false, private: false };
  const ACCOUNTS = {
    "demo-owner": { can_view: true, can_write: true, is_admin: true, private: false },
    "demo-family": { can_view: true, can_write: true, is_admin: false, private: false },
    "demo-friend": { can_view: true, can_write: false, is_admin: false, private: false },
  };
  const ROLES = { "demo-owner": "admin", "demo-family": "can upload", "demo-friend": "can view" };
  const ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
  const ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
  const TRUE = /^(1|t|true|y|yes|on)$/i;
  const utf8 = new TextEncoder();

  const nativeFetch = window.fetch.bind(window);
  const db = { repo: "", albums: new Map(), media: new Map(), audit: [], selections: new Map() };
  let login = null;
  let lastId = "";

  const ready = nativeFetch(new URL("data.json", BASE))
    .then((response) => {
      if (!response.ok) throw new Error(`The demo data could not be loaded (${response.status}).`);
      return response.json();
    })
    .then((data) => {
      db.repo = data.repo;
      for (const album of data.albums) db.albums.set(album.id, { ...album });
      for (const item of data.media) {
        const thumb = item.thumb_src ? new URL(item.thumb_src, BASE).href : null;
        db.media.set(item.id, { ...item, src: new URL(item.src, BASE).href, thumb_src: thumb });
      }
      db.audit = data.audit.slice();
      lastId = [...db.albums.keys(), ...db.media.keys(), ...db.audit.map((entry) => entry._id)].sort().pop() || "";
    });

  class HttpError extends Error {
    constructor(status, detail) {
      super(detail);
      this.status = status;
    }
  }

  const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const now = () => new Date().toISOString().replace(/\.\d+Z$/, "Z");
  const byId = (a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
  const validId = (value) => typeof value === "string" && ID.test(value) && !value.includes("..");
  const json = (payload, status = 200) => new Response(JSON.stringify(payload), { status, headers: { "Content-Type": "application/json" } });

  function decodePart(value) {
    try {
      return decodeURIComponent(value);
    } catch (_) {
      return value;
    }
  }

  // A GitDb-style id: 10 characters of milliseconds, then 16 random ones, so ids sort by time.
  function newId() {
    let time = Date.now();
    let id = "";
    for (let i = 0; i < 10; i += 1) {
      id = ALPHABET[time % 32] + id;
      time = Math.floor(time / 32);
    }
    for (const byte of crypto.getRandomValues(new Uint8Array(16))) id += ALPHABET[byte % 32];
    if (id <= lastId) {
      const chars = lastId.split("");
      for (let i = chars.length - 1; i >= 0; i -= 1) {
        const value = ALPHABET.indexOf(chars[i]) + 1;
        chars[i] = ALPHABET[value % 32];
        if (value < 32) break;
      }
      id = chars.join("");
    }
    lastId = id;
    return id;
  }

  // ------------------------------------------------------------- the "server"
  const access = () => (login ? ACCOUNTS[login] : ANONYMOUS);

  function record(event, fields = {}) {
    const at = now();
    const entry = { _id: newId(), _created_at: at, event, at, login, ip: ADDRESS, user_agent: navigator.userAgent, ...fields };
    for (const key of Object.keys(entry)) if (entry[key] === null || entry[key] === undefined) delete entry[key];
    db.audit.push(entry);
  }

  function requireWrite() {
    if (login && access().can_write) return;
    record("access_denied", { need: "write" });
    if (!login) throw new HttpError(401, "Sign in with GitHub to make changes.");
    throw new HttpError(403, `@${login} cannot write to ${db.repo}.`);
  }

  function payload(body) {
    if (!body || typeof body !== "object" || Array.isArray(body) || body instanceof FormData) throw new HttpError(422, "the request body must be a JSON object");
    return body;
  }

  function cleanText(value, limit, field, { required = false, multiline = false } = {}) {
    let text = typeof value === "string" ? value : "";
    if (multiline) text = text.replace(/\r\n?/g, "\n").replace(/\t/g, " ").replace(/[\x00-\x08\x0b-\x1f\x7f]/g, "");
    else text = text.replace(/[\x00-\x1f\x7f]/g, "");
    text = text.trim();
    if (required && !text) throw new HttpError(422, `${field} is required`);
    if ([...text].length > limit) throw new HttpError(422, `${field} must be at most ${limit} characters`);
    return text;
  }

  function cleanFilename(name) {
    const base = String(name || "").replace(/\\/g, "/").split("/").pop().replace(/[\x00-\x1f\x7f"]/g, "").trim();
    return [...base].slice(0, 200).join("") || "upload";
  }

  function cleanIds(ids) {
    if (!Array.isArray(ids) || !ids.length) throw new HttpError(422, "select at least one photo or video");
    if (ids.length > MAX_SELECTION) throw new HttpError(422, `select at most ${MAX_SELECTION} photos and videos at a time`);
    if (!ids.every(validId)) throw new HttpError(422, "invalid media id");
    return [...new Set(ids)];
  }

  function getAlbum(id) {
    if (!validId(id)) throw new HttpError(404, "invalid album id");
    const album = db.albums.get(id);
    if (!album) throw new HttpError(404, "album not found");
    return album;
  }

  function getMedia(id) {
    if (!validId(id)) throw new HttpError(404, "invalid media id");
    const item = db.media.get(id);
    if (!item) throw new HttpError(404, "photo or video not found");
    return item;
  }

  const albumItems = (albumId) => [...db.media.values()].filter((item) => item.album === albumId).sort(byId);

  const publicAlbum = ({ id, title, description, cover, created_at, updated_at }) => ({ id, title, description, cover, created_at, updated_at });

  const publicMedia = (item) => ({
    id: item.id,
    album: item.album,
    title: item.title,
    description: item.description,
    filename: item.filename,
    kind: item.kind,
    mime: item.mime,
    size: item.size,
    has_thumb: !!item.thumb_src,
    taken_at: item.taken_at,
    uploaded_by: item.uploaded_by,
    created_at: item.created_at,
  });

  // The album items a selection names, refusing ids that are not in it.
  function pick(album, ids) {
    const items = new Map(albumItems(album.id).map((item) => [item.id, item]));
    const missing = ids.filter((id) => !items.has(id)).length;
    if (missing) throw new HttpError(409, `${missing} selected ${missing === 1 ? "item is" : "items are"} no longer in this album; reload and try again`);
    return ids.map((id) => items.get(id));
  }

  // An album losing its cover gets its first remaining photo or video instead.
  function replaceCover(album, gone) {
    if (!album || !gone.has(album.cover)) return;
    const left = albumItems(album.id).find((item) => !gone.has(item.id));
    Object.assign(album, { cover: left ? left.id : null, updated_at: now() });
  }

  function remove(album, items) {
    replaceCover(album, new Set(items.map((item) => item.id)));
    for (const item of items) {
      db.media.delete(item.id);
      for (const url of [item.src, item.thumb_src]) if (url && url.startsWith("blob:")) URL.revokeObjectURL(url);
    }
  }

  function sniff(data) {
    const text = (start, end) => String.fromCharCode(...data.subarray(start, end));
    const starts = (...bytes) => bytes.every((byte, index) => data[index] === byte);
    if (starts(0xff, 0xd8, 0xff)) return "image/jpeg";
    if (starts(0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a)) return "image/png";
    if (["GIF87a", "GIF89a"].includes(text(0, 6))) return "image/gif";
    if (text(0, 4) === "RIFF" && text(8, 12) === "WEBP") return "image/webp";
    if (starts(0x1a, 0x45, 0xdf, 0xa3)) return "video/webm";
    if (text(4, 8) === "ftyp") {
      const brand = text(8, 12);
      if (["heic", "heix", "hevc", "hevx", "heim", "heis", "hevm", "hevs"].includes(brand)) return "image/heic";
      if (["mif1", "msf1"].includes(brand)) return "image/heif";
      if (["avif", "avis"].includes(brand)) return "image/avif";
      if (brand === "qt  ") return "video/quicktime";
      if (brand === "M4V ") return "video/x-m4v";
      if (brand.startsWith("3g")) return "video/3gpp";
      return "video/mp4";
    }
    return null;
  }

  async function digest(data) {
    if (!crypto.subtle) return null; // only in secure contexts; then every upload is new
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", data));
    return Array.from(hash, (byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  function session({ query }) {
    if (TRUE.test(query.get("visit") || "")) record("visit");
    return {
      repo: db.repo,
      signed_in: !!login,
      user: login ? { login, avatar_url: null } : null,
      access: access(),
      audit_enabled: true,
      max_upload_bytes: MAX_UPLOAD,
    };
  }

  function signIn({ body }) {
    const token = payload(body).token;
    if (typeof token !== "string" || !token.trim() || token.length > 512 || /\s/.test(token.trim())) throw new HttpError(422, "paste a GitHub token");
    const name = token.trim().toLowerCase();
    if (!Object.hasOwn(ACCOUNTS, name)) {
      record("sign_in_failed", { login: null });
      throw new HttpError(401, "This demo has no GitHub behind it: sign in as demo-owner, demo-family or demo-friend.");
    }
    login = name;
    record("sign_in");
    return { user: { login, avatar_url: null }, access: access() };
  }

  function signOut() {
    if (login) {
      record("sign_out");
      login = null;
    }
    return { ok: true };
  }

  function listAlbums() {
    const albums = [...db.albums.values()].map((album) => ({ ...publicAlbum(album), count: albumItems(album.id).length }));
    albums.sort((a, b) => (a.created_at < b.created_at ? 1 : a.created_at > b.created_at ? -1 : 0));
    return { albums };
  }

  function createAlbum({ body }) {
    requireWrite();
    const fields = payload(body);
    const created = now();
    const album = {
      id: newId(),
      title: cleanText(fields.title, MAX_TITLE, "title", { required: true }),
      description: cleanText(fields.description, MAX_DESCRIPTION, "description", { multiline: true }),
      cover: null,
      created_at: created,
      updated_at: created,
    };
    db.albums.set(album.id, album);
    record("create_album", { album: album.id });
    return json(publicAlbum(album), 201);
  }

  function showAlbum({ params: [id] }) {
    const album = getAlbum(id);
    record("view_album", { album: album.id });
    return { ...publicAlbum(album), items: albumItems(album.id).map(publicMedia) };
  }

  function editAlbum({ params: [id], body }) {
    requireWrite();
    const fields = payload(body);
    const keys = ["title", "description", "cover"].filter((key) => Object.hasOwn(fields, key));
    if (!keys.length) throw new HttpError(422, "nothing to change");
    const patch = {};
    if (keys.includes("title")) patch.title = cleanText(fields.title, MAX_TITLE, "title", { required: true });
    if (keys.includes("description")) patch.description = cleanText(fields.description, MAX_DESCRIPTION, "description", { multiline: true });
    const cover = keys.includes("cover") ? fields.cover : null;
    const notHere = () => new HttpError(422, "the cover must be a photo or video in this album");
    if (cover !== null && !validId(cover)) throw notHere();
    const album = getAlbum(id);
    if (keys.includes("cover")) {
      if (cover !== null && (!db.media.has(cover) || db.media.get(cover).album !== album.id)) throw notHere();
      patch.cover = cover;
    }
    const changed = Object.entries(patch).filter(([key, value]) => (album[key] || null) !== (value || null));
    if (changed.length) Object.assign(album, Object.fromEntries(changed), { updated_at: now() });
    record("update_album", { album: album.id, fields: [...keys].sort().join(",") });
    return publicAlbum(album);
  }

  function deleteAlbum({ params: [id], query }) {
    requireWrite();
    const album = getAlbum(id);
    const items = albumItems(album.id);
    if (items.length && !TRUE.test(query.get("with_media") || "")) throw new HttpError(409, "remove the photos and videos first");
    remove(null, items);
    db.albums.delete(album.id);
    record("delete_album", { album: id, count: items.length });
    return { ok: true, deleted: items.length };
  }

  function prepareDownload({ params: [id], body }) {
    const album = getAlbum(id);
    const ids = cleanIds(payload(body).ids);
    for (const [key, value] of db.selections) if (value.expires <= Date.now()) db.selections.delete(key);
    const token = Array.from(crypto.getRandomValues(new Uint8Array(18)), (byte) => byte.toString(16).padStart(2, "0")).join("");
    db.selections.set(token, { album: album.id, ids, login, expires: Date.now() + SELECTION_TTL });
    return { url: `/api/albums/${encodeURIComponent(album.id)}/download?selection=${token}` };
  }

  async function zipAlbum({ params: [id], query }) {
    const album = getAlbum(id);
    let items = albumItems(album.id);
    if (query.has("selection")) {
      const found = db.selections.get(query.get("selection"));
      if (!found || found.expires <= Date.now() || found.album !== album.id || found.login !== login) throw new HttpError(404, "This download has expired. Select the items again.");
      const present = new Map(items.map((item) => [item.id, item]));
      items = found.ids.map((mediaId) => present.get(mediaId)).filter(Boolean);
    }
    if (!items.length) throw new HttpError(404, "There is nothing to download.");
    record("download_album", { album: album.id, count: items.length });
    const names = uniqueNames(items.map((item) => safeName(item.filename, item.id)));
    const entries = [];
    const missing = [];
    for (const [index, item] of items.entries()) {
      try {
        const response = await nativeFetch(item.src);
        if (!response.ok) throw new Error(response.statusText);
        entries.push({ name: names[index], data: new Uint8Array(await response.arrayBuffer()), modified: item.created_at });
      } catch (_) {
        missing.push(names[index]);
      }
    }
    if (missing.length) {
      const note = uniqueNames([...names, "MISSING.txt"]).pop();
      const text = `These files could not be read from GitHub and are not in this archive:\n\n${missing.join("\n")}\n`;
      entries.push({ name: note, data: utf8.encode(text), modified: null });
    }
    const filename = `${safeName(album.title, album.id)}.zip`;
    return new Response(zip(entries), { headers: { "Content-Type": "application/zip", "Content-Disposition": `attachment; filename*=UTF-8''${encodeURIComponent(filename)}` } });
  }

  async function upload({ params: [id], body }) {
    requireWrite();
    const file = body instanceof FormData ? body.get("file") : null;
    if (!(file instanceof Blob)) throw new HttpError(422, "choose a photo or video to upload");
    if (file.size > MAX_UPLOAD) throw new HttpError(413, "the file is too large");
    getAlbum(id);
    const data = new Uint8Array(await file.arrayBuffer());
    if (!data.length) throw new HttpError(422, "the file is empty");
    const mime = sniff(data);
    if (!mime) throw new HttpError(415, "only photos and videos can be uploaded");
    let thumb = body.get("thumb");
    let thumbMime = null;
    if (thumb instanceof Blob) {
      thumbMime = sniff(new Uint8Array(await thumb.slice(0, 32).arrayBuffer()));
      if (thumb.size > MAX_THUMB || !["image/jpeg", "image/png", "image/webp"].includes(thumbMime)) thumb = null;
    } else thumb = null;
    const hash = await digest(data);
    const album = getAlbum(id);
    const copy = hash && albumItems(album.id).find((item) => item.sha256 === hash);
    if (copy) return { ...publicMedia(copy), duplicate: true };
    const name = cleanFilename(file.name);
    const dot = name.lastIndexOf(".");
    const created = now();
    const item = {
      id: newId(),
      album: album.id,
      title: [...(dot >= 0 ? name.slice(0, dot) : name)].slice(0, MAX_TITLE).join("") || name,
      description: "",
      filename: name,
      kind: mime.startsWith("video/") ? "video" : "photo",
      mime,
      size: data.length,
      taken_at: null,
      uploaded_by: login,
      created_at: created,
      sha256: hash,
      src: URL.createObjectURL(new Blob([data], { type: mime })),
      thumb_src: thumb ? URL.createObjectURL(new Blob([thumb], { type: thumbMime })) : null,
    };
    db.media.set(item.id, item);
    if (!album.cover) Object.assign(album, { cover: item.id, updated_at: created });
    record("upload", { album: album.id, media: item.id, size: item.size });
    return json({ ...publicMedia(item), duplicate: false }, 201);
  }

  function editMedia({ params: [id], body }) {
    requireWrite();
    const fields = payload(body);
    const keys = ["title", "description"].filter((key) => Object.hasOwn(fields, key));
    if (!keys.length) throw new HttpError(422, "nothing to change");
    const patch = {};
    if (keys.includes("title")) patch.title = cleanText(fields.title, MAX_TITLE, "title", { required: true });
    if (keys.includes("description")) patch.description = cleanText(fields.description, MAX_DESCRIPTION, "description", { multiline: true });
    const item = getMedia(id);
    Object.assign(item, patch);
    record("update_media", { album: item.album, media: item.id, fields: keys.sort().join(",") });
    return publicMedia(item);
  }

  function deleteMedia({ params: [id] }) {
    requireWrite();
    const item = getMedia(id);
    remove(db.albums.get(item.album), [item]);
    record("delete_media", { album: item.album, media: item.id });
    return { ok: true };
  }

  function deleteMany({ params: [id], body }) {
    requireWrite();
    const ids = cleanIds(payload(body).ids);
    const album = getAlbum(id);
    const items = pick(album, ids);
    remove(album, items);
    record("delete_media", { album: id, count: items.length });
    return { deleted: items.length };
  }

  function moveMedia({ params: [id], body }) {
    requireWrite();
    const fields = payload(body);
    const ids = cleanIds(fields.ids);
    const target = fields.album;
    if (typeof target !== "string" || !target) throw new HttpError(422, "choose the album to move to");
    const source = getAlbum(id);
    const destination = getAlbum(target);
    if (source.id === destination.id) throw new HttpError(422, "choose a different album");
    const items = pick(source, ids);
    replaceCover(source, new Set(ids));
    for (const item of items) item.album = destination.id;
    if (!destination.cover) Object.assign(destination, { cover: [...ids].sort()[0], updated_at: now() });
    record("move_media", { album: id, target, count: items.length });
    return { moved: items.length };
  }

  // The day a photo or video counts on in memories, in the viewer's time zone:
  // camera clock times keep their day; video (UTC) and upload times move into the viewer's zone.
  function memoryDate(item, offset, zone) {
    const viewerDay = (value) => {
      const time = Date.parse(value);
      return Number.isNaN(time) ? null : zonedDay(time, offset, zone);
    };
    const taken = typeof item.taken_at === "string" ? item.taken_at : "";
    if (/^\d{4}-\d{2}-\d{2}T/.test(taken) && !Number.isNaN(Date.parse(taken.endsWith("Z") ? taken : `${taken.slice(0, 19)}Z`))) {
      return taken.endsWith("Z") ? viewerDay(taken) : taken.slice(0, 10);
    }
    return typeof item.created_at === "string" ? viewerDay(item.created_at) : null;
  }

  function zonedDay(time, offset, zone) {
    if (!zone) return new Date(time + offset * 60000).toISOString().slice(0, 10);
    const parts = Object.fromEntries(zone.formatToParts(new Date(time)).map(({ type, value }) => [type, value]));
    return `${parts.year}-${parts.month}-${parts.day}`;
  }

  function memories({ query }) {
    const offset = Number(query.get("offset") || 0);
    if (!Number.isInteger(offset) || Math.abs(offset) > 14 * 60) throw new HttpError(422, "offset must be the viewer's UTC offset in minutes");
    const timezone = query.get("timezone");
    let zone = null;
    if (timezone !== null) {
      try {
        zone = new Intl.DateTimeFormat("en-US", { timeZone: timezone, year: "numeric", month: "2-digit", day: "2-digit" });
      } catch (_) {
        throw new HttpError(422, "timezone must be a valid IANA time zone");
      }
    }
    const asked = query.get("date");
    const today = asked === null ? zonedDay(Date.now(), offset, zone) : asked;
    const date = new Date(`${today}T00:00:00Z`);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(today) || Number.isNaN(date.getTime()) || date.toISOString().slice(0, 10) !== today) {
      throw new HttpError(422, "date must look like YYYY-MM-DD");
    }
    const items = [];
    for (const item of db.media.values()) {
      const album = db.albums.get(item.album);
      const day = album && memoryDate(item, offset, zone);
      if (!day || day.slice(5, 7) !== today.slice(5, 7) || day.slice(0, 4) >= today.slice(0, 4)) continue;
      items.push({ ...publicMedia(item), memory_date: day, album_title: album.title });
    }
    items.sort((a, b) => (a.memory_date < b.memory_date ? -1 : a.memory_date > b.memory_date ? 1 : byId(a, b)));
    record("view_memories", { count: items.length });
    return { date: today, items };
  }

  function readAudit({ query }) {
    if (!login || !access().is_admin) {
      record("access_denied", { need: "admin" });
      throw new HttpError(403, "Only repository admins can read the visitor log.");
    }
    const asked = Number(query.get("limit") || 200);
    if (!Number.isInteger(asked)) throw new HttpError(422, "limit must be a whole number");
    const limit = Math.max(1, Math.min(asked, 500));
    const before = query.get("before");
    const event = query.get("event");
    const needle = (query.get("who") || "").trim().replace(/^@+/, "").toLowerCase();
    const events = [];
    let next = null;
    for (let index = db.audit.length - 1; index >= 0; index -= 1) {
      const entry = db.audit[index];
      if (before && entry._id >= before) continue;
      if (event && entry.event !== event) continue;
      if (needle && ![entry.login, entry.attempted_login, entry.ip].some((value) => typeof value === "string" && value.toLowerCase().includes(needle))) continue;
      if (events.length === limit) {
        next = events[limit - 1]._id;
        break;
      }
      events.push({ ...entry });
    }
    return { enabled: true, events, next };
  }

  const routes = [
    ["GET", /^\/api\/health$/, () => ({ status: "ok" })],
    ["GET", /^\/api\/session$/, session],
    ["POST", /^\/api\/login$/, signIn],
    ["POST", /^\/api\/logout$/, signOut],
    ["GET", /^\/api\/albums$/, listAlbums],
    ["POST", /^\/api\/albums$/, createAlbum],
    ["GET", /^\/api\/albums\/([^/]+)$/, showAlbum],
    ["PATCH", /^\/api\/albums\/([^/]+)$/, editAlbum],
    ["DELETE", /^\/api\/albums\/([^/]+)$/, deleteAlbum],
    ["GET", /^\/api\/albums\/([^/]+)\/download$/, zipAlbum],
    ["POST", /^\/api\/albums\/([^/]+)\/download$/, prepareDownload],
    ["POST", /^\/api\/albums\/([^/]+)\/media$/, upload],
    ["POST", /^\/api\/albums\/([^/]+)\/media\/move$/, moveMedia],
    ["POST", /^\/api\/albums\/([^/]+)\/media\/delete$/, deleteMany],
    ["PATCH", /^\/api\/media\/([^/]+)$/, editMedia],
    ["DELETE", /^\/api\/media\/([^/]+)$/, deleteMedia],
    ["GET", /^\/api\/memories$/, memories],
    ["GET", /^\/api\/audit$/, readAudit],
  ];

  // Answers one API request the way the Pixel server would.
  async function respond(method, url, body) {
    try {
      await ready;
    } catch (error) {
      return json({ detail: error.message }, 503);
    }
    let known = false;
    for (const [verb, pattern, handler] of routes) {
      const match = url.pathname.match(pattern);
      if (!match) continue;
      known = true;
      if (verb !== method) continue;
      try {
        const result = await handler({ params: match.slice(1).map(decodePart), query: url.searchParams, body });
        return result instanceof Response ? result : json(result);
      } catch (error) {
        if (error instanceof HttpError) return json({ detail: error.message }, error.status);
        console.error(error);
        return json({ detail: "Internal Server Error" }, 500);
      }
    }
    return known ? json({ detail: "Method Not Allowed" }, 405) : json({ detail: "Not Found" }, 404);
  }

  function apiUrl(value) {
    try {
      const url = new URL(value, location.href);
      return url.origin === location.origin && url.pathname.startsWith("/api/") ? url : null;
    } catch (_) {
      return null;
    }
  }

  // ------------------------------------------------------------ fetch and XHR
  window.fetch = function fetch(input, init = {}) {
    const url = apiUrl(input instanceof Request ? input.url : String(input));
    if (!url) return nativeFetch(input, init);
    const method = String(init.method || (input instanceof Request ? input.method : "GET")).toUpperCase();
    return (async () => {
      let body = init.body;
      if (body === undefined && input instanceof Request && !["GET", "HEAD"].includes(method)) body = await input.clone().text();
      if (typeof body === "string") {
        try {
          body = JSON.parse(body);
        } catch (_) {
          return json({ detail: "the request body is not valid JSON" }, 422);
        }
      }
      await pause(40);
      return respond(method, url, body);
    })();
  };

  // Uploads use XMLHttpRequest for their progress bars: API requests are answered
  // here, after a short pretend upload; anything else goes out as usual.
  class DemoXMLHttpRequest window.XMLHttpRequest {}
})();

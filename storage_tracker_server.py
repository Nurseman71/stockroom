#!/usr/bin/env python3
"""
storage_tracker_server.py

Small local sync server for the Stockroom storage tracker (index.html).
Mirrors the pattern used by media_vault_server.py: serves the static app,
persists a single JSON file to disk, and merges incoming syncs by
`updatedAt` instead of blind-overwriting so two devices can't stomp on
each other.

Run it directly:
    python3 storage_tracker_server.py

Then point the app's Settings > Server URL at this machine, e.g.
    http://localhost:8787
or, once exposed over Tailscale (same pattern as Media Vault):
    https://your-mac.tailnet-name.ts.net:8787

To run it persistently as a LaunchAgent, follow the same plist pattern
you already use for media_vault_server.py — same ProgramArguments style,
just pointed at this script and a port of your choosing.

No third-party dependencies. Standard library only.

Cross-project note: this port (default 8787, override via STOCKROOM_PORT)
is tracked in ~/Jarvis/PROJECTS.md, the shared registry of ports/services/
keys across all local projects on this machine. Check that file before
changing this port or adding another background service, and update its
row there in the same session as the change.
"""

import base64
import hmac
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

# When stdout is redirected to a file (as the LaunchAgent does, via
# StandardOutPath), Python fully buffers it instead of flushing per line.
# Since this process runs forever inside serve_forever(), that buffer
# would never flush on its own — reconfigure it up front so startup
# messages (including the sync token) actually land in the log file.
try:
    sys.stdout.reconfigure(line_buffering=True)
except AttributeError:
    pass  # older Python without reconfigure(); the flush=True calls below still cover it

# Which clients are trusted enough to be handed the sync token in the
# page itself (see _send_index_with_token). Tailscale assigns every node
# an address in 100.64.0.0/10, so "arrived over the tailnet" is a simple
# range check; loopback covers the Mac talking to itself.
#
# The server binds 0.0.0.0, which means anything on the home LAN can also
# reach it. Those clients still get the app, but not the credential --
# they see an empty shelf, exactly like any stranger's browser.
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def is_trusted_client(addr):
    """True for tailnet peers and this machine; False for LAN and anything else."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    # IPv6-mapped IPv4 (::ffff:100.x.y.z) arrives on dual-stack sockets.
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip in TAILSCALE_NET


PORT = int(os.environ.get("STOCKROOM_PORT", "8787"))
BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "stockroom_data.json"
INDEX_FILE = BASE_DIR / "index.html"
TOKEN_FILE = BASE_DIR / "stockroom_token.txt"
# Extra users (family members), each with their own token and a
# per-user "may delete" switch -- managed from the Users page. See
# the "Users" section below. Gitignored; the backup script captures it.
USERS_FILE = BASE_DIR / "stockroom_users.json"
USERS_PAGE_FILE = BASE_DIR / "users.html"
# Builds the iPhone app with one user's token baked in and installs it on a
# connected phone; the Users page drives it (see "Installing on a phone").
INSTALL_SCRIPT = BASE_DIR / "ios" / "install-for.sh"
PHOTOS_DIR = BASE_DIR / "photos"
ICONS_DIR = BASE_DIR / "icons"
ICON_CONTENT_TYPES = {
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}
GEMINI_KEY_FILE = BASE_DIR / "gemini_api_key.txt"
GIT_DIR = BASE_DIR / ".git"
TOMBSTONE_MAX_AGE_DAYS = 30

# ---- Multiple photos per box (Oct 2026) ----
# A box's photos are listed, cover first, in its `photos` array of
# filenames. `photoFilename` is kept equal to photos[0] so clients that
# predate the list (the GitHub Pages copy, an older iPhone build) still
# show the cover. Every filename belongs to exactly one box: the box's
# original photo is "<id>.jpg" and each extra one is "<id>-<suffix>.jpg".
# Tying the name to the id means a crafted `photos` entry can never point
# at (and later prune) another box's photo.
MAX_PHOTOS_PER_BOX = 6
PHOTO_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,64}(-[A-Za-z0-9]{1,16})?$")
# Photos no box references any more (removed in the editor) are moved
# here rather than deleted, and only deleted after TOMBSTONE_MAX_AGE_DAYS
# -- the same undo window a deleted box gets. If a box references one
# again (an older device re-syncs), it is moved back.
REMOVED_PHOTOS_SUBDIR = "removed"
# An upload can reach the server before the box metadata that references
# it (the iPhone app uploads first), so a brand-new unreferenced file is
# left alone for this long before it counts as an orphan.
ORPHAN_GRACE_SECONDS = 24 * 3600

# Universal Links for the native iPhone app (ios/). iOS fetches this file to
# confirm the app may open https://<host>/stockroom/?boxid=... links -- i.e.
# scanning a printed label with the stock Camera app opens the app instead of
# the web page. iOS ignores links that carry a port, so labels must use
# Tailscale's :443, where this server is mounted at /stockroom (the rest of
# :443 belongs to another service, so only /stockroom/ is claimed). It names only the app's ID (team + bundle id, both already public in
# ios/Stockroom.xcodeproj), so it is served without the sync token.
APPLE_APP_ID = "6SPRFTQDT5.com.christopherreiter.Stockroom"
APPLE_APP_SITE_ASSOCIATION = {
    "applinks": {
        "details": [{
            "appIDs": [APPLE_APP_ID],
            "components": [
                {"/": "/stockroom/", "?": {"boxid": "*"}, "comment": "printed box labels"},
                {"/": "/stockroom/index.html", "?": {"boxid": "*"}, "comment": "printed box labels"},
            ],
        }]
    }
}

# Google renames/retires Gemini model IDs often (multiple times in 2026
# alone) — if identify-photo starts failing with a 404-ish "model not
# found" error, check https://ai.google.dev/gemini-api/docs/models for
# the current flash-tier model name and update this one constant.
GEMINI_MODEL = "gemini-3.5-flash"
GEMINI_API_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
GEMINI_PROMPT = (
    "List the distinct individual items visible in this photo of the "
    "contents of a storage box. Respond with ONLY the item names, one "
    "per line — no numbering, no bullets, no extra commentary, no "
    "markdown formatting."
)

PHOTOS_DIR.mkdir(exist_ok=True)

_lock = threading.Lock()


def get_sync_token():
    """
    Reads STOCKROOM_TOKEN from the environment if set (e.g. in the
    LaunchAgent plist) — otherwise generates one on first run and
    persists it to TOKEN_FILE (0600 permissions) so it survives restarts
    without needing manual setup. Either way, print it once at startup
    so it can be copied into the app's Settings panel.
    """
    env_token = os.environ.get("STOCKROOM_TOKEN", "").strip()
    if env_token:
        return env_token
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    token = secrets.token_hex(16)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass
    return token


def get_gemini_api_key():
    """
    Unlike the sync token, this can't be auto-generated — it has to be a
    key you created yourself in Google AI Studio. Checks GEMINI_API_KEY
    in the environment first (e.g. set in the LaunchAgent plist),
    otherwise reads it from GEMINI_KEY_FILE. Returns "" (not None) if
    neither is set, so the identify-photo endpoint can respond with a
    clear "not configured" message instead of crashing.
    """
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key
    if GEMINI_KEY_FILE.exists():
        return GEMINI_KEY_FILE.read_text(encoding="utf-8").strip()
    return ""


SYNC_TOKEN = get_sync_token()


# ---- Users (Nov 2026) ----
# The owner (SYNC_TOKEN) can always do everything. Each extra user --
# Christopher's family -- gets their own token and a canDelete switch he
# flips on the Users page (/users, on this Mac only). This exists to
# prevent ACCIDENTAL deletes, not to stop a determined person:
#   * the apps hide their delete controls when the sync reply says
#     canDelete is false, and
#   * the server drops any delete a locked user sends anyway (a phone that
#     deleted something before it picked up the new setting).
# The file is re-read on every request, so a switch takes effect on the
# user's next sync -- no restart.
_users_lock = threading.Lock()


def load_users():
    """The users list, or [] if the file is missing or unreadable."""
    try:
        with USERS_FILE.open("r", encoding="utf-8") as f:
            users = json.load(f).get("users", [])
    except (OSError, json.JSONDecodeError, AttributeError):
        return []
    return [u for u in users if isinstance(u, dict) and u.get("id") and u.get("token")]


def save_users(users):
    tmp = USERS_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump({"users": users}, f, indent=2)
    try:
        os.chmod(tmp, 0o600)  # holds tokens, same as stockroom_token.txt
    except OSError:
        pass
    tmp.replace(USERS_FILE)


def add_user(name, can_delete=False):
    """Create a user with a fresh token. Returns the new user dict."""
    name = str(name).strip()[:40]
    if not name:
        raise ValueError("name is required")
    with _users_lock:
        users = load_users()
        if any(u.get("name", "").lower() == name.lower() for u in users):
            raise ValueError(f"there is already a user called {name}")
        user = {
            "id": "u_" + secrets.token_hex(4),
            "name": name,
            "token": secrets.token_hex(16),
            "canDelete": bool(can_delete),
            "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        users.append(user)
        save_users(users)
    return user


def update_user(user_id, **changes):
    """Apply `changes` to one user (canDelete, token). Returns it, or None."""
    with _users_lock:
        users = load_users()
        for user in users:
            if user["id"] == user_id:
                user.update(changes)
                save_users(users)
                return user
    return None


def remove_user(user_id):
    with _users_lock:
        users = load_users()
        kept = [u for u in users if u["id"] != user_id]
        if len(kept) == len(users):
            return False
        save_users(kept)
    return True


def principal_for_token(token):
    """Who a token belongs to: the owner, a user, or None.

    Returns {"owner": bool, "name": str, "canDelete": bool}.
    """
    if not token:
        return None
    if hmac.compare_digest(token, SYNC_TOKEN):
        return {"owner": True, "name": "Owner", "canDelete": True}
    for user in load_users():
        if hmac.compare_digest(token, str(user["token"])):
            return {"owner": False, "name": user.get("name", ""),
                    "canDelete": bool(user.get("canDelete"))}
    return None


def apply_delete_lock(existing_items, incoming_items):
    """Strip deletes out of a sync from a user who may not delete.

    * A tombstone for a box that is live on the server (or that the server
      has never seen) is dropped, so the server's copy stands.
    * A photo the server's copy has but the incoming copy lacks is put back
      at the end of the list, so removing a photo is blocked too.
    Everything else -- adding boxes and photos, editing -- passes through.
    """
    by_id = {i["id"]: i for i in existing_items if isinstance(i, dict) and "id" in i}
    result = []
    for item in incoming_items:
        if not isinstance(item, dict):
            result.append(item)
            continue
        current = by_id.get(item.get("id"))
        live_on_server = current is not None and not current.get("deleted")
        if item.get("deleted"):
            if current is None or live_on_server:
                continue
            result.append(item)  # already deleted on the server: harmless
            continue
        if live_on_server:
            names = item_photo_filenames(item)
            missing = [n for n in item_photo_filenames(current) if n not in names]
            if missing:
                item = dict(item)
                item["photos"] = names + missing
                normalize_photos(item)
        result.append(item)
    return result


# ---- Installing on a phone (Users page "Install on iPhone") ----
# The page lists iPhones connected to this Mac (devicectl), and runs
# ios/install-for.sh for the chosen user and phone in the background,
# one install at a time; the page polls install_status() for progress.
UDID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
INSTALL_LOG_LINES = 200
_install_lock = threading.Lock()
_install_job = {"state": "idle"}


def parse_devicectl_devices(data):
    """Paired physical iPhones from `devicectl list devices` JSON output."""
    phones = []
    for d in (data or {}).get("result", {}).get("devices", []):
        hw = d.get("hardwareProperties", {}) or {}
        dp = d.get("deviceProperties", {}) or {}
        cp = d.get("connectionProperties", {}) or {}
        if hw.get("platform") != "iOS" or hw.get("reality") == "virtual":
            continue
        if cp.get("pairingState") != "paired" or not UDID_RE.match(str(hw.get("udid", ""))):
            continue
        phones.append({
            "udid": hw["udid"],
            "name": dp.get("name", "iPhone"),
            "model": hw.get("marketingName", ""),
            "pluggedIn": cp.get("transportType") == "wired",
        })
    phones.sort(key=lambda ph: (not ph["pluggedIn"], ph["name"].lower()))
    return phones


def list_connected_iphones():
    """Raises RuntimeError with a readable message if devicectl fails."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "devices.json"
        try:
            subprocess.run(["xcrun", "devicectl", "list", "devices", "--json-output", str(out)],
                           capture_output=True, timeout=60, check=True)
            return parse_devicectl_devices(json.loads(out.read_text(encoding="utf-8")))
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as e:
            raise RuntimeError(f"Couldn't list iPhones (is Xcode installed?): {e}")


def install_status():
    with _install_lock:
        return {k: (list(v) if isinstance(v, list) else v) for k, v in _install_job.items()}


def start_install(user, udid, device_name):
    """Start install-for.sh in the background. Returns False if one is running."""
    global _install_job
    with _install_lock:
        if _install_job.get("state") == "running":
            return False
        _install_job = {"state": "running", "userId": user["id"], "user": user["name"],
                        "device": device_name, "log": [], "started": datetime.now(timezone.utc).isoformat()}
        job = _install_job
    threading.Thread(target=_run_install, args=(job, user, udid, device_name), daemon=True).start()
    return True


def _run_install(job, user, udid, device_name):
    # An argument list, never a shell string: the name and udid can't inject.
    # Via bash explicitly, so a lost executable bit (it happens when files
    # are copied around) doesn't matter.
    cmd = ["/bin/bash", str(INSTALL_SCRIPT), "--device", udid, "--device-name", device_name, "--yes", user["name"]]
    ok = False
    try:
        # errors="replace": bash and xcodebuild can print bytes that aren't
        # valid UTF-8; a strict decode used to kill this thread mid-install
        # and leave the page on "Building…" forever.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                errors="replace", cwd=str(BASE_DIR))
        for line in proc.stdout:
            with _install_lock:
                job["log"].append(line.rstrip("\n"))
                del job["log"][:-INSTALL_LOG_LINES]
        ok = proc.wait() == 0
        if ok:
            update_user(user["id"], phoneName=device_name, phoneUDID=udid,
                        installedAt=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    except OSError as e:
        ok = False
        with _install_lock:
            job["log"].append(f"Couldn't start the installer: {e}")
    except Exception as e:  # never leave the job stuck on "running"
        ok = False
        with _install_lock:
            job["log"].append(f"Installer stopped unexpectedly: {e}")
    finally:
        with _install_lock:
            job["state"] = "done" if ok else "failed"


# The Users page and its API hand out every token, so they answer only a
# browser on this Mac talking to the server directly. Requests that come
# in through Tailscale serve ALSO arrive from 127.0.0.1, so loopback alone
# is not enough: tailscale serve adds forwarding/identity headers, and a
# request carrying any of them is refused. The Host check stops a web
# page from reaching it via DNS rebinding.
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
_FORWARD_HEADER_PREFIXES = ("x-forwarded-", "tailscale-", "forwarded", "x-real-ip")


def is_direct_local_request(client_addr, headers):
    try:
        ip = ipaddress.ip_address(client_addr)
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if not ip.is_loopback:
        return False
    for key in headers.keys():
        if key.lower().startswith(_FORWARD_HEADER_PREFIXES):
            return False
    host = (headers.get("Host") or "").strip().lower()
    if host.startswith("["):
        host = host.split("]", 1)[0] + "]"
    else:
        host = host.rsplit(":", 1)[0] if ":" in host else host
    return host in _LOCAL_HOSTS
# NOTE: the Gemini key is deliberately NOT cached at startup — it's read
# fresh on every identify request so swapping in a new key only needs the
# file saved, not a server restart.


def get_git_short_sha():
    """
    Read the checked-out commit straight from .git -- no subprocess, no
    git dependency. This server is stdlib-only on purpose and runs under
    launchd's minimal environment, where git may not be on PATH.

    Handles all three shapes HEAD can take: a symbolic ref to a loose
    ref file, a symbolic ref whose target lives in packed-refs, and a
    detached HEAD (where HEAD *is* the sha).
    """
    try:
        head = (GIT_DIR / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head.startswith("ref:"):
        return head[:7] or None
    ref = head.partition("ref:")[2].strip()
    try:
        return (GIT_DIR / ref).read_text(encoding="utf-8").strip()[:7]
    except OSError:
        pass
    try:
        for line in (GIT_DIR / "packed-refs").read_text(encoding="utf-8").splitlines():
            if line.startswith("#") or not line.strip():
                continue
            sha, _, name = line.partition(" ")
            if name.strip() == ref:
                return sha[:7]
    except OSError:
        pass
    return None


def get_build_stamp():
    """
    Identify WHICH copy of the app the browser is looking at.

    Two copies of index.html are live at once -- this server and the
    GitHub Pages deploy -- and they drift. Telling them apart has cost
    real debugging time more than once (a fix verified on the Mac while
    the phone still ran the old deployed code).

    Only this server injects the stamp, so a page WITHOUT one is the
    Pages copy. The absence is as informative as the value.

    Computed per request rather than cached at startup, because
    index.html is edited live and re-read per request -- caching would
    make the stamp lie exactly when it matters. The sha is the last
    COMMIT; the index.html mtime is what catches uncommitted edits on
    top of it.
    """
    parts = []
    sha = get_git_short_sha()
    if sha:
        parts.append(sha)
    try:
        mtime = datetime.fromtimestamp(INDEX_FILE.stat().st_mtime)
        parts.append("index.html " + mtime.strftime("%Y-%m-%d %H:%M"))
    except OSError:
        pass
    return " \u00b7 ".join(parts) if parts else "unknown"


def load_data():
    if not DATA_FILE.exists():
        return {"items": []}
    try:
        with DATA_FILE.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {"items": []}


def save_data(data):
    tmp = DATA_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    tmp.replace(DATA_FILE)


def merge_items(existing_items, incoming_items):
    """Newest updatedAt wins per id; never silently drops one side's edits."""
    by_id = {item["id"]: item for item in existing_items if "id" in item}
    for item in incoming_items:
        item_id = item.get("id")
        if not item_id:
            continue
        current = by_id.get(item_id)
        if current is None:
            by_id[item_id] = item
            continue
        current_ts = current.get("updatedAt", "")
        incoming_ts = item.get("updatedAt", "")
        if incoming_ts >= current_ts:
            by_id[item_id] = item
    return list(by_id.values())


def prune_old_tombstones(items, max_age_days=TOMBSTONE_MAX_AGE_DAYS):
    """
    Deleted items are kept as tombstones (deleted: true) so the deletion
    can win future sync merges — but keeping them forever would grow the
    file without bound. Once a tombstone is older than max_age_days, any
    device that still disagreed has had ample time to sync, so it's safe
    to drop for good. Its photo file (if any) is cleaned up alongside it.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    kept = []
    for item in items:
        if not item.get("deleted"):
            kept.append(item)
            continue
        raw_ts = item.get("updatedAt", "")
        try:
            ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        except ValueError:
            kept.append(item)  # unparsable timestamp: keep it, don't guess
            continue
        if ts >= cutoff:
            kept.append(item)
            continue
        # Old enough to prune — drop the item and every photo file it owned.
        item_id = item.get("id", "")
        names = item_photo_filenames(item)
        legacy = f"{item_id}.jpg"
        if legacy not in names:
            names.append(legacy)
        for name in names:
            photo_path = photo_path_for_id(name[:-4])
            if photo_path is not None and photo_path.exists():
                try:
                    photo_path.unlink()
                except OSError:
                    pass
    return kept


def photo_belongs_to(filename, item_id):
    """True if `filename` is a valid photo name owned by box `item_id`."""
    if not isinstance(filename, str) or not filename.endswith(".jpg") or not item_id:
        return False
    key = filename[:-4]
    if not PHOTO_KEY_RE.match(key):
        return False
    return key == item_id or key.startswith(item_id + "-")


def item_photo_filenames(item):
    """
    The box's photo filenames, cover first, de-duplicated, keeping only
    names that belong to this box.

    `photoFilename` is folded in at the front when the list doesn't
    already have it: that is what an older client writes when it sets a
    box's (only) photo without knowing about `photos`.
    """
    item_id = item.get("id", "")
    raw = item.get("photos")
    names = list(raw) if isinstance(raw, list) else []
    cover = item.get("photoFilename")
    if cover and cover not in names:
        names.insert(0, cover)
    seen, result = set(), []
    for name in names:
        if name in seen or not photo_belongs_to(name, item_id):
            continue
        seen.add(name)
        result.append(name)
    return result


def normalize_photos(item):
    """
    Make `photos` and `photoFilename` agree on an incoming item, in place.

    Items that have never had a photo are left untouched (no keys added).
    The list is NOT truncated to MAX_PHOTOS_PER_BOX here -- the clients
    enforce the cap; silently dropping a photo on the server would be
    data loss.
    """
    if "photos" not in item and not item.get("photoFilename"):
        return item
    names = item_photo_filenames(item)
    item["photos"] = names
    item["photoFilename"] = names[0] if names else None
    return item


def sweep_orphan_photos(items, now=None):
    """
    Move photo files that no box references into photos/removed/, restore
    any that are referenced again, and delete ones that have sat in
    removed/ longer than TOMBSTONE_MAX_AGE_DAYS.

    Tombstones count as references, so a deleted box's photos stay put
    until prune_old_tombstones removes the box (and unlinks them).
    Returns (moved, restored, deleted) counts.
    """
    now = now if now is not None else datetime.now(timezone.utc).timestamp()
    referenced = set()
    for item in items:
        referenced.update(item_photo_filenames(item))
    removed_dir = PHOTOS_DIR / REMOVED_PHOTOS_SUBDIR
    moved = restored = deleted = 0

    if removed_dir.is_dir():
        for path in removed_dir.glob("*.jpg"):
            try:
                if path.name in referenced:
                    target = PHOTOS_DIR / path.name
                    if not target.exists():
                        path.replace(target)
                        restored += 1
                elif now - path.stat().st_mtime > TOMBSTONE_MAX_AGE_DAYS * 86400:
                    path.unlink()
                    deleted += 1
            except OSError:
                pass

    for path in PHOTOS_DIR.glob("*.jpg"):
        if path.name in referenced:
            continue
        try:
            if now - path.stat().st_mtime < ORPHAN_GRACE_SECONDS:
                continue
            removed_dir.mkdir(exist_ok=True)
            target = removed_dir / path.name
            path.replace(target)
            # Start the 30-day clock now, not at the original upload.
            os.utime(target, (now, now))
            moved += 1
        except OSError:
            pass
    return moved, restored, deleted


def photo_path_for_id(photo_key):
    """
    Deterministic filename (<key>.jpg) so the client never needs the server
    to tell it what a photo got saved as. The key is a box id (the box's
    first photo) or "<box id>-<suffix>" (each further photo).

    Only letters, digits and underscores, plus one "-<suffix>", are
    accepted -- no separators, dots or parent references -- so a crafted
    key can't escape PHOTOS_DIR.
    """
    if not photo_key or not PHOTO_KEY_RE.match(photo_key):
        return None
    return PHOTOS_DIR / f"{photo_key}.jpg"


def icon_path_for(name):
    """
    Resolve an /icons/<name> request to a real file, or None.

    do_GET used to handle only /, /index.html, /photos/ and /api/*, so
    every icons/ request 404'd. That went unnoticed because the GitHub
    Pages copy serves them fine -- but a phone loading the app from THIS
    server (which is where printed labels now point) got no icon, and
    Add to Home Screen silently fell back to Safari's page snapshot.

    Icons are the one thing served without a token, deliberately: Safari
    fetches apple-touch-icon and favicon with no app context, so gating
    them would leave the very bug this fixes. They are generic app
    chrome, not user data.

    Defence in depth, same posture as photo_path_for_id: reject any name
    carrying a separator or parent reference, allow only known image
    suffixes, then re-check that the RESOLVED path is still inside
    ICONS_DIR -- so neither a crafted name nor a symlink placed in
    icons/ can be used to read a file elsewhere on disk.
    """
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    suffix = Path(name).suffix.lower()
    if suffix not in ICON_CONTENT_TYPES:
        return None
    candidate = (ICONS_DIR / name).resolve()
    try:
        candidate.relative_to(ICONS_DIR.resolve())
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    return candidate


GEMINI_PROMPT_MULTI = (
    "These photos all show the contents of the SAME storage box, from "
    "different angles or layers. List the distinct individual items "
    "visible across all of them, naming each item only once even if it "
    "appears in several photos. Respond with ONLY the item names, one "
    "per line — no numbering, no bullets, no extra commentary, no "
    "markdown formatting."
)


def identify_items_in_photo(photo_bytes):
    """Single-photo form, kept for callers that predate multi-photo boxes."""
    return identify_items_in_photos([photo_bytes])


def identify_items_in_photos(photos_bytes):
    """
    Sends the box's photos (one or more, in one request) to Gemini's
    generateContent endpoint and returns the plain-text list of items it
    names. Raises RuntimeError with a message
    already safe to show the user on any failure (missing key, network
    issue, Gemini error response, or an empty/blocked result).
    """
    api_key = get_gemini_api_key()
    if not api_key:
        raise RuntimeError(
            "No Gemini API key configured on the server. Create one at "
            "https://aistudio.google.com/apikey and save it to "
            f"{GEMINI_KEY_FILE.name} next to the server script, or set "
            "the GEMINI_API_KEY environment variable."
        )
    # Deliberately no prefix check here. AI Studio issues keys in at least
    # two formats -- the old "AIzaSy..." and the newer "AQ.Ab8..." -- and
    # Google may add more, so validating the shape only creates false
    # rejections. Let Google decide whether the key is good; the 401/403
    # branch below turns its answer into a readable message.
    if api_key == "PASTE_KEY_HERE" or any(c.isspace() for c in api_key):
        raise RuntimeError(
            f"{GEMINI_KEY_FILE.name} doesn't contain a usable key -- it still "
            "has placeholder text or stray whitespace in it."
        )

    parts = [
        {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(b).decode("ascii")}}
        for b in photos_bytes
    ]
    parts.append({"text": GEMINI_PROMPT_MULTI if len(photos_bytes) > 1 else GEMINI_PROMPT})
    request_body = json.dumps({"contents": [{"parts": parts}]}).encode("utf-8")

    # Key goes in the header rather than the query string so it never
    # lands in URLs, proxy logs, or this server's own access log.
    req = urllib.request.Request(
        GEMINI_API_URL,
        data=request_body,
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            response_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        if e.code in (401, 403):
            raise RuntimeError(
                "Gemini rejected the API key. Create a fresh one at "
                f"https://aistudio.google.com/apikey and save it to "
                f"{GEMINI_KEY_FILE.name}. (Details: {detail})"
            )
        raise RuntimeError(f"Gemini API error ({e.code}): {detail}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Couldn't reach Gemini API: {e.reason}")
    except (TimeoutError, OSError) as e:
        raise RuntimeError(f"Gemini API request timed out or failed: {e}")

    try:
        candidates = response_data.get("candidates", [])
        text = candidates[0]["content"]["parts"][0]["text"].strip()
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("Gemini didn't return a usable result for this photo (it may have been blocked).")
    if not text:
        raise RuntimeError("Gemini returned an empty result for this photo.")
    return text


class Handler(BaseHTTPRequestHandler):
    def _parsed_path_and_token(self):
        """
        Token travels as a query param (?token=...), not a custom header —
        deliberately, to avoid the CORS "preflight" check a custom header
        would trigger, which iOS Safari has long-standing problems with.
        Same approach media_vault_server.py uses, for the same reason.
        """
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        token = query.get("token", [""])[0]
        return parsed.path, token

    def _token_ok(self, token):
        """Owner or any user. What a user may do is checked separately."""
        return principal_for_token(token) is not None

    def _send_json(self, status, payload, cors=True, no_store=False):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if cors:
            self.send_header("Access-Control-Allow-Origin", "*")
        if no_store:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_index_with_token(self):
        """Serve index.html with this server's sync token injected.

        Lets a same-origin page self-configure; see the call site for
        the security trade-off.
        """
        if not INDEX_FILE.exists():
            self.send_error(404, "Not found")
            return
        html = INDEX_FILE.read_text(encoding="utf-8")
        # The build stamp goes to EVERY client -- it identifies which copy
        # of the app this is and reveals nothing (the repo is public).
        # The token stays gated on is_trusted_client.
        payload = {"build": get_build_stamp()}
        if is_trusted_client(self.client_address[0]):
            payload["token"] = SYNC_TOKEN
        # json.dumps handles the quoting; the token is hex and the stamp
        # is a sha plus a formatted date, so there is nothing here that
        # could close the script tag early.
        bootstrap = (
            "<script>window.__STOCKROOM_BOOTSTRAP__ = "
            + json.dumps(payload)
            + ";</script>"
        )
        if "</head>" in html:
            html = html.replace("</head>", bootstrap + "\n</head>", 1)
        else:
            html = bootstrap + html
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Never let a proxy or browser cache a response carrying the token.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # Content-Length is attacker-controlled and rfile.read() will happily
    # allocate whatever it is told to. Photos arrive as base64 data URLs
    # (~33% larger than the raw JPEG) and the client compresses to 900px
    # at q0.62, so a few hundred KB is typical -- 10MB is generous
    # headroom, not a tight fit. Metadata syncs are far smaller.
    MAX_BODY_BYTES = 10 * 1024 * 1024

    def _read_body(self):
        """
        Read a request body, or respond with an error and return None.

        Callers MUST treat None as "a response has already been sent,
        stop here". On the error paths the body is deliberately never
        read: protocol_version is left at HTTP/1.0, so the connection
        closes after the response and there is no keep-alive stream left
        to desynchronise.
        """
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            # Previously this raised ValueError straight out of do_POST,
            # dropping the connection with a traceback in server.err.
            self._send_json(400, {"error": "invalid Content-Length"})
            return None
        if length < 0:
            self._send_json(400, {"error": "invalid Content-Length"})
            return None
        if length > self.MAX_BODY_BYTES:
            # 413 rather than 400 so a client can distinguish "too big"
            # from "malformed" without parsing the message.
            self._send_json(413, {
                "error": f"request body too large (limit {self.MAX_BODY_BYTES} bytes)"
            })
            return None
        return self.rfile.read(length) if length else b"{}"

    def _send_file(self, path, content_type, cache_control=None):
        if not path.exists():
            self.send_error(404, "Not found")
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        path, token = self._parsed_path_and_token()
        if path == "/api/data":
            who = principal_for_token(token)
            if who is None:
                self._send_json(401, {"error": "Invalid or missing token"})
                return
            with _lock:
                data = load_data()
            data["canDelete"] = who["canDelete"]
            self._send_json(200, data)
        elif path == "/users":
            if not is_direct_local_request(self.client_address[0], self.headers):
                self.send_error(403, "The Users page only opens on the Stockroom Mac itself, at http://localhost:%d/users" % PORT)
                return
            self._send_users_page()
        elif path == "/api/users":
            if not self._users_api_allowed(token):
                return
            self._send_json(200, {"users": load_users()}, cors=False, no_store=True)
        elif path == "/api/install/devices":
            if not self._users_api_allowed(token):
                return
            try:
                self._send_json(200, {"devices": list_connected_iphones()}, cors=False, no_store=True)
            except RuntimeError as e:
                self._send_json(502, {"error": str(e)}, cors=False)
        elif path == "/api/install/status":
            if not self._users_api_allowed(token):
                return
            self._send_json(200, install_status(), cors=False, no_store=True)
        elif path.startswith("/photos/"):
            if not self._token_ok(token):
                self._send_json(401, {"error": "Invalid or missing token"})
                return
            filename = path[len("/photos/"):]
            item_id = filename[:-4] if filename.endswith(".jpg") else filename
            photo_path = photo_path_for_id(item_id)
            if photo_path is None or not photo_path.exists():
                self.send_error(404, "Not found")
                return
            body = photo_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            # `private`, not `public`: this response is gated on a sync
            # token, and `public` explicitly licenses shared caches to
            # store an authenticated response. The long max-age is still
            # correct -- photoSrc() in index.html cache-busts these URLs
            # with the item's updatedAt, so a replaced photo arrives at a
            # NEW url rather than waiting out the TTL.
            self.send_header("Cache-Control", "private, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
        elif path.startswith("/icons/"):
            icon_path = icon_path_for(path[len("/icons/"):])
            if icon_path is None:
                self.send_error(404, "Not found")
                return
            # _send_file has existed unused since this server was written;
            # this is its first caller.
            self._send_file(icon_path, ICON_CONTENT_TYPES[icon_path.suffix.lower()])
        elif path == "/sw.js":
            # no-store: a stale service worker is the hardest kind of
            # stale copy to clear, and this app has already paid for
            # stale copies once (see the two-live-copies problem).
            self._send_file(BASE_DIR / "sw.js", "text/javascript; charset=utf-8", "no-store")
        elif path == "/.well-known/apple-app-site-association":
            # Must be served as JSON over HTTPS with no redirect; Tailscale
            # provides the HTTPS (see stockroom-ios-app notes).
            body = json.dumps(APPLE_APP_SITE_ASSOCIATION).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/manifest.webmanifest":
            self._send_file(BASE_DIR / "manifest.webmanifest", "application/manifest+json; charset=utf-8")
        elif path in ("/", "/index.html"):
            # The app shell itself stays open, and we inject this
            # server's own sync token into the copy we serve. A browser
            # that loads the app FROM this server -- e.g. a phone that
            # just scanned a printed box label -- is then configured
            # automatically and shows the box, with no trip through
            # Settings and no token typed on a phone keyboard.
            #
            # The token only goes to clients on the tailnet or on this
            # machine -- see is_trusted_client. A device on the home LAN
            # can still load the app shell, but gets no credential and so
            # sees an empty shelf. Other origins (the GitHub Pages copy)
            # are unaffected and must still be configured by hand.
            self._send_index_with_token()
        else:
            self.send_error(404, "Not found")

    def do_POST(self):
        path, token = self._parsed_path_and_token()

        if path == "/api/identify-photo":
            if not self._token_ok(token):
                self._send_json(401, {"error": "Invalid or missing token"})
                return
            raw = self._read_body()
            if raw is None:
                return
            try:
                payload = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                self._send_json(400, {"error": "invalid JSON"})
                return
            # `photos` (a list of data URLs, cover first) since multi-photo
            # boxes; `data` (one data URL) from clients that predate them.
            data_urls = payload.get("photos")
            if not isinstance(data_urls, list) or not data_urls:
                data_urls = [payload.get("data", "")]
            if len(data_urls) > MAX_PHOTOS_PER_BOX:
                self._send_json(400, {"error": f"at most {MAX_PHOTOS_PER_BOX} photos per request"})
                return
            photos_bytes = []
            for data_url in data_urls:
                if not isinstance(data_url, str):
                    self._send_json(400, {"error": "invalid photo data"})
                    return
                b64 = data_url.split(",", 1)[1] if "," in data_url else data_url
                try:
                    photo_bytes = base64.b64decode(b64)
                except (ValueError, TypeError):
                    self._send_json(400, {"error": "invalid photo data"})
                    return
                if not photo_bytes:
                    self._send_json(400, {"error": "invalid photo data"})
                    return
                photos_bytes.append(photo_bytes)
            try:
                items_text = identify_items_in_photos(photos_bytes)
            except RuntimeError as e:
                self._send_json(502, {"error": str(e)})
                return
            self._send_json(200, {"items": items_text})
            return

        if path.startswith("/api/photos/"):
            if not self._token_ok(token):
                self._send_json(401, {"error": "Invalid or missing token"})
                return
            photo_key = path[len("/api/photos/"):]
            photo_path = photo_path_for_id(photo_key)
            if photo_path is None:
                self._send_json(400, {"error": "invalid id"})
                return
            raw = self._read_body()
            if raw is None:
                return
            try:
                payload = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                self._send_json(400, {"error": "invalid JSON"})
                return
            data_url = payload.get("data", "")
            # Expect a data URL like "data:image/jpeg;base64,....";
            # tolerate raw base64 too in case the client ever sends that.
            b64 = data_url.split(",", 1)[1] if "," in data_url else data_url
            try:
                photo_bytes = base64.b64decode(b64)
            except (ValueError, TypeError):
                self._send_json(400, {"error": "invalid photo data"})
                return
            tmp_path = photo_path.with_suffix(".tmp")
            with _lock:
                tmp_path.write_bytes(photo_bytes)
                tmp_path.replace(photo_path)
            self._send_json(200, {"filename": photo_path.name})
            return

        if path == "/api/users":
            self._handle_users_post(token)
            return

        if path == "/api/install":
            self._handle_install_post(token)
            return

        if path != "/api/data":
            self.send_error(404, "Not found")
            return
        who = principal_for_token(token)
        if who is None:
            self._send_json(401, {"error": "Invalid or missing token"})
            return
        raw = self._read_body()
        if raw is None:
            return
        try:
            incoming = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid JSON"})
            return

        incoming_items = incoming.get("items", [])
        incoming_items = [
            normalize_photos(item) if isinstance(item, dict) else item
            for item in incoming_items
        ]
        with _lock:
            existing = load_data()
            if not who["canDelete"]:
                incoming_items = apply_delete_lock(existing.get("items", []), incoming_items)
            merged_items = merge_items(existing.get("items", []), incoming_items)
            merged_items = prune_old_tombstones(merged_items)
            merged = {"items": merged_items}
            save_data(merged)
            sweep_orphan_photos(merged_items)
        merged["canDelete"] = who["canDelete"]
        self._send_json(200, merged)

    # ---- Users page (this Mac only) ----
    def _users_api_allowed(self, token):
        """Owner token AND a direct request on this Mac. Sends the error if not."""
        if not is_direct_local_request(self.client_address[0], self.headers):
            self._send_json(403, {"error": "only available on the Stockroom Mac itself"}, cors=False)
            return False
        if not hmac.compare_digest(token, SYNC_TOKEN):
            self._send_json(401, {"error": "owner token required"}, cors=False)
            return False
        return True

    def _send_users_page(self):
        if not USERS_PAGE_FILE.exists():
            self.send_error(404, "Not found")
            return
        html = USERS_PAGE_FILE.read_text(encoding="utf-8")
        boot = ("<script>window.__STOCKROOM_ADMIN__ = "
                + json.dumps({"token": SYNC_TOKEN}) + ";</script>")
        html = html.replace("</head>", boot + "\n</head>", 1)
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def _handle_install_post(self, token):
        if not self._users_api_allowed(token):
            return
        raw = self._read_body()
        if raw is None:
            return
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid JSON"}, cors=False)
            return
        udid = str(body.get("udid", ""))
        device_name = str(body.get("deviceName", "iPhone"))[:80]
        user = next((u for u in load_users() if u["id"] == str(body.get("id", ""))), None)
        if user is None:
            self._send_json(404, {"error": "no such user"}, cors=False)
            return
        if not UDID_RE.match(udid):
            self._send_json(400, {"error": "invalid device"}, cors=False)
            return
        if not INSTALL_SCRIPT.exists():
            self._send_json(500, {"error": "ios/install-for.sh is missing"}, cors=False)
            return
        if not start_install(user, udid, device_name):
            self._send_json(409, {"error": "another install is still running"}, cors=False)
            return
        self._send_json(202, install_status(), cors=False, no_store=True)

    def _handle_users_post(self, token):
        if not self._users_api_allowed(token):
            return
        raw = self._read_body()
        if raw is None:
            return
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid JSON"}, cors=False)
            return
        action = body.get("action")
        user_id = str(body.get("id", ""))
        try:
            if action == "add":
                result = add_user(body.get("name", ""), bool(body.get("canDelete", False)))
            elif action == "setCanDelete":
                result = update_user(user_id, canDelete=bool(body.get("canDelete")))
            elif action == "resetToken":
                result = update_user(user_id, token=secrets.token_hex(16))
            elif action == "remove":
                result = {"removed": remove_user(user_id)}
            else:
                self._send_json(400, {"error": "unknown action"}, cors=False)
                return
        except ValueError as e:
            self._send_json(400, {"error": str(e)}, cors=False)
            return
        if result is None:
            self._send_json(404, {"error": "no such user"}, cors=False)
            return
        self._send_json(200, {"user": result, "users": load_users()}, cors=False, no_store=True)

    def log_message(self, format, *args):
        """
        One line per request goes to stderr, which the LaunchAgent appends
        to server.err with nothing rotating it. The app polls continuously,
        so routine successes are pure volume -- server.err reached 6.5MB of
        almost nothing but "200". Keep anything that isn't a 2xx/3xx.

        NOTE: this must stay the LAST log_message defined in this class --
        Python keeps the final definition, so a second one added above here
        is silently dead code.
        """
        try:
            status = int(args[1])
        except (IndexError, ValueError, TypeError):
            # log_error() and friends arrive with a different shape of
            # args -- always keep those.
            status = 0
        if 200 <= status < 400:
            return
        sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Stockroom server running on http://0.0.0.0:{PORT}", flush=True)
    print(f"Data file: {DATA_FILE}", flush=True)
    print(f"Sync token: {SYNC_TOKEN}", flush=True)
    print("Paste that token into the app's Settings panel alongside the server URL.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()

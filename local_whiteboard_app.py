#!/usr/bin/env python3
"""
Local Whiteboard App (LAN collaborative text + pasted images + file uploads)
Multi-board by KEY (each key = isolated instance on disk)

✅ What this rewrite adds (the "friend-proof" part):
- Local-only Control Panel UI at:  http://127.0.0.1:8765/admin
  - Auto-detects LAN IP(s) (no ipconfig needed)
  - Pick a key (or type one if REQUIRE_KEYS=False)
  - Generates a clean share link: http://<LAN-IP>:8765/b/<KEY>
  - Copy/Open buttons

- Clean short URLs for friends:
  - http://<LAN-IP>:8765/b/<KEY>  (no query params)

✅ Also improves packaging:
- No external whiteboard.html needed (UI is embedded in this script)
- Works well as a single EXE (PyInstaller) because everything is self-contained

Dependencies:
  pip install fastapi uvicorn python-multipart

Run:
  python local_whiteboard_app.py

Notes:
- Keep uvicorn at 1 worker (default). Multiple workers won't share in-memory state.
- Friends must be on the same Wi-Fi/LAN.
- Windows Firewall must allow inbound TCP on PORT for Private networks.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import secrets
import socket
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import (
    FastAPI,
    WebSocket,
    WebSocketDisconnect,
    Query,
    HTTPException,
    UploadFile,
    File,
    Request,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    HTMLResponse,
    PlainTextResponse,
    JSONResponse,
    FileResponse,
    RedirectResponse,
)

import uvicorn

# ─────────────────────────────────────────────────────────────
# CONFIG YOU CAN CHANGE
# ─────────────────────────────────────────────────────────────
HOST = "0.0.0.0"
PORT = 8765

# === MULTI-KEY ACCESS CONTROL ===
# If REQUIRE_KEYS=True, only keys in ALLOWED_KEYS can be used.
# If REQUIRE_KEYS=False, any key is accepted (each key gets its own folder).
REQUIRE_KEYS = False
ALLOWED_KEYS: Dict[str, Dict[str, str]] = {
    "meeeee": {"label": "admin"},
    "hai": {"label": "user1"},
    "annie": {"label": "user2"},
}

# Limits (text)
MAX_CHARS = 200_000_000
DEFAULT_USER_NAME = "default"
MAX_USER_NAME_LEN = 40
MAX_TABS_PER_USER = 50
MAX_TAB_TITLE_LEN = 80

# Limits (pasted images)
MAX_IMAGE_BYTES = 25_000_000           # 25 MB per pasted image
MAX_IMAGES = 120
MAX_TOTAL_IMAGE_BYTES = 300_000_000    # 300 MB per key total images

# Limits (file uploads)
MAX_FILE_BYTES = 500_000_000_000_000_000           # 500 MB per file  ✅ (your old code accidentally made this ~5GB)
MAX_FILES = 500
MAX_TOTAL_FILE_BYTES = 5_000_000_000_000_000   # 5 GB per key total files

# Each key gets a folder here (next to this script):
APP_DIR = Path(__file__).resolve().parent
BOARDS_ROOT = APP_DIR / "whiteboard_instances"

ALLOWED_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
# ─────────────────────────────────────────────────────────────

app = FastAPI(title="Local Whiteboard (LAN App)")

# LAN + local file origins etc.
# Access is still enforced by key checks. Admin panel is local-only.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _require_key_in_allowlist(key: Optional[str]) -> str:
    if not key or not isinstance(key, str):
        raise HTTPException(status_code=401, detail="Missing key")
    key = key.strip()
    if not key:
        raise HTTPException(status_code=401, detail="Missing key")

    if REQUIRE_KEYS:
        if key not in ALLOWED_KEYS:
            raise HTTPException(status_code=401, detail="Invalid key")
    return key


def _dir_name_for_key(key: str) -> str:
    """
    Convert key to a safe folder name. Keeps it readable; replaces odd chars with '_'.
    If changed, append a short hash to avoid collisions.
    """
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in key)[:64]
    if safe != key:
        h = hashlib.sha1(key.encode("utf-8", errors="ignore")).hexdigest()[:8]
        safe = f"{safe}_{h}"
    if not safe:
        safe = hashlib.sha1(key.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return safe


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _safe_json_load(path: Path) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def _parse_data_url(data_url: str) -> Tuple[str, bytes]:
    """
    data:<mime>;base64,<b64...>
    returns (mime, raw_bytes)
    """
    if not data_url.startswith("data:"):
        raise ValueError("Not a data URL")
    header, b64 = data_url.split(",", 1)
    if ";base64" not in header:
        raise ValueError("Only base64 data URLs are supported")
    mime = header[5:].split(";", 1)[0].strip().lower()
    raw = base64.b64decode(b64, validate=False)
    return mime, raw


def _total_bytes(items: List[Dict[str, Any]]) -> int:
    total = 0
    for it in items:
        try:
            total += int(it.get("size", 0))
        except Exception:
            pass
    return total


def _safe_name(name: str, max_len: int = 160) -> str:
    name = (name or "").replace("\r", " ").replace("\n", " ").strip()
    return (name[:max_len] if name else "file")


def _normalize_user_name(name: Optional[str]) -> str:
    raw = (name or "").strip()
    if not raw:
        return DEFAULT_USER_NAME
    safe = "".join(c for c in raw if c.isalnum() or c in " _-.").strip()
    return (safe[:MAX_USER_NAME_LEN] if safe else DEFAULT_USER_NAME)


def _make_default_tab(tab_index: int = 1, text: str = "") -> Dict[str, Any]:
    return {
        "id": secrets.token_urlsafe(8).replace("-", "").replace("_", ""),
        "title": f"Tab {tab_index}",
        "text": text[:MAX_CHARS],
        "ts": int(time.time()),
    }


def _normalize_tab_title(title: Any, fallback: str) -> str:
    if not isinstance(title, str):
        return fallback
    cleaned = " ".join(title.replace("\r", " ").replace("\n", " ").split()).strip()
    return (cleaned[:MAX_TAB_TITLE_LEN] if cleaned else fallback)


def _normalize_tabs(raw_tabs: Any, fallback_text: str = "") -> List[Dict[str, Any]]:
    tabs: List[Dict[str, Any]] = []
    if isinstance(raw_tabs, list):
        for idx, item in enumerate(raw_tabs[:MAX_TABS_PER_USER], start=1):
            if not isinstance(item, dict):
                continue
            tab_id = item.get("id")
            title = item.get("title")
            text = item.get("text", "")
            ts = item.get("ts", int(time.time()))
            if not isinstance(tab_id, str) or not tab_id:
                tab_id = _make_default_tab(idx)["id"]
            title = _normalize_tab_title(title, f"Tab {idx}")
            if not isinstance(text, str):
                text = ""
            if not isinstance(ts, int):
                ts = int(time.time())
            tabs.append({"id": tab_id, "title": title, "text": text[:MAX_CHARS], "ts": ts})
    if not tabs:
        tabs = [_make_default_tab(1, fallback_text)]
    return tabs


def _normalize_user_tabs(raw_users: Any, legacy_text: str = "") -> Dict[str, List[Dict[str, Any]]]:
    users: Dict[str, List[Dict[str, Any]]] = {}
    if isinstance(raw_users, dict):
        for raw_name, raw_tabs in raw_users.items():
            if not isinstance(raw_name, str):
                continue
            user_name = _normalize_user_name(raw_name)
            if user_name in users:
                continue
            users[user_name] = _normalize_tabs(raw_tabs)
    if not users:
        users[DEFAULT_USER_NAME] = _normalize_tabs([], fallback_text=legacy_text)
    return users


def _ext_from_name(name: str) -> str:
    try:
        p = Path(name)
        ext = p.suffix[:16]
        if ext and all(c.isalnum() or c in "._-" for c in ext):
            return ext
    except Exception:
        pass
    return ""


def _cleanup_missing_files(items: List[Dict[str, Any]], base_dir: Path) -> List[Dict[str, Any]]:
    cleaned: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        fn = item.get("filename")
        item_id = item.get("id")
        if not isinstance(fn, str) or not isinstance(item_id, str):
            continue
        p = base_dir / fn
        if p.exists() and p.is_file():
            cleaned.append(item)
    return cleaned


def _make_image_url(image_id: str, key: str) -> str:
    return f"/img/{image_id}?key={urllib.parse.quote(key, safe='')}"


def _make_file_url(file_id: str, key: str) -> str:
    return f"/file/{file_id}?key={urllib.parse.quote(key, safe='')}"


# ─────────────────────────────────────────────────────────────
# Board state
# ─────────────────────────────────────────────────────────────

@dataclass
class Board:
    key: str
    base_dir: Path
    state_file: Path
    img_dir: Path
    file_dir: Path

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    clients: Dict[WebSocket, str] = field(default_factory=dict)

    user_tabs: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    rev: int = 0
    images: List[Dict[str, Any]] = field(default_factory=list)  # {id,mime,filename,size,ts}
    files: List[Dict[str, Any]] = field(default_factory=list)   # {id,name,mime,filename,size,ts}

    def ensure_dirs(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.img_dir.mkdir(parents=True, exist_ok=True)
        self.file_dir.mkdir(parents=True, exist_ok=True)

    def load_from_disk(self) -> None:
        self.ensure_dirs()
        if not self.state_file.exists():
            self.user_tabs, self.rev, self.images, self.files = _normalize_user_tabs({}, ""), 0, [], []
            return

        data = _safe_json_load(self.state_file)
        if not isinstance(data, dict):
            self.user_tabs, self.rev, self.images, self.files = _normalize_user_tabs({}, ""), 0, [], []
            return

        text = data.get("text", "")
        user_tabs = data.get("user_tabs", data.get("users", {}))
        rev = data.get("rev", 0)
        images = data.get("images", [])
        files = data.get("files", [])

        if not isinstance(text, str):
            text = ""
        if not isinstance(user_tabs, dict):
            user_tabs = {}
        if not isinstance(rev, int):
            rev = 0
        if not isinstance(images, list):
            images = []
        if not isinstance(files, list):
            files = []

        images = _cleanup_missing_files(images, self.img_dir)
        files = _cleanup_missing_files(files, self.file_dir)

        self.user_tabs = _normalize_user_tabs(user_tabs, legacy_text=text)
        self.rev = max(0, rev)
        self.images = images[:MAX_IMAGES]
        self.files = files[:MAX_FILES]

    def save_to_disk(self) -> None:
        payload = {
            "text": self.default_text(),
            "user_tabs": self.user_tabs,
            "rev": self.rev,
            "images": self.images,
            "files": self.files,
            "saved_at": int(time.time()),
        }
        _atomic_write_text(self.state_file, json.dumps(payload, ensure_ascii=False, indent=2))

    def default_text(self) -> str:
        default_tabs = self.user_tabs.get(DEFAULT_USER_NAME) or []
        if default_tabs and isinstance(default_tabs[0], dict):
            text = default_tabs[0].get("text", "")
            if isinstance(text, str):
                return text[:MAX_CHARS]
        return ""

    def tabs_for_user(self, user: str) -> List[Dict[str, Any]]:
        safe_user = _normalize_user_name(user)
        tabs = self.user_tabs.get(safe_user)
        if not tabs:
            tabs = _normalize_tabs([])
            self.user_tabs[safe_user] = tabs
        return tabs

    def public_tabs_for_user(self, user: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for tab in self.tabs_for_user(user):
            out.append(
                {
                    "id": str(tab.get("id", "")),
                    "title": _normalize_tab_title(tab.get("title"), "Tab"),
                    "text": str(tab.get("text", ""))[:MAX_CHARS],
                    "ts": int(tab.get("ts", 0)),
                }
            )
        return out

    def public_images(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for it in self.images:
            if isinstance(it, dict) and isinstance(it.get("id"), str):
                out.append(
                    {
                        "id": it["id"],
                        "mime": it.get("mime", "image/*"),
                        "size": int(it.get("size", 0)),
                        "ts": int(it.get("ts", 0)),
                        "url": _make_image_url(it["id"], self.key),
                    }
                )
        return out

    def public_files(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for it in self.files:
            if isinstance(it, dict) and isinstance(it.get("id"), str):
                out.append(
                    {
                        "id": it["id"],
                        "name": it.get("name", "file"),
                        "mime": it.get("mime", "application/octet-stream"),
                        "size": int(it.get("size", 0)),
                        "ts": int(it.get("ts", 0)),
                        "url": _make_file_url(it["id"], self.key),
                    }
                )
        return out


BOARDS_ROOT.mkdir(parents=True, exist_ok=True)
_boards: Dict[str, Board] = {}
_boards_guard = asyncio.Lock()


def _build_board_for_key(key: str) -> Board:
    folder = BOARDS_ROOT / _dir_name_for_key(key)
    state_file = folder / "state.json"
    assets = folder / "assets"
    img_dir = assets / "images"
    file_dir = assets / "files"
    b = Board(
        key=key,
        base_dir=folder,
        state_file=state_file,
        img_dir=img_dir,
        file_dir=file_dir,
    )
    b.load_from_disk()
    return b


async def get_board(key: str) -> Board:
    async with _boards_guard:
        b = _boards.get(key)
        if b is None:
            b = _build_board_for_key(key)
            _boards[key] = b
        return b


async def broadcast_to_board(board: Board, payload: dict, target_user: Optional[str] = None) -> None:
    dead: List[WebSocket] = []
    msg = json.dumps(payload, ensure_ascii=False)
    normalized_target = _normalize_user_name(target_user) if target_user is not None else None
    for ws, client_user in list(board.clients.items()):
        if normalized_target is not None and client_user != normalized_target:
            continue
        try:
            await ws.send_text(msg)
        except Exception:
            dead.append(ws)
    for ws in dead:
        board.clients.pop(ws, None)


def _delete_item_locked(items: List[Dict[str, Any]], item_id: str, base_dir: Path) -> Tuple[bool, str]:
    idx = None
    meta = None
    for i, it in enumerate(items):
        if it.get("id") == item_id:
            idx = i
            meta = it
            break

    if idx is None or not isinstance(meta, dict):
        return False, "Not found."

    filename = meta.get("filename")
    items.pop(idx)

    if isinstance(filename, str):
        path = base_dir / filename
        try:
            if path.exists():
                path.unlink()
        except Exception:
            pass

    return True, "Deleted."


# Pre-create folders for allowed keys
if REQUIRE_KEYS:
    for k in list(ALLOWED_KEYS.keys()):
        try:
            _boards[k] = _build_board_for_key(k)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────
# LAN IP detection + local-only admin guard
# ─────────────────────────────────────────────────────────────

def _pick_lan_ipv4s() -> List[str]:
    """
    Returns likely LAN IPv4 addresses for this machine.
    Dependency-free. Good enough for "copy link to friend".
    """
    ips: List[str] = []

    # Route-based (best): "what IP would we use to reach the internet?"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        ips.append(ip)
    except Exception:
        pass

    # Hostname resolution fallback
    try:
        host = socket.gethostname()
        for ip in socket.gethostbyname_ex(host)[2]:
            ips.append(ip)
    except Exception:
        pass

    # De-dup + filter
    out: List[str] = []
    seen: Set[str] = set()
    for ip in ips:
        try:
            a = ipaddress.ip_address(ip)
            if a.version != 4:
                continue
            if a.is_loopback or a.is_link_local:
                continue
            if ip not in seen:
                seen.add(ip)
                out.append(ip)
        except Exception:
            continue

    if not out:
        out = ["127.0.0.1"]
    return out


def _is_local_request(request: Request) -> bool:
    try:
        host = request.client.host if request.client else ""
    except Exception:
        host = ""
    return host in ("127.0.0.1", "::1", "localhost")


# ─────────────────────────────────────────────────────────────
# Embedded UI HTML
# ─────────────────────────────────────────────────────────────

def _admin_html(ips: List[str]) -> str:
    # Build key list UI
    if REQUIRE_KEYS:
        key_items = []
        for k, meta in (ALLOWED_KEYS or {}).items():
            label = (meta or {}).get("label", "")
            shown = f"{k} ({label})" if label else k
            key_items.append((k, shown))
        key_items.sort(key=lambda x: x[0].lower())
        key_picker_html = f"""
          <select id="keySel">
            {''.join([f'<option value="{urllib.parse.quote(k)}">{shown}</option>' for k, shown in key_items])}
          </select>
          <div class="small warn">Sharing a link shares access to that board key.</div>
        """
    else:
        key_picker_html = """
          <input id="keyInput" placeholder="Type a board key (e.g. team1)" />
          <div class="small warn">REQUIRE_KEYS is OFF. Any key becomes a new board on disk.</div>
        """

    default_ip = ips[0] if ips else "127.0.0.1"

    return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Local Whiteboard Control Panel</title>
  <style>
    body {{
      font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Arial;
      margin: 24px;
      max-width: 1000px;
    }}
    .card {{
      border: 1px solid #ddd;
      border-radius: 14px;
      padding: 16px;
      margin: 14px 0;
    }}
    .row {{
      display: grid;
      grid-template-columns: 180px 1fr;
      gap: 10px;
      align-items: center;
      margin: 10px 0;
    }}
    select, input {{
      font-size: 16px;
      padding: 10px 12px;
      border-radius: 10px;
      border: 1px solid #ccc;
      width: 100%;
      box-sizing: border-box;
    }}
    button {{
      font-size: 16px;
      padding: 10px 12px;
      border-radius: 10px;
      border: 1px solid #333;
      background: #111;
      color: #fff;
      cursor: pointer;
    }}
    button.secondary {{
      background: #fff;
      color: #111;
    }}
    .hint {{
      color: #555;
      line-height: 1.35;
    }}
    .mono {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      word-break: break-all;
    }}
    .actions {{
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
      margin-top: 10px;
    }}
    .small {{
      font-size: 13px;
      color: #666;
      margin-top: 6px;
    }}
    .warn {{
      color: #7a3b00;
    }}
    .pill {{
      display: inline-block;
      padding: 3px 10px;
      border: 1px solid #ddd;
      border-radius: 999px;
      font-size: 13px;
      color: #444;
      margin-left: 8px;
    }}
  </style>
</head>
<body>
  <h2>Local Whiteboard — Control Panel <span class="pill">local-only</span></h2>
  <div class="hint">
    Use this to generate a simple LAN link for friends.
    Friends only need to click the link — no IP tools, no query params.
  </div>

  <div class="card">
    <div class="row">
      <div><b>LAN IP</b></div>
      <div>
        <select id="ipSel">
          {''.join([f'<option value="{ip}" {"selected" if ip==default_ip else ""}>{ip}</option>' for ip in ips])}
        </select>
        <div class="small">If friends can’t connect, try another IP here (VPN/virtual adapters can confuse things).</div>
      </div>
    </div>

    <div class="row">
      <div><b>Board key</b></div>
      <div>
        {key_picker_html}
      </div>
    </div>

    <div class="row">
      <div><b>Share link</b></div>
      <div>
        <input id="linkBox" class="mono" readonly />
        <div class="actions">
          <button onclick="copyLink()">Copy</button>
          <button class="secondary" onclick="openLink()">Open</button>
        </div>
      </div>
    </div>

    <div class="small">
      Link format: <span class="mono">http://&lt;ip&gt;:{PORT}/b/&lt;key&gt;</span>
    </div>
  </div>

  <div class="card">
    <b>Troubleshooting</b>
    <ul class="hint">
      <li>Friend device must be on the <b>same Wi-Fi/LAN</b>.</li>
      <li>Windows Firewall may block port <b>{PORT}</b>. Allow the app for Private networks.</li>
      <li>If you’re on hotel Wi-Fi with “client isolation”, devices might not see each other.</li>
    </ul>
  </div>

<script>
  function getKey() {{
    const requireKeys = {str(REQUIRE_KEYS).lower()};
    if (requireKeys) {{
      return document.getElementById('keySel').value;
    }}
    return encodeURIComponent((document.getElementById('keyInput').value || '').trim());
  }}

  function buildLink() {{
    const ip = document.getElementById('ipSel').value;
    const key = getKey();
    if (!key) return '';
    return `http://${{ip}}:{PORT}/b/${{key}}`;
  }}

  function refresh() {{
    document.getElementById('linkBox').value = buildLink();
  }}

  async function copyLink() {{
    const link = buildLink();
    if (!link) return;
    try {{
      await navigator.clipboard.writeText(link);
    }} catch (e) {{
      const box = document.getElementById('linkBox');
      box.focus();
      box.select();
      document.execCommand('copy');
    }}
  }}

  function openLink() {{
    const link = buildLink();
    if (!link) return;
    window.open(link, "_blank");
  }}

  document.getElementById('ipSel').addEventListener('change', refresh);
  if ({str(REQUIRE_KEYS).lower()}) {{
    document.getElementById('keySel').addEventListener('change', refresh);
  }} else {{
    document.getElementById('keyInput').addEventListener('input', refresh);
  }}
  refresh();
</script>
</body>
</html>"""


def _board_html(key: str) -> str:
    label = ""
    if REQUIRE_KEYS:
        label = (ALLOWED_KEYS.get(key) or {}).get("label", "")
    title = f"{key} ({label})" if label else key
    qkey = urllib.parse.quote(key, safe="")

    return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Whiteboard — {title}</title>
  <style>
    body {{
      font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Arial;
      margin: 0;
      background: #fafafa;
      color: #111;
    }}
    header {{
      position: sticky;
      top: 0;
      background: white;
      border-bottom: 1px solid #e8e8e8;
      padding: 12px 16px;
      z-index: 10;
    }}
    .wrap {{
      max-width: 1200px;
      margin: 0 auto;
      padding: 14px 16px 24px;
    }}
    .topline {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }}
    .title {{
      font-size: 18px;
      font-weight: 700;
    }}
    .status {{
      font-size: 13px;
      color: #555;
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
    }}
    .pill {{
      border: 1px solid #ddd;
      padding: 2px 10px;
      border-radius: 999px;
      background: #fff;
    }}
    .grid {{
      display: grid;
      grid-template-columns: 1.2fr 0.8fr;
      gap: 14px;
    }}
    @media (max-width: 980px) {{
      .grid {{ grid-template-columns: 1fr; }}
    }}
    .card {{
      background: white;
      border: 1px solid #e8e8e8;
      border-radius: 14px;
      padding: 12px;
    }}
    textarea {{
      width: 100%;
      min-height: 420px;
      resize: vertical;
      border-radius: 12px;
      border: 1px solid #ddd;
      padding: 12px;
      font-size: 15px;
      line-height: 1.45;
      box-sizing: border-box;
      outline: none;
    }}
    textarea:focus {{
      border-color: #bbb;
    }}
    .hint {{
      font-size: 13px;
      color: #666;
      margin-top: 8px;
      line-height: 1.35;
    }}
    .row {{
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
      align-items: center;
    }}
    .row.stretch {{
      justify-content: space-between;
    }}
    .userBox {{
      display: flex;
      gap: 8px;
      align-items: center;
      flex-wrap: wrap;
    }}
    button {{
      font-size: 14px;
      padding: 8px 10px;
      border-radius: 10px;
      border: 1px solid #333;
      background: #111;
      color: #fff;
      cursor: pointer;
    }}
    button.secondary {{
      background: #fff;
      color: #111;
    }}
    input[type="text"] {{
      font-size: 14px;
      padding: 8px 10px;
      border-radius: 10px;
      border: 1px solid #ccc;
    }}
    .drop {{
      border: 2px dashed #ddd;
      border-radius: 14px;
      padding: 12px;
      text-align: center;
      color: #666;
      background: #fcfcfc;
    }}
    .drop.drag {{
      border-color: #999;
      background: #f3f3f3;
      color: #333;
    }}
    .list {{
      margin-top: 10px;
      display: grid;
      gap: 10px;
    }}
    .item {{
      border: 1px solid #eee;
      border-radius: 12px;
      padding: 10px;
      display: grid;
      gap: 8px;
    }}
    .itemTop {{
      display: flex;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      align-items: center;
    }}
    .mono {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
      color: #555;
      word-break: break-all;
    }}
    img.preview {{
      max-width: 100%;
      border-radius: 12px;
      border: 1px solid #eee;
      background: #fff;
      cursor: zoom-in;
    }}
    body.modalOpen {{
      overflow: hidden;
    }}
    .lightbox {{
      position: fixed;
      inset: 0;
      z-index: 1000;
      display: none;
      align-items: center;
      justify-content: center;
      padding: 24px;
      background: rgba(0, 0, 0, 0.82);
    }}
    .lightbox.open {{
      display: flex;
    }}
    .lightbox img {{
      max-width: min(96vw, 1400px);
      max-height: 92vh;
      border-radius: 16px;
      background: #fff;
      box-shadow: 0 24px 80px rgba(0, 0, 0, 0.45);
    }}
    .lightboxHint {{
      position: absolute;
      left: 50%;
      bottom: 16px;
      transform: translateX(-50%);
      color: #fff;
      font-size: 13px;
      pointer-events: none;
    }}
    a {{
      color: #0b57d0;
      text-decoration: none;
    }}
    a:hover {{
      text-decoration: underline;
    }}
    .msg {{
      margin-top: 8px;
      font-size: 13px;
      color: #7a3b00;
      white-space: pre-wrap;
    }}
    .tabsBar {{
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin: 12px 0 10px;
    }}
    .tabBtn {{
      background: #f4f4f4;
      color: #111;
      border: 1px solid #ddd;
    }}
    .tabBtn.active {{
      background: #111;
      color: #fff;
      border-color: #111;
    }}
  </style>
</head>

<body>
<header>
  <div class="wrap topline">
    <div class="title">Whiteboard — {title}</div>
    <div class="status">
      <div class="pill">key: <span class="mono">{key}</span></div>
      <div class="pill" id="connPill">connecting…</div>
      <div class="pill">rev: <span id="revSpan">0</span></div>
      <div class="pill">images: <span id="imgCount">0</span></div>
      <div class="pill">files: <span id="fileCount">0</span></div>
    </div>
  </div>
</header>

<div class="wrap">
  <div class="grid">
    <div class="card">
      <div class="row stretch">
        <div class="row">
          <button class="secondary" onclick="downloadText()">Download text</button>
          <button class="secondary" onclick="downloadJSON()">Export JSON</button>
          <button onclick="createTab()">New text tab</button>
          <button class="secondary" onclick="renameCurrentTab()">Rename tab</button>
          <button class="secondary" onclick="deleteCurrentTab()">Delete current tab</button>
        </div>
        <div class="userBox">
          <span class="hint">User</span>
          <input id="userInput" type="text" maxlength="{MAX_USER_NAME_LEN}" placeholder="Your name" />
          <button class="secondary" onclick="applyUserName()">Switch user</button>
        </div>
      </div>

      <div class="hint">
        Paste images directly (Ctrl+V). Images and files are shared by board key. Text tabs are grouped per user.
      </div>

      <textarea id="textBox" placeholder="Type here…"></textarea>
      <div class="tabsBar" id="tabsBar"></div>
      <div id="msgBox" class="msg"></div>
    </div>

    <div class="card">
      <div class="drop" id="dropZone">
        <div><b>Upload files</b></div>
        <div class="hint">Drag & drop files here, or use the picker.</div>
        <div style="margin-top:10px;">
          <input id="filePicker" type="file" multiple />
        </div>
      </div>

      <div style="margin-top:12px;">
        <b>Images</b>
        <div class="list" id="imagesList"></div>
      </div>

      <div style="margin-top:12px;">
        <b>Files</b>
        <div class="list" id="filesList"></div>
      </div>
    </div>
  </div>
</div>

<div class="lightbox" id="imageLightbox" aria-hidden="true">
  <img id="lightboxImage" alt="Expanded whiteboard image" />
  <div class="lightboxHint">Press Esc or click outside the image to close</div>
</div>

<script>
  const KEY = "{qkey}";
  const DEFAULT_USER = "{DEFAULT_USER_NAME}";
  const textBox = document.getElementById("textBox");
  const userInput = document.getElementById("userInput");
  const tabsBar = document.getElementById("tabsBar");
  const msgBox = document.getElementById("msgBox");
  const connPill = document.getElementById("connPill");
  const revSpan = document.getElementById("revSpan");
  const imgCount = document.getElementById("imgCount");
  const fileCount = document.getElementById("fileCount");
  const imagesList = document.getElementById("imagesList");
  const filesList = document.getElementById("filesList");
  const imageLightbox = document.getElementById("imageLightbox");
  const lightboxImage = document.getElementById("lightboxImage");
  const dropZone = document.getElementById("dropZone");
  const filePicker = document.getElementById("filePicker");
  const USER_STORAGE_KEY = `whiteboard_user_${{KEY}}`;

  let ws = null;
  let rev = 0;
  let suppressSend = false;
  let sendTimer = null;
  let lightboxImageId = "";
  let heartbeatTimer = null;
  let reconnectAttempts = 0;
  let maxReconnectDelay = 30000; // Cap at 30s
  let reconnectImmediately = false;
  let currentUser = "";
  let currentTabs = [];
  let activeTabId = "";

  function openImageLightbox(img) {{
    if (!img || !img.url) return;
    lightboxImageId = img.id || "";
    lightboxImage.src = img.url;
    lightboxImage.alt = `Expanded image ${{lightboxImageId || ""}}`.trim();
    imageLightbox.classList.add("open");
    imageLightbox.setAttribute("aria-hidden", "false");
    document.body.classList.add("modalOpen");
  }}

  function closeImageLightbox() {{
    if (!imageLightbox.classList.contains("open")) return;
    lightboxImageId = "";
    imageLightbox.classList.remove("open");
    imageLightbox.setAttribute("aria-hidden", "true");
    lightboxImage.removeAttribute("src");
    lightboxImage.alt = "Expanded whiteboard image";
    document.body.classList.remove("modalOpen");
  }}

  function setMsg(m) {{
    msgBox.textContent = m || "";
  }}

  function normalizeUserName(name) {{
    const raw = String(name || "").trim();
    if (!raw) return DEFAULT_USER;
    const safe = raw.replace(/[^A-Za-z0-9 _.-]/g, "").trim();
    return (safe || DEFAULT_USER).slice(0, {MAX_USER_NAME_LEN});
  }}

  function loadStoredUser() {{
    try {{
      return normalizeUserName(localStorage.getItem(USER_STORAGE_KEY) || "");
    }} catch (e) {{
      return DEFAULT_USER;
    }}
  }}

  function storeUser(name) {{
    try {{
      localStorage.setItem(USER_STORAGE_KEY, name);
    }} catch (e) {{}}
  }}

  function fmtBytes(n) {{
    if (!Number.isFinite(n)) return "";
    const units = ["B","KB","MB","GB"];
    let i = 0;
    let x = n;
    while (x >= 1024 && i < units.length - 1) {{
      x /= 1024;
      i += 1;
    }}
    return `${{x.toFixed(i === 0 ? 0 : 1)}} ${{units[i]}}`;
  }}

  function wsURL() {{
    const proto = (location.protocol === "https:") ? "wss" : "ws";
    return `${{proto}}://${{location.host}}/ws?key=${{KEY}}&user=${{encodeURIComponent(currentUser || DEFAULT_USER)}}`;
  }}

  function getActiveTab() {{
    return currentTabs.find(tab => tab.id === activeTabId) || null;
  }}

  function renderTabs() {{
    tabsBar.innerHTML = "";
    currentTabs.forEach(tab => {{
      const btn = document.createElement("button");
      btn.className = `tabBtn${{tab.id === activeTabId ? " active" : ""}}`;
      btn.textContent = tab.title || "Tab";
      btn.onclick = () => switchTab(tab.id);
      tabsBar.appendChild(btn);
    }});
  }}

  function syncTextBoxFromActiveTab(preserveSelection) {{
    const activeTab = getActiveTab();
    const start = preserveSelection ? textBox.selectionStart : 0;
    const end = preserveSelection ? textBox.selectionEnd : 0;
    suppressSend = true;
    textBox.value = activeTab ? (activeTab.text || "") : "";
    suppressSend = false;
    if (preserveSelection) {{
      try {{
        textBox.selectionStart = start;
        textBox.selectionEnd = end;
      }} catch(e) {{}}
    }}
  }}

  function applyTabs(tabs, preferredTabId, preserveSelection) {{
    currentTabs = Array.isArray(tabs) ? tabs : [];
    if (!currentTabs.length) {{
      activeTabId = "";
      renderTabs();
      syncTextBoxFromActiveTab(false);
      return;
    }}
    if (preferredTabId && currentTabs.some(tab => tab.id === preferredTabId)) {{
      activeTabId = preferredTabId;
    }} else if (!currentTabs.some(tab => tab.id === activeTabId)) {{
      activeTabId = currentTabs[0].id;
    }}
    renderTabs();
    syncTextBoxFromActiveTab(preserveSelection);
  }}

  function switchTab(tabId) {{
    if (!tabId || tabId === activeTabId) return;
    activeTabId = tabId;
    renderTabs();
    syncTextBoxFromActiveTab(false);
    setMsg("");
  }}

  function renderImages(images) {{
    if (lightboxImageId && !(images || []).some(img => img.id === lightboxImageId)) {{
      closeImageLightbox();
    }}
    imagesList.innerHTML = "";
    (images || []).forEach(img => {{
      const el = document.createElement("div");
      el.className = "item";

      const top = document.createElement("div");
      top.className = "itemTop";
      top.innerHTML = `<div class="mono">${{img.id}} • ${{fmtBytes(img.size)}}</div>`;

      const del = document.createElement("button");
      del.textContent = "Delete";
      del.onclick = () => {{
        if (ws) ws.send(JSON.stringify({{type:"delete_image", id: img.id}}));
      }};
      top.appendChild(del);

      const im = document.createElement("img");
      im.className = "preview";
      im.src = img.url;
      im.alt = `Board image ${{img.id}}`;
      im.loading = "lazy";
      im.onclick = () => openImageLightbox(img);

      el.appendChild(top);
      el.appendChild(im);
      imagesList.appendChild(el);
    }});
    imgCount.textContent = String((images || []).length);
  }}

  function renderFiles(files) {{
    filesList.innerHTML = "";
    (files || []).forEach(f => {{
      const el = document.createElement("div");
      el.className = "item";

      const top = document.createElement("div");
      top.className = "itemTop";

      const left = document.createElement("div");
      left.innerHTML = `<div><a href="${{f.url}}" target="_blank" rel="noreferrer">${{f.name}}</a></div>
                        <div class="mono">${{f.id}} • ${{fmtBytes(f.size)}} • ${{f.mime}}</div>`;
      top.appendChild(left);

      const del = document.createElement("button");
      del.textContent = "Delete";
      del.onclick = () => {{
        if (ws) ws.send(JSON.stringify({{type:"delete_file", id: f.id}}));
      }};
      top.appendChild(del);

      el.appendChild(top);
      filesList.appendChild(el);
    }});
    fileCount.textContent = String((files || []).length);
  }}

  function startHeartbeat() {{
    if (heartbeatTimer) clearInterval(heartbeatTimer);
    heartbeatTimer = setInterval(() => {{
      if (ws && ws.readyState === WebSocket.OPEN) {{
        try {{
          ws.send(JSON.stringify({{type:"ping", ts: Date.now()}}));
        }} catch(e) {{}}
      }}
    }}, 25000); // Ping every 25s to stay ahead of ngrok's ~60s timeout
  }}

  function stopHeartbeat() {{
    if (heartbeatTimer) {{
      clearInterval(heartbeatTimer);
      heartbeatTimer = null;
    }}
  }}

  function getReconnectDelay() {{
    // Exponential backoff: 1s, 2s, 4s, 8s, 16s, max 30s
    const base = Math.pow(2, reconnectAttempts);
    return Math.min(base * 1000, maxReconnectDelay);
  }}

  function connect() {{
    setMsg("");
    connPill.textContent = "connecting…";
    connPill.style.borderColor = "#ddd";
    connPill.style.color = "#555";

    stopHeartbeat();
    ws = new WebSocket(wsURL());

    ws.onopen = () => {{
      reconnectAttempts = 0;
      connPill.textContent = "connected";
      connPill.style.borderColor = "#9ad29a";
      connPill.style.color = "#1b5e20";
      startHeartbeat();
    }};

    ws.onclose = (ev) => {{
      stopHeartbeat();
      if (reconnectImmediately) {{
        reconnectImmediately = false;
        connect();
        return;
      }}
      reconnectAttempts++;
      const delay = getReconnectDelay();
      connPill.textContent = `disconnected (retrying in ${{Math.round(delay/1000)}}s…)`;
      connPill.style.borderColor = "#f0b4b4";
      connPill.style.color = "#8a1f1f";
      setTimeout(connect, delay);
    }};

    ws.onerror = () => {{
      // onclose will handle retry
    }};

    ws.onmessage = (ev) => {{
      let data = null;
      try {{ data = JSON.parse(ev.data); }} catch(e) {{ return; }}

      // Handle server ping response
      if (data.type === "pong") {{
        return;
      }}

      if (data.type === "init") {{
        rev = data.rev || 0;
        revSpan.textContent = String(rev);
        currentUser = normalizeUserName(data.user || currentUser);
        userInput.value = currentUser;
        storeUser(currentUser);
        applyTabs(data.tabs || [], data.active_tab_id || "", false);

        renderImages(data.images || []);
        renderFiles(data.files || []);
        setMsg("");
        return;
      }}

      if (data.type === "tabs_broadcast") {{
        rev = data.rev || rev;
        revSpan.textContent = String(rev);
        applyTabs(data.tabs || [], data.active_tab_id || activeTabId, true);
        return;
      }}

      if (data.type === "image_added" || data.type === "image_deleted") {{
        rev = data.rev || rev;
        revSpan.textContent = String(rev);

        // Re-fetch current JSON to render consistent lists
        refreshFromServer();
        return;
      }}

      if (data.type === "file_added" || data.type === "file_deleted") {{
        rev = data.rev || rev;
        revSpan.textContent = String(rev);
        refreshFromServer();
        return;
      }}

      if (data.type === "info") {{
        setMsg(data.message || "");
        return;
      }}
    }};
  }}

  function scheduleSend() {{
    if (suppressSend) return;
    if (!ws || ws.readyState !== 1) return;
    if (!activeTabId) return;

    if (sendTimer) clearTimeout(sendTimer);
    sendTimer = setTimeout(() => {{
      const t = textBox.value || "";
      const activeTab = getActiveTab();
      if (activeTab) activeTab.text = t;
      ws.send(JSON.stringify({{
        type:"text_update",
        user: currentUser,
        tab_id: activeTabId,
        text: t
      }}));
    }}, 160);
  }}

  async function refreshFromServer() {{
    try {{
      const qTab = activeTabId ? `&tab_id=${{encodeURIComponent(activeTabId)}}` : "";
      const r = await fetch(`/download.json?key=${{KEY}}&user=${{encodeURIComponent(currentUser || DEFAULT_USER)}}${{qTab}}`, {{cache:"no-store"}});
      if (!r.ok) return;
      const j = await r.json();
      applyTabs(j.tabs || [], j.active_tab_id || activeTabId, true);
      renderImages(j.images || []);
      renderFiles(j.files || []);
      revSpan.textContent = String(j.rev || 0);
    }} catch(e) {{}}
  }}

  function downloadText() {{
    const qTab = activeTabId ? `&tab_id=${{encodeURIComponent(activeTabId)}}` : "";
    window.open(`/download?key=${{KEY}}&user=${{encodeURIComponent(currentUser || DEFAULT_USER)}}${{qTab}}`, "_blank");
  }}
  function downloadJSON() {{
    const qTab = activeTabId ? `&tab_id=${{encodeURIComponent(activeTabId)}}` : "";
    window.open(`/download.json?key=${{KEY}}&user=${{encodeURIComponent(currentUser || DEFAULT_USER)}}${{qTab}}`, "_blank");
  }}

  function applyUserName() {{
    const nextUser = normalizeUserName(userInput.value);
    if (nextUser === currentUser) {{
      userInput.value = currentUser;
      return;
    }}
    currentUser = nextUser;
    userInput.value = currentUser;
    storeUser(currentUser);
    currentTabs = [];
    activeTabId = "";
    if (ws) {{
      reconnectImmediately = true;
      try {{ ws.close(); }} catch(e) {{}}
    }} else {{
      connect();
    }}
  }}

  function createTab() {{
    if (!ws || ws.readyState !== 1) return;
    ws.send(JSON.stringify({{type:"create_text_tab", user: currentUser}}));
  }}

  function renameCurrentTab() {{
    if (!ws || ws.readyState !== 1 || !activeTabId) return;
    const activeTab = getActiveTab();
    const nextTitle = window.prompt("Rename tab", activeTab && activeTab.title ? activeTab.title : "");
    if (nextTitle === null) return;
    ws.send(JSON.stringify({{
      type:"rename_text_tab",
      user: currentUser,
      tab_id: activeTabId,
      title: nextTitle
    }}));
  }}

  function deleteCurrentTab() {{
    if (!ws || ws.readyState !== 1 || !activeTabId) return;
    ws.send(JSON.stringify({{
      type:"delete_text_tab",
      user: currentUser,
      tab_id: activeTabId
    }}));
  }}

  // Image paste -> convert to dataURL -> WS
  document.addEventListener("paste", async (event) => {{
    if (!ws || ws.readyState !== 1) return;
    const items = (event.clipboardData && event.clipboardData.items) ? event.clipboardData.items : [];
    for (const it of items) {{
      if (it.kind === "file") {{
        const file = it.getAsFile();
        if (!file) continue;
        if (!file.type || !file.type.startsWith("image/")) continue;

        if (file.size > {MAX_IMAGE_BYTES}) {{
          setMsg(`Image too large. Max {MAX_IMAGE_BYTES} bytes.`);
          continue;
        }}

        const reader = new FileReader();
        const dataUrl = await new Promise((resolve) => {{
          reader.onload = () => resolve(reader.result);
          reader.readAsDataURL(file);
        }});
        ws.send(JSON.stringify({{type:"paste_image", data_url: dataUrl}}));
        setMsg("");
        event.preventDefault();
        return;
      }}
    }}
  }});

  // File uploads (drag/drop + picker)
  async function uploadOne(file) {{
    if (!file) return;
    if (file.size > {MAX_FILE_BYTES}) {{
      setMsg(`File too large. Max {MAX_FILE_BYTES} bytes.`);
      return;
    }}
    try {{
      setMsg(`Uploading: ${{file.name}} …`);
      const fd = new FormData();
      fd.append("file", file);
      const r = await fetch(`/upload?key=${{KEY}}`, {{
        method: "POST",
        body: fd
      }});
      const j = await r.json().catch(() => null);
      if (!r.ok) {{
        setMsg((j && j.detail) ? j.detail : `Upload failed: HTTP ${{r.status}}`);
        return;
      }}
      setMsg("");
      // server broadcast will refresh lists
    }} catch(e) {{
      setMsg("Upload failed (network error).");
    }}
  }}

  async function uploadMany(files) {{
    if (!files || !files.length) return;
    for (const f of files) {{
      await uploadOne(f);
    }}
  }}

  dropZone.addEventListener("dragover", (e) => {{
    e.preventDefault();
    dropZone.classList.add("drag");
  }});
  dropZone.addEventListener("dragleave", () => {{
    dropZone.classList.remove("drag");
  }});
  dropZone.addEventListener("drop", async (e) => {{
    e.preventDefault();
    dropZone.classList.remove("drag");
    const files = e.dataTransfer && e.dataTransfer.files ? Array.from(e.dataTransfer.files) : [];
    await uploadMany(files);
  }});

  filePicker.addEventListener("change", async () => {{
    const files = filePicker.files ? Array.from(filePicker.files) : [];
    filePicker.value = "";
    await uploadMany(files);
  }});

  imageLightbox.addEventListener("click", (e) => {{
    if (e.target === imageLightbox) {{
      closeImageLightbox();
    }}
  }});

  document.addEventListener("keydown", (e) => {{
    if (e.key === "Escape") {{
      closeImageLightbox();
    }}
  }});

  // Text sync
  textBox.addEventListener("input", scheduleSend);
  userInput.addEventListener("keydown", (e) => {{
    if (e.key === "Enter") {{
      applyUserName();
    }}
  }});

  currentUser = loadStoredUser();
  userInput.value = currentUser;
  connect();
</script>
</body>
</html>"""


# ─────────────────────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    # Local user gets redirected to admin; LAN users get a minimal page.
    if _is_local_request(request):
        return RedirectResponse(url="/admin", status_code=302)

    return HTMLResponse(
        "<h3>Local Whiteboard server is running.</h3>"
        "<p>Ask the host for a board link like:</p>"
        "<p><code>http://&lt;host-ip&gt;:8765/b/&lt;key&gt;</code></p>"
    )


@app.get("/admin", response_class=HTMLResponse)
async def admin_panel(request: Request):
    if not _is_local_request(request):
        # Hide key listing from LAN
        raise HTTPException(status_code=403, detail="Admin panel is local-only.")
    ips = _pick_lan_ipv4s()
    return HTMLResponse(_admin_html(ips))


@app.get("/b/{key}", response_class=HTMLResponse)
async def board_by_path(key: str):
    key = _require_key_in_allowlist(key)
    return HTMLResponse(_board_html(key))


@app.get("/whiteboard.html", response_class=HTMLResponse)
async def board_by_query(key: Optional[str] = Query(default=None)):
    key = _require_key_in_allowlist(key)
    return HTMLResponse(_board_html(key))


@app.get("/download", response_class=PlainTextResponse)
async def download_text(
    key: Optional[str] = Query(default=None),
    user: Optional[str] = Query(default=None),
    tab_id: Optional[str] = Query(default=None),
):
    key = _require_key_in_allowlist(key)
    board = await get_board(key)
    async with board.lock:
        tabs = board.tabs_for_user(_normalize_user_name(user))
        tab = next((it for it in tabs if it.get("id") == tab_id), tabs[0] if tabs else None)
        text = tab.get("text", "") if isinstance(tab, dict) else ""
        return PlainTextResponse(text if isinstance(text, str) else "")


@app.get("/download.json", response_class=JSONResponse)
async def download_json(
    key: Optional[str] = Query(default=None),
    user: Optional[str] = Query(default=None),
    tab_id: Optional[str] = Query(default=None),
):
    key = _require_key_in_allowlist(key)
    board = await get_board(key)
    safe_user = _normalize_user_name(user)
    async with board.lock:
        tabs = board.public_tabs_for_user(safe_user)
        active_tab = next((it for it in tabs if it.get("id") == tab_id), tabs[0] if tabs else None)
        return JSONResponse(
            {
                "key": board.key,
                "rev": board.rev,
                "user": safe_user,
                "tabs": tabs,
                "active_tab_id": active_tab.get("id", "") if isinstance(active_tab, dict) else "",
                "text": active_tab.get("text", "") if isinstance(active_tab, dict) else "",
                "images": board.public_images(),
                "files": board.public_files(),
            }
        )


@app.get("/img/{image_id}")
async def get_image(image_id: str, key: Optional[str] = Query(default=None)):
    key = _require_key_in_allowlist(key)
    board = await get_board(key)

    async with board.lock:
        meta = next((it for it in board.images if it.get("id") == image_id), None)
        if not meta:
            raise HTTPException(status_code=404, detail="Image not found")
        filename = meta.get("filename")
        if not isinstance(filename, str):
            raise HTTPException(status_code=404, detail="Image not found")
        path = board.img_dir / filename

    if not path.exists():
        raise HTTPException(status_code=404, detail="Image file missing")
    return FileResponse(path)


@app.get("/file/{file_id}")
async def get_file(file_id: str, key: Optional[str] = Query(default=None)):
    key = _require_key_in_allowlist(key)
    board = await get_board(key)

    async with board.lock:
        meta = next((it for it in board.files if it.get("id") == file_id), None)
        if not meta:
            raise HTTPException(status_code=404, detail="File not found")
        filename = meta.get("filename")
        disp_name = meta.get("name", "file")
        if not isinstance(filename, str):
            raise HTTPException(status_code=404, detail="File not found")
        path = board.file_dir / filename

    if not path.exists():
        raise HTTPException(status_code=404, detail="File missing on disk")
    return FileResponse(path, filename=str(disp_name))


@app.post("/upload", response_class=JSONResponse)
async def upload_file(
    key: Optional[str] = Query(default=None),
    file: UploadFile = File(...),
):
    """
    Upload ONE file via multipart/form-data for THIS key.
    Returns {ok: true, entry: public_file_entry}
    Broadcasts file_added to everyone on THIS key.
    """
    key = _require_key_in_allowlist(key)
    board = await get_board(key)

    if not file:
        raise HTTPException(status_code=400, detail="Missing file")

    orig_name = _safe_name(file.filename or "file")
    mime = (file.content_type or "application/octet-stream").strip() or "application/octet-stream"

    file_id = secrets.token_urlsafe(10).replace("-", "").replace("_", "")
    ext = _ext_from_name(orig_name)
    disk_name = f"{file_id}{ext}"
    final_path = board.file_dir / disk_name
    tmp_path = final_path.with_suffix(final_path.suffix + ".tmp")

    size = 0
    try:
        board.ensure_dirs()
        with tmp_path.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)  # 1 MB
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise HTTPException(status_code=413, detail=f"File too large (max {MAX_FILE_BYTES} bytes).")
                out.write(chunk)
    except HTTPException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        raise
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="Upload failed.")
    finally:
        try:
            await file.close()
        except Exception:
            pass

    os.replace(tmp_path, final_path)

    async with board.lock:
        if len(board.files) >= MAX_FILES:
            try:
                if final_path.exists():
                    final_path.unlink()
            except Exception:
                pass
            raise HTTPException(status_code=409, detail=f"File limit reached ({MAX_FILES}). Delete some first.")

        current_total = _total_bytes(board.files)
        if current_total + size > MAX_TOTAL_FILE_BYTES:
            try:
                if final_path.exists():
                    final_path.unlink()
            except Exception:
                pass
            raise HTTPException(status_code=409, detail="Board file storage limit reached. Delete some files.")

        meta = {
            "id": file_id,
            "name": orig_name,
            "mime": mime,
            "filename": disk_name,
            "size": int(size),
            "ts": int(time.time()),
        }
        board.files.append(meta)

        board.rev += 1
        board.save_to_disk()

        public_entry = {
            "id": file_id,
            "name": orig_name,
            "mime": mime,
            "size": int(size),
            "ts": meta["ts"],
            "url": _make_file_url(file_id, board.key),
        }
        payload = {
            "type": "file_added",
            "rev": board.rev,
            "file": public_entry,
            "file_count": len(board.files),
            "file_total_bytes": _total_bytes(board.files),
        }

    await broadcast_to_board(board, payload)
    return JSONResponse({"ok": True, "entry": public_entry})


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    key = ws.query_params.get("key")
    user = _normalize_user_name(ws.query_params.get("user"))
    try:
        key = _require_key_in_allowlist(key)
    except HTTPException:
        await ws.close(code=1008)
        return

    board = await get_board(key)

    await ws.accept()
    board.clients[ws] = user

    # send initial state
    async with board.lock:
        tabs = board.public_tabs_for_user(user)
        init_payload = {
            "type": "init",
            "key": board.key,
            "user": user,
            "rev": board.rev,
            "tabs": tabs,
            "active_tab_id": tabs[0]["id"] if tabs else "",
            "images": board.public_images(),
            "files": board.public_files(),
            "image_count": len(board.images),
            "image_total_bytes": _total_bytes(board.images),
            "file_count": len(board.files),
            "file_total_bytes": _total_bytes(board.files),
        }
    await ws.send_text(json.dumps(init_payload, ensure_ascii=False))

    try:
        while True:
            raw = await ws.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue

            msg_type = data.get("type")

            # Handle client ping -> respond with pong to keep ngrok connection alive
            if msg_type == "ping":
                await ws.send_text(json.dumps({"type": "pong", "ts": data.get("ts")}, ensure_ascii=False))
                continue

            if msg_type == "text_update":
                req_user = _normalize_user_name(data.get("user"))
                if req_user != user:
                    await ws.send_text(json.dumps({"type": "info", "message": "User mismatch. Refresh the page."}, ensure_ascii=False))
                    continue
                tab_id = data.get("tab_id")
                text = data.get("text", "")
                if not isinstance(tab_id, str) or not tab_id:
                    continue
                if not isinstance(text, str):
                    continue
                if len(text) > MAX_CHARS:
                    await ws.send_text(json.dumps({"type": "info", "message": f"Text too large (max {MAX_CHARS} chars)."}, ensure_ascii=False))
                    continue

                async with board.lock:
                    tabs = board.tabs_for_user(user)
                    tab = next((it for it in tabs if it.get("id") == tab_id), None)
                    if not isinstance(tab, dict):
                        await ws.send_text(json.dumps({"type": "info", "message": "Tab not found."}, ensure_ascii=False))
                        continue
                    tab["text"] = text
                    tab["ts"] = int(time.time())
                    board.rev += 1
                    board.save_to_disk()
                    payload = {
                        "type": "tabs_broadcast",
                        "rev": board.rev,
                        "tabs": board.public_tabs_for_user(user),
                        "active_tab_id": tab_id,
                    }

                await broadcast_to_board(board, payload, target_user=user)

            elif msg_type == "create_text_tab":
                req_user = _normalize_user_name(data.get("user"))
                if req_user != user:
                    await ws.send_text(json.dumps({"type": "info", "message": "User mismatch. Refresh the page."}, ensure_ascii=False))
                    continue

                async with board.lock:
                    tabs = board.tabs_for_user(user)
                    if len(tabs) >= MAX_TABS_PER_USER:
                        await ws.send_text(json.dumps({"type": "info", "message": f"Tab limit reached ({MAX_TABS_PER_USER})."}, ensure_ascii=False))
                        continue
                    new_tab = _make_default_tab(len(tabs) + 1)
                    tabs.append(new_tab)
                    board.rev += 1
                    board.save_to_disk()
                    payload = {
                        "type": "tabs_broadcast",
                        "rev": board.rev,
                        "tabs": board.public_tabs_for_user(user),
                        "active_tab_id": new_tab["id"],
                    }

                await broadcast_to_board(board, payload, target_user=user)

            elif msg_type == "delete_text_tab":
                req_user = _normalize_user_name(data.get("user"))
                if req_user != user:
                    await ws.send_text(json.dumps({"type": "info", "message": "User mismatch. Refresh the page."}, ensure_ascii=False))
                    continue
                tab_id = data.get("tab_id")
                if not isinstance(tab_id, str) or not tab_id:
                    continue

                async with board.lock:
                    tabs = board.tabs_for_user(user)
                    if len(tabs) <= 1:
                        await ws.send_text(json.dumps({"type": "info", "message": "Keep at least one tab for each user."}, ensure_ascii=False))
                        continue
                    idx = next((i for i, it in enumerate(tabs) if it.get("id") == tab_id), -1)
                    if idx < 0:
                        await ws.send_text(json.dumps({"type": "info", "message": "Tab not found."}, ensure_ascii=False))
                        continue
                    tabs.pop(idx)
                    next_tab_id = tabs[min(idx, len(tabs) - 1)]["id"]
                    board.rev += 1
                    board.save_to_disk()
                    payload = {
                        "type": "tabs_broadcast",
                        "rev": board.rev,
                        "tabs": board.public_tabs_for_user(user),
                        "active_tab_id": next_tab_id,
                    }

                await broadcast_to_board(board, payload, target_user=user)

            elif msg_type == "rename_text_tab":
                req_user = _normalize_user_name(data.get("user"))
                if req_user != user:
                    await ws.send_text(json.dumps({"type": "info", "message": "User mismatch. Refresh the page."}, ensure_ascii=False))
                    continue
                tab_id = data.get("tab_id")
                title = data.get("title")
                if not isinstance(tab_id, str) or not tab_id:
                    continue

                async with board.lock:
                    tabs = board.tabs_for_user(user)
                    tab = next((it for it in tabs if it.get("id") == tab_id), None)
                    if not isinstance(tab, dict):
                        await ws.send_text(json.dumps({"type": "info", "message": "Tab not found."}, ensure_ascii=False))
                        continue
                    fallback = str(tab.get("title", "Tab")) or "Tab"
                    tab["title"] = _normalize_tab_title(title, fallback)
                    tab["ts"] = int(time.time())
                    board.rev += 1
                    board.save_to_disk()
                    payload = {
                        "type": "tabs_broadcast",
                        "rev": board.rev,
                        "tabs": board.public_tabs_for_user(user),
                        "active_tab_id": tab_id,
                    }

                await broadcast_to_board(board, payload, target_user=user)

            elif msg_type == "paste_image":
                data_url = data.get("data_url")
                if not isinstance(data_url, str):
                    continue

                try:
                    mime, raw_bytes = _parse_data_url(data_url)
                except Exception:
                    await ws.send_text(json.dumps({"type": "info", "message": "Bad image data."}, ensure_ascii=False))
                    continue

                if mime not in ALLOWED_MIME_TO_EXT:
                    await ws.send_text(json.dumps({"type": "info", "message": f"Unsupported image type: {mime}"}, ensure_ascii=False))
                    continue

                if len(raw_bytes) > MAX_IMAGE_BYTES:
                    await ws.send_text(json.dumps({"type": "info", "message": f"Image too large (max {MAX_IMAGE_BYTES} bytes)."}, ensure_ascii=False))
                    continue

                async with board.lock:
                    if len(board.images) >= MAX_IMAGES:
                        await ws.send_text(json.dumps({"type": "info", "message": f"Image limit reached ({MAX_IMAGES}). Delete some first."}, ensure_ascii=False))
                        continue

                    current_total = _total_bytes(board.images)
                    if current_total + len(raw_bytes) > MAX_TOTAL_IMAGE_BYTES:
                        await ws.send_text(json.dumps({"type": "info", "message": "Board image storage limit reached. Delete some images."}, ensure_ascii=False))
                        continue

                    board.ensure_dirs()
                    img_id = secrets.token_urlsafe(8).replace("-", "").replace("_", "")
                    ext = ALLOWED_MIME_TO_EXT[mime]
                    filename = f"{img_id}{ext}"
                    path = board.img_dir / filename

                    tmp = path.with_suffix(path.suffix + ".tmp")
                    tmp.write_bytes(raw_bytes)
                    os.replace(tmp, path)

                    meta = {"id": img_id, "mime": mime, "filename": filename, "size": len(raw_bytes), "ts": int(time.time())}
                    board.images.append(meta)

                    board.rev += 1
                    board.save_to_disk()

                    payload = {
                        "type": "image_added",
                        "rev": board.rev,
                        "image": {
                            "id": img_id,
                            "mime": mime,
                            "size": len(raw_bytes),
                            "ts": meta["ts"],
                            "url": _make_image_url(img_id, board.key),
                        },
                        "image_count": len(board.images),
                        "image_total_bytes": _total_bytes(board.images),
                    }

                await broadcast_to_board(board, payload)

            elif msg_type == "delete_image":
                image_id = data.get("id")
                if not isinstance(image_id, str) or not image_id:
                    continue

                async with board.lock:
                    deleted, msg = _delete_item_locked(board.images, image_id, board.img_dir)
                    if deleted:
                        board.rev += 1
                        board.save_to_disk()
                        payload = {
                            "type": "image_deleted",
                            "rev": board.rev,
                            "id": image_id,
                            "image_count": len(board.images),
                            "image_total_bytes": _total_bytes(board.images),
                        }
                    else:
                        payload = None

                if payload is not None:
                    await broadcast_to_board(board, payload)
                else:
                    await ws.send_text(json.dumps({"type": "info", "message": msg}, ensure_ascii=False))

            elif msg_type == "delete_file":
                file_id = data.get("id")
                if not isinstance(file_id, str) or not file_id:
                    continue

                async with board.lock:
                    deleted, msg = _delete_item_locked(board.files, file_id, board.file_dir)
                    if deleted:
                        board.rev += 1
                        board.save_to_disk()
                        payload = {
                            "type": "file_deleted",
                            "rev": board.rev,
                            "id": file_id,
                            "file_count": len(board.files),
                            "file_total_bytes": _total_bytes(board.files),
                        }
                    else:
                        payload = None

                if payload is not None:
                    await broadcast_to_board(board, payload)
                else:
                    await ws.send_text(json.dumps({"type": "info", "message": msg}, ensure_ascii=False))

            else:
                continue

    except WebSocketDisconnect:
        pass
    finally:
        board.clients.pop(ws, None)


# ─────────────────────────────────────────────────────────────
# Launch
# ─────────────────────────────────────────────────────────────

def _open_admin_tab():
    # tiny delay so uvicorn is listening
    time.sleep(0.6)
    try:
        webbrowser.open(f"http://127.0.0.1:{PORT}/admin")
    except Exception:
        pass


if __name__ == "__main__":
    print("Local Whiteboard App is starting…")
    print(f"Listening on: http://{HOST}:{PORT}/")

    if REQUIRE_KEYS:
        print("Keys enabled. Allowed keys:")
        for k in ALLOWED_KEYS.keys():
            label = (ALLOWED_KEYS.get(k) or {}).get("label", "")
            print(f"  - {k}" + (f" ({label})" if label else ""))
        print(f"Admin panel (local-only): http://127.0.0.1:{PORT}/admin")
        print("Share link format: http://<LAN-IP>:{}/b/<KEY>".format(PORT))
    else:
        print("WARNING: REQUIRE_KEYS=False — any key will create its own instance folder.")
        print(f"Admin panel (local-only): http://127.0.0.1:{PORT}/admin")

    # auto-open admin control panel
    threading.Thread(target=_open_admin_tab, daemon=True).start()

    uvicorn.run(app, host=HOST, port=PORT, log_level="info")

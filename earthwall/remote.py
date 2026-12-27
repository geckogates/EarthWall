"""
Real view for other devices: a small web server in the app that draws any
view of the Earth as it looks now, in any size, for a phone's wallpaper
(android/) or anything else that can open a link. All the work is done here;
whoever asks gets a finished picture. Switched on in the window's Remote tab
(gui_remote_tab.py), off by default, never without a user name and password.

  /view.jpg?w=1440&h=3120        also .webp and .png

    w, h     size in pixels
    center   "sun" (default): the middle is where the sun is highest, so it
             is always the day side; or a longitude, east positive
    shift    degrees that the middle is moved east (or west: negative), so
             that a view can follow the sun without having it in the middle
    lat      latitude of the middle. Default: the equator; for a globe that
             follows the sun, the latitude where the sun is highest. Past
             the poles a flat map is black
    shape    "flat" (default) or "globe"
    zoom     0.5 to 8. 1 (default): the map, pole to pole, is as high as the picture
             (flat), or the globe just fits
    up       only for a globe: how far it is moved up from the middle (or down:
             negative), in percent of the picture's height, -100 to 100
    q        quality of .jpg and .webp, 1-100, default 90

  /              a page to put such a link together (assets/remote.html)
  /status.json   how old the satellite pictures are
  /EarthWall.apk the phone app, if it was built here

The satellite pictures are the ones the app makes for itself (realview.py),
also while the wallpaper shows another map: see realview._for_remote().

Made to stand on the open internet:

  - https only. The key and certificate are made here once (remote.pem), so
    no authority vouches for them: a browser warns the first time, and the
    phone app asks whether the code it sees (key_code()) is the one in the
    Remote tab, then trusts only that key.
  - Nothing is answered without the name and password, always in the same
    words. Guessing: see _Door.
  - The password is kept only as a hash, in a file of its own (remote.json),
    so that exported settings and profiles don't contain it.

No Qt in here.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib
import ipaddress
import json
import math
import os
import secrets
import socket
import ssl
import sys
import threading
import time
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import numpy as np
from PIL import Image, ImageFilter

from . import realview
from .settings import CONFIG_DIR
from .sun import subsolar_point

# (The package also has a function of that name.)
draw = importlib.import_module("earthwall.render")

CONFIG_PATH = CONFIG_DIR / "remote.json"
_HERE = Path(__file__).resolve().parent.parent
PAGE_PATH = _HERE / "assets" / "remote.html"
SIGN_IN_PATH = _HERE / "assets" / "sign-in.html"
COOKIE = "__Host-signed-in"  # (the prefix: only over https, only from here)
# The phone app, if it was built on this computer: the page offers it.
APP_PATH = _HERE / "android/app/build/outputs/apk/release/app-release.apk"
# Windows hands out lower numbers to other programs, at random, on some PCs.
DEFAULTS = {"enabled": False, "port": 18785, "user": "", "salt": "", "hash": ""}
KEY_PATH = CONFIG_DIR / "remote.pem"
SHORTEST_PASSWORD = 12

SLOT = 300                # a view is drawn again when it is this old
MOST_PIXELS = 34_000_000  # 8K
THREADS = 4
FORMATS = {"jpg": ("JPEG", "image/jpeg"), "webp": ("WEBP", "image/webp"),
           "png": ("PNG", "image/png")}
MOST_CONNECTIONS = 40, 8  # at once: in all, and from one address


class Wrong(ValueError):
    """The request makes no sense; the text goes back to whoever asked."""


# ------------------------------------------------------- name and password

def load_config() -> dict:
    try:
        return {**DEFAULTS, **json.loads(CONFIG_PATH.read_text())}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def save_config(config: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, indent=1))
    os.replace(tmp, CONFIG_PATH)


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(),
                               200_000).hex()


def set_password(config: dict, password: str) -> None:
    config["salt"] = secrets.token_hex(16)
    config["hash"] = _hash(password, config["salt"])


def make_password() -> str:
    """One that nobody guesses and that can be typed on a phone."""
    letters = "abcdefghjkmnpqrstuvwxyz23456789"  # none that look alike
    return "-".join("".join(secrets.choice(letters) for _ in range(4))
                    for _ in range(4))


def _whose(address: str) -> tuple[str, bool]:
    """(who to count wrong tries for, whether it is at home or in the VPN)."""
    try:
        ip = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return address, False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    near = (ip.is_private or ip.is_loopback or ip.is_link_local
            # not on the internet either; some VPNs use these
            or ip in ipaddress.ip_network("100.64.0.0/10"))
    if ip.version == 6 and not near:  # one house has all of a /64
        return str(ipaddress.ip_network((ip, 64), strict=False)), False
    return str(ip), near


class _Door:
    """Lets the right name and password in, and ends guessing.

    One address: TRIES wrong ones, then it is locked out for LOCK seconds,
    twice as long every further time, up to a day. While locked out even the
    right password doesn't help, or guessing could go on.

    Many addresses together (bots do that): after ALL_TRIES wrong ones within
    an hour no stranger's password is looked at until that hour is over; the
    own network, the VPN and addresses that got in before still get in."""

    TRIES, LOCK, LONGEST = 5, 15 * 60, 24 * 3600
    ALL_TRIES, HOUR = 60, 3600

    def __init__(self, config: dict, clock=time.time):
        self._config, self._clock = dict(config), clock
        self._known: set[str] = set()   # headers that were right
        self._friends: set[str] = set()  # who sent them
        # who: [wrong tries since the last lock, locks so far, until, last try]
        self._bad: OrderedDict = OrderedDict()
        self._all: list[float] = []      # wrong tries of strangers
        self._lock = threading.Lock()
        self.wrong = 0                   # since the start, for the window

    def check(self, header: str | None, address: str) -> tuple[int, int]:
        """(200 or 401 or 429, seconds to wait)."""
        who, near = _whose(address)
        with self._lock:
            now = self._clock()
            bad = self._bad.get(who)
            if bad and now < bad[2]:
                return 429, int(bad[2] - now) + 1
            if not header:
                return 401, 0
            self._all = [t for t in self._all if now - t < self.HOUR]
            if (len(self._all) >= self.ALL_TRIES and not near
                    and who not in self._friends):
                return 429, int(self._all[0] + self.HOUR - now) + 1
            seen = hashlib.sha256(header.encode()).hexdigest()
            if seen in self._known or self._right(header):
                self._known.add(seen)
                self._friends.add(who)
                self._bad.pop(who, None)
                return 200, 0
            self.wrong += 1
            if not near:
                self._all.append(now)
            if not bad or now - bad[3] > 2 * self.LONGEST:
                bad = [0, 0, 0.0, now]
            bad[0], bad[3] = bad[0] + 1, now
            if bad[0] >= self.TRIES:
                bad[2] = now + min(self.LONGEST, self.LOCK * 2 ** bad[1])
                bad[0], bad[1] = 0, bad[1] + 1
            self._bad[who] = bad
            self._bad.move_to_end(who)
            while len(self._bad) > 10_000:
                self._bad.popitem(last=False)
            return (429, int(bad[2] - now)) if now < bad[2] else (401, 0)

    # Browsers sign in on a page and get a cookie; everything else sends the
    # name and password every time. The cookie is an end date, signed with the
    # stored hash: a new password makes every cookie worthless, a restart
    # doesn't. It can't be guessed, so it still counts during a lock-out.

    STAYS = 30 * 24 * 3600

    def cookie(self, until: int | None = None) -> str:
        until = until or int(self._clock()) + self.STAYS
        what = f"{self._config['user']}|{until}".encode()
        return f"{until}." + hmac.new(self._config["hash"].encode(), what,
                                      hashlib.sha256).hexdigest()

    def knows(self, cookie: str) -> bool:
        until = cookie.partition(".")[0]
        return (bool(self._config["hash"]) and len(cookie) < 100
                and until.isascii() and until.isdigit()
                and self._clock() < int(until)
                and hmac.compare_digest(cookie.encode(),
                                        self.cookie(int(until)).encode()))

    def locked_out(self) -> int:
        now = self._clock()
        with self._lock:
            return sum(now < bad[2] for bad in self._bad.values())

    def _right(self, header: str) -> bool:
        kind, _, rest = header.partition(" ")
        try:
            user, colon, password = base64.b64decode(rest).decode().partition(":")
        except ValueError:
            return False
        if (kind.lower() != "basic" or not colon or not self._config["hash"]
                or len(password) > 200):
            return False
        same = hmac.compare_digest(_hash(password, self._config["salt"]),
                                   self._config["hash"])
        return hmac.compare_digest(user.encode(),
                                   self._config["user"].encode()) and same


# ---------------------------------------------------------- key and certificate

def _make_key() -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "EarthWall")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=2))
        .not_valid_after(now + timedelta(days=20 * 365))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("earthwall")]),
                       critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None),
                       critical=True)
        .sign(key, hashes.SHA256()))
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = KEY_PATH.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                   "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM,
                                  serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
        f.write(certificate.public_bytes(serialization.Encoding.PEM))
    os.replace(tmp, KEY_PATH)


def key_code() -> str:
    """The code that tells this computer from others: the start of the
    SHA-256 of its public key. The phone app shows the same one."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    certificate = x509.load_pem_x509_certificate(KEY_PATH.read_bytes())
    public = certificate.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo)
    digest = hashlib.sha256(public).hexdigest().upper()[:24]
    return " ".join(digest[i:i + 4] for i in range(0, 24, 4))


# ------------------------------------------------------------------ views

def _number(query: dict, name: str, default: float, low: float, high: float) -> float:
    text = query.get(name, "")
    if text == "":
        return default
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not low <= value <= high:
        raise Wrong(f"{name} must be a number from {low:g} to {high:g}")
    return value


def _one_of(query: dict, name: str, choices: tuple) -> str:
    value = query.get(name) or choices[0]
    if value not in choices:
        raise Wrong(f"{name} must be one of: {', '.join(choices)}")
    return value


def read_view(query: dict) -> dict:
    """The view somebody asks for, checked."""
    view = {
        "w": int(_number(query, "w", 1920, 16, 8192)),
        "h": int(_number(query, "h", 1080, 16, 8192)),
        "shape": _one_of(query, "shape", ("flat", "globe")),
        "zoom": _number(query, "zoom", 1.0, 0.5, 8.0),
        "up": _number(query, "up", 0, -100, 100),
        "q": int(_number(query, "q", 90, 1, 100)),
        "lon": None if query.get("center", "sun") in ("sun", "")
        else _number(query, "center", 0, -180, 180),
        "shift": _number(query, "shift", 0, -180, 180),
        "lat": _number(query, "lat", 0, -90, 90) if query.get("lat") else None,
    }
    if view["w"] * view["h"] > MOST_PIXELS:
        raise Wrong("at most 7680 x 4320 pixels")
    return view


def flat(view: dict, when: datetime) -> Image.Image:
    """A piece of the flat map. render.py does the same by way of the whole
    world at once; for a phone that is five times the work."""
    w, h, zoom = view["w"], view["h"], view["zoom"]
    sub_lat, sub_lon = subsolar_point(when)
    lon0 = (sub_lon if view["lon"] is None else view["lon"]) + view["shift"]
    lat0 = view["lat"] or 0.0
    per_degree = h * zoom / 180

    top = max(0, round(h / 2 - (90 - lat0) * per_degree))
    rows = min(h, round(h / 2 + (90 + lat0) * per_degree)) - top
    lon = lon0 + (np.arange(w) + 0.5 - w / 2) / per_degree
    lat = lat0 - (np.arange(rows) + 0.5 + top - h / 2) / per_degree

    # A small view needs only a half, quarter or eighth of the satellite
    # pictures' pixels, and a JPEG that size is read much faster.
    less = next((n for n in (8, 4, 2)
                 if realview.W / n / 360 >= 1.3 * per_degree), 1)
    world_w, world_h = realview.W // less, realview.H // less
    k = world_w / 360  # its pixels per degree
    x0, x1 = ((lon0 + side * w / 2 / per_degree + 180) * k for side in (-1, 1))
    y0 = max(0.0, (90 - lat[0] - 0.5 / per_degree) * k)
    y1 = min(world_h, y0 + rows / per_degree * k)
    left, up = math.floor(x0), math.floor(y0)
    right, low = math.ceil(x1), math.ceil(y1)
    box = (x0 - left, y0 - up, x1 - left, y1 - up)

    def piece(path: Path) -> Image.Image:
        part = Image.new("RGB", (right - left, low - up))
        with Image.open(path) as im:
            im.draft("RGB", (world_w, world_h))
            # The world goes on at its other side.
            for turn in range(left // world_w, (right - 1) // world_w + 1):
                start = turn * world_w
                a, b = max(left, start), min(right, start + world_w)
                part.paste(im.crop((a - start, up, b - start, low)), (a - left, 0))
        return part.resize((w, rows), Image.LANCZOS, box=box)

    lit = draw._composite_real_view(
        piece(realview.DAY_PATH), piece(realview.NIGHT_PATH), sub_lat, sub_lon,
        True, 1.0, THREADS, lat, lon)
    lit = lit.filter(ImageFilter.UnsharpMask(radius=1.5, percent=60, threshold=2))
    if rows == h:
        return lit
    canvas = Image.new("RGB", (w, h))
    canvas.paste(lit, (0, top))
    return canvas


def globe(view: dict, when: datetime) -> Image.Image:
    sub_lat, sub_lon = subsolar_point(when)
    lon, lat = view["lon"], view["lat"]
    if lat is None:
        lat = sub_lat if lon is None else 0.0
    if lon is None:
        lon = sub_lon
    kept = set(draw._RESIZED_CACHE)
    try:
        return draw._render_map_image(
            view["w"], view["h"], [], when, sub_lat, sub_lon, realview.MAP_ID,
            (lon + view["shift"] + 180) % 360 - 180, 7.0, 0.85, None, 0.0, 1.0,
            True, "C", None, max_render_threads=THREADS,
            view={"projection": "globe", "center_lat": lat,
                  "zoom": view["zoom"], "globe_up": view["up"] / 100,
                  "show_stars": True, "star_density": 1.5,
                  "atmosphere_glow": True, "one_off": True})
    finally:
        for key in set(draw._RESIZED_CACHE) - kept:  # 100 MB and more
            draw._RESIZED_CACHE.pop(key, None)


class _Views:
    """Draws one view at a time and remembers the last few."""

    def __init__(self):
        self._done: OrderedDict = OrderedDict()  # what -> file
        self._lock = threading.Lock()

    def get(self, view: dict, kind: str) -> tuple[bytes, str]:
        """(file, name of this version of it)."""
        with self._lock:
            built = realview.DAY_PATH.stat().st_mtime_ns
            key = json.dumps([view, kind, int(time.time() // SLOT), built])
            tag = hashlib.sha256(key.encode()).hexdigest()[:20]
            if key in self._done:
                self._done.move_to_end(key)
                return self._done[key], tag
            image = (globe if view["shape"] == "globe" else flat)(
                view, datetime.now(timezone.utc))
            out = BytesIO()
            if kind == "png":
                image.save(out, "PNG", compress_level=4)
            elif kind == "webp":
                image.save(out, "WEBP", quality=view["q"], method=3)
            else:
                image.save(out, "JPEG", quality=view["q"], optimize=True)
            data = out.getvalue()
            while self._done and (
                    len(self._done) >= 12
                    or sum(map(len, self._done.values())) + len(data) > 40e6):
                self._done.popitem(last=False)
            self._done[key] = data
            return data, tag


def status() -> dict:
    """What /status.json says."""
    last = (realview.info() if realview.ready() else None) or {}
    taken = sorted(last.get("satellites", {}).values())
    sub_lat, sub_lon = subsolar_point(datetime.now(timezone.utc))
    return {"ready": realview.ready(),
            "sun": [round(sub_lon, 3), round(sub_lat, 3)],
            "taken": [taken[0], taken[-1]] if taken else None,
            "built": last.get("started"),
            "missing": sorted(last.get("problems", {})),
            "now": time.time()}


# ------------------------------------------------------------------ the web

class _Handler(BaseHTTPRequestHandler):
    # The line stays open: on some Windows PCs an answer now and then loses
    # its end if the server hangs up right behind it.
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "web", ""
    timeout = 30

    def log_message(self, *args) -> None:
        pass

    def reply(self, code: int, kind: str, data: bytes, **headers) -> None:
        self.send_response(code)
        if code != 304:
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), str(value))
        self.end_headers()
        if self.command != "HEAD" and code != 304:
            self.wfile.write(data)

    def reply_json(self, code: int, what: dict, **headers) -> None:
        self.reply(code, "application/json", json.dumps(what).encode(), **headers)

    def do_GET(self) -> None:
        self._safely(self._answer)

    do_HEAD = do_GET

    def do_POST(self) -> None:
        self._safely(self._sign_in)

    def _safely(self, answer) -> None:
        try:
            answer()
        except Wrong as e:
            self.reply_json(400, {"error": str(e)})
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as e:  # noqa: BLE001
            self.server.remote.error = f"{type(e).__name__}: {e}"[:200]
            self.reply_json(500, {"error": "This view could not be drawn."})

    @property
    def _address(self) -> str:
        return self.client_address[0].removeprefix("::ffff:")

    def _sign_in_page(self, code: int, said: str = "", **headers) -> None:
        self.reply(code, "text/html; charset=utf-8", SIGN_IN_PATH.read_bytes()
                   .replace(b"<!--said-->", said.encode()), **headers)

    def _sign_in(self) -> None:
        length = self.headers.get("Content-Length", "")
        length = int(length) if length.isascii() and length.isdigit() else 0
        # (An answer can get lost if something sent is left unread.)
        sent = self.rfile.read(min(length, 50_000))
        if self.path != "/sign-in" or length > 2000:
            self.close_connection = True
            raise Wrong("Only the sign-in page sends something here.")
        form = parse_qs(sent.decode("utf-8", "replace"))
        pair = (form.get("user", [""])[0].strip() + ":"
                + form.get("password", [""])[0])
        door = self.server.remote.door
        code, wait = door.check(
            "Basic " + base64.b64encode(pair.encode()).decode(), self._address)
        if code == 200:
            self.reply(303, "text/plain", b"", Location="/", Set_Cookie=
                       f"{COOKIE}={door.cookie()}; Max-Age={door.STAYS}; Path=/; "
                       "Secure; HttpOnly; SameSite=Lax")
        elif code == 429:
            self._sign_in_page(429, "Too many wrong passwords. Try again in "
                               f"{wait // 60 + 1} minutes.", Retry_After=wait)
        else:
            self._sign_in_page(401, "That user name or password isn't right.")

    def _signed_in(self) -> bool:
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and self.server.remote.door.knows(value):
                return True
        return False

    def _answer(self) -> None:
        remote = self.server.remote
        address = self._address
        code, wait = 200, 0
        browser = self.headers.get("Sec-Fetch-Mode")
        if not self._signed_in():
            # A browser that once got a password in its own window goes on
            # sending it, also when it is out of date: that is no guessing.
            code, wait = remote.door.check(
                None if browser else self.headers.get("Authorization"), address)
        if code == 401:
            if "text/html" in self.headers.get("Accept", ""):
                self._sign_in_page(401)
            elif browser:                   # our own page asks
                self.reply_json(401, {"error": "Signed out."})
            else:
                self.reply_json(
                    401, {"error": "User name and password, please."},
                    WWW_Authenticate='Basic realm="Sign in", charset="UTF-8"')
            return
        if code == 429:
            self.reply_json(429, {"error": "Too many wrong passwords. Try "
                                  "again later."}, Retry_After=wait)
            return
        url = urlsplit(self.path)
        if url.path == "/":
            self.reply(200, "text/html; charset=utf-8", PAGE_PATH.read_bytes())
        elif url.path == "/status.json":
            self.reply_json(200, status() | {"app": APP_PATH.exists()})
        elif url.path == "/EarthWall.apk" and APP_PATH.exists():
            self.reply(200, "application/vnd.android.package-archive",
                       APP_PATH.read_bytes(), Content_Disposition=
                       'attachment; filename="EarthWall.apk"')
        elif url.path.startswith("/view.") and url.path[6:] in FORMATS:
            query = {k: v[-1].strip() for k, v in
                     parse_qs(url.query, keep_blank_values=True).items()}
            self._view(remote, read_view(query), url.path[6:], address)
        else:
            self.reply_json(404, {"error": "There is only /, /view.jpg and "
                                  "/status.json."})

    def _view(self, remote: "Remote", view: dict, kind: str, address: str) -> None:
        remote.asked(address, view)
        if not realview.ready():
            self.reply_json(503, {"error": "The first satellite pictures are on "
                                  "their way. That takes a few minutes."},
                            Retry_After=60)
            return
        now = status()
        headers = {}
        if now["taken"]:
            headers["X_Taken"] = "{:.0f}-{:.0f}".format(*now["taken"])
        if remote.pictures_old():
            headers["X_Again"] = 120  # new ones are being made: ask again soon
        data, tag = remote.views.get(view, kind)
        if self.headers.get("If-None-Match") == f'"{tag}"':
            self.reply(304, "", b"", ETag=f'"{tag}"', **headers)
        else:
            self.reply(200, FORMATS[kind][1], data, ETag=f'"{tag}"', **headers)


def _tls_context() -> ssl.SSLContext:
    # Packages that make Python trust the system's certificates (truststore,
    # pip-system-certs) put a class of their own in place of ssl.SSLContext.
    # It only works for calling others, so take the real one beneath it.
    real = next(c for c in ssl.SSLContext.__mro__ if c.__module__ == "ssl")
    context = real(ssl.PROTOCOL_TLS_SERVER)
    # (By way of its parent: with such a package, setting it calls itself.)
    real.__base__.minimum_version.__set__(context, ssl.TLSVersion.TLSv1_2)
    context.load_cert_chain(KEY_PATH)
    return context


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows "reuse" means that two programs can have the same port.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, port: int, remote: "Remote"):
        self.remote = remote
        both = socket.has_dualstack_ipv6()
        self.address_family = socket.AF_INET6 if both else socket.AF_INET
        self._open: Counter = Counter()  # connections of each address
        self._open_lock = threading.Lock()
        self._tls = _tls_context()
        super().__init__(("::" if both else "", port), _Handler)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        self.socket.bind(self.server_address)  # (not super's: it looks up a name)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = "", self.server_address[1]

    def get_request(self):
        plain, address = super().get_request()
        plain.settimeout(_Handler.timeout)
        # The handshake comes with the first reading, in the connection's own
        # thread: nobody can hold up the others with it.
        return self._tls.wrap_socket(plain, server_side=True,
                                     do_handshake_on_connect=False), address

    def process_request(self, request, client_address) -> None:
        who = _whose(client_address[0])[0]
        with self._open_lock:
            full = (sum(self._open.values()) >= MOST_CONNECTIONS[0]
                    or self._open[who] >= MOST_CONNECTIONS[1])
            if not full:
                self._open[who] += 1
        if full:
            self.shutdown_request(request)
        else:
            super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._open_lock:
                # (This also drops those that are at zero.)
                self._open -= Counter([_whose(client_address[0])[0]])

    def handle_error(self, request, client_address) -> None:
        pass  # somebody hung up, or doesn't speak https


class Remote:
    """The server as the app sees it. `wake()` is called when new satellite
    pictures would be welcome."""

    def __init__(self, wake=lambda: None, minutes=lambda: 30):
        self._wake, self._minutes = wake, minutes
        self._server: _Server | None = None
        self.door: _Door | None = None
        self.views = _Views()
        self.error = ""
        self.last: tuple[float, str, dict] | None = None  # who asked for what

    @property
    def port(self) -> int | None:
        return self._server.server_port if self._server else None

    def start(self, config: dict) -> bool:
        """(Re)start as configured. False: see `error`."""
        self.stop()
        self.error = ""
        if not config.get("enabled"):
            return False
        if not config.get("user") or not config.get("hash"):
            self.error = "Needs a user name and a password."
            return False
        self.door = _Door(config)
        try:
            if not KEY_PATH.exists():
                _make_key()
        except Exception as e:  # noqa: BLE001  (no cryptography package, say)
            self.error = f"Couldn't make the key for https: {e}"
            return False
        try:
            self._server = _Server(int(config["port"]), self)
        except ssl.SSLError as e:
            self.error = f"The key in {KEY_PATH} can't be used: {e}"
            return False
        except (OSError, OverflowError, ValueError):
            self.error = (f"Port {config['port']} can't be used, another program "
                          "probably has it. Try another number.")
            return False
        threading.Thread(target=self._server.serve_forever, args=(0.1,),
                         daemon=True, name="earthwall-remote").start()
        realview.serving = True
        self._wake()
        return True

    def stop(self) -> None:
        realview.serving = False
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()

    def asked(self, address: str, view: dict) -> None:
        self.last = time.time(), address, view
        realview.note_asked()
        if self.pictures_old():
            self._wake()

    def pictures_old(self) -> bool:
        """Older than they get while somebody uses them."""
        started = (realview.info() or {}).get("started", 0)
        return time.time() - started > (max(10, self._minutes()) + 6) * 60

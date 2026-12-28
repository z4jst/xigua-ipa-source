#!/usr/bin/env python3
"""Generate an ESign / AltStore compatible JSON source from GitHub Releases.

Uses only the Python 3 standard library.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import pathlib
import plistlib
import re
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from typing import Any

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DEFAULT_USER_AGENT = "xigua-esign-source/1.0 (+https://github.com)"
DEFAULT_MAX_VERSIONS = 5
DEFAULT_MAX_CHANGELOG_CHARS = 1500
CHANGELOG_TRUNCATE_SUFFIX = "\n\n…（完整更新日志请前往 GitHub Release 查看）"


class RangeNotSupportedError(RuntimeError):
    """Raised when a remote server ignores HTTP Range requests."""


class HTTPRangeFile(io.RawIOBase):
    """Minimal seekable read-only file backed by HTTP Range requests."""

    def __init__(
        self,
        url: str,
        size: int,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
        retries: int = 2,
    ) -> None:
        super().__init__()
        self.url = url
        self.size = size
        self.headers = dict(headers or {})
        self.timeout = timeout
        self.retries = retries
        self.pos = 0
        self.bytes_fetched = 0
        self.reqs = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self.pos + offset
        elif whence == io.SEEK_END:
            target = self.size + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        if target < 0:
            raise ValueError(f"Negative seek position: {target}")
        self.pos = target
        return self.pos

    def readinto(self, b: Any) -> int:
        if self.pos >= self.size:
            return 0
        view = memoryview(b).cast("B")
        want = len(view)
        if want == 0:
            return 0
        end = min(self.pos + want - 1, self.size - 1)
        req_headers = dict(self.headers)
        req_headers["Range"] = f"bytes={self.pos}-{end}"

        last_exc: Exception | None = None
        data = b""
        for attempt in range(self.retries + 1):
            try:
                req = urllib.request.Request(self.url, headers=req_headers)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status = getattr(resp, "status", 200)
                    if status != 206:
                        raise RangeNotSupportedError(
                            f"Expected HTTP 206 for range request, got {status}"
                        )
                    data = resp.read()
                last_exc = None
                break
            except RangeNotSupportedError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt < self.retries:
                    time.sleep(0.5 * (attempt + 1))

        if last_exc is not None:
            raise last_exc

        n = min(len(data), want)
        view[:n] = data[:n]
        self.pos += n
        self.bytes_fetched += len(data)
        self.reqs += 1
        return n


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter_scanlines(raw: bytes, width: int, height: int, bpp: int) -> list[bytearray]:
    stride = width * bpp
    expected_len = height * (1 + stride)
    if len(raw) != expected_len:
        raise ValueError(
            f"Unexpected PNG scanline buffer size: got {len(raw)}, expected {expected_len}"
        )

    rows: list[bytearray] = []
    prev = bytearray(stride)
    offset = 0
    for _ in range(height):
        ftype = raw[offset]
        offset += 1
        row = bytearray(raw[offset : offset + stride])
        offset += stride

        if ftype == 0:
            pass
        elif ftype == 1:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + left) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev[i]
                row[i] = (row[i] + ((left + up) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG filter type: {ftype}")

        rows.append(row)
        prev = row
    return rows


def decode_cgbi_png(raw: bytes) -> bytes:
    """Convert an Apple CgBI PNG to a standard RGBA/RGB PNG.

    Returns the input unchanged if it does not contain a CgBI chunk.
    """
    if not raw.startswith(PNG_SIGNATURE):
        raise ValueError("Not a PNG image")

    offset = len(PNG_SIGNATURE)
    has_cgbi = False
    ihdr_data: bytes | None = None
    idat_parts: list[bytes] = []

    while offset < len(raw):
        if offset + 8 > len(raw):
            raise ValueError("Truncated PNG chunk header")
        length, ctype = struct.unpack(">I4s", raw[offset : offset + 8])
        offset += 8
        if offset + length + 4 > len(raw):
            raise ValueError(f"Truncated PNG chunk payload: {ctype!r}")
        cdata = raw[offset : offset + length]
        offset += length + 4  # skip CRC

        if ctype == b"CgBI":
            has_cgbi = True
        elif ctype == b"iDOT":
            continue
        elif ctype == b"IHDR":
            ihdr_data = cdata
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break

    if not has_cgbi:
        return raw
    if ihdr_data is None or not idat_parts:
        raise ValueError("CgBI PNG missing IHDR or IDAT chunk")

    width, height, bit_depth, color_type, compression, filter_method, interlace = (
        struct.unpack(">IIBBBBB", ihdr_data)
    )
    if bit_depth != 8 or compression != 0 or filter_method != 0 or interlace != 0:
        raise ValueError(
            "Unsupported CgBI PNG format: "
            f"bit_depth={bit_depth}, compression={compression}, "
            f"filter={filter_method}, interlace={interlace}"
        )
    if color_type == 6:
        bpp = 4
    elif color_type == 2:
        bpp = 3
    else:
        raise ValueError(f"Unsupported CgBI PNG color_type: {color_type}")

    inflated = zlib.decompress(b"".join(idat_parts), -15)
    rows = _unfilter_scanlines(inflated, width, height, bpp)

    out_buf = bytearray()
    for row in rows:
        out_buf.append(0)  # standard filter byte 0 (None)
        if bpp == 4:
            for i in range(0, len(row), 4):
                b, g, r, a = row[i], row[i + 1], row[i + 2], row[i + 3]
                if a == 0:
                    r = g = b = 0
                elif a < 255:
                    r = min(255, round(r * 255 / a))
                    g = min(255, round(g * 255 / a))
                    b = min(255, round(b * 255 / a))
                out_buf.extend((r, g, b, a))
        else:
            for i in range(0, len(row), 3):
                b, g, r = row[i], row[i + 1], row[i + 2]
                out_buf.extend((r, g, b))

    repacked_idat = zlib.compress(bytes(out_buf), 9)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr_data)
        + _png_chunk(b"IDAT", repacked_idat)
        + _png_chunk(b"IEND", b"")
    )


def _blend(dst: tuple[float, float, float, float], src: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    sr, sg, sb, sa = src
    dr, dg, db, da = dst
    oa = sa + da * (1.0 - sa)
    if oa <= 1e-6:
        return (0.0, 0.0, 0.0, 0.0)
    return (
        (sr * sa + dr * da * (1.0 - sa)) / oa,
        (sg * sa + dg * da * (1.0 - sa)) / oa,
        (sb * sa + db * da * (1.0 - sa)) / oa,
        oa,
    )


def generate_default_source_icon(dest: pathlib.Path, size: int = 256) -> None:
    """Create a clean 256x256 watermelon-themed PNG icon using only stdlib."""
    if dest.exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)

    half = size / 2.0
    corner_r = size * 0.22
    half_box = half - corner_r
    cx, cy = size * 0.5, size * 0.36
    outer_r = size * 0.34
    pith_r = size * 0.295
    flesh_r = size * 0.268

    seeds = [
        (cx - size * 0.11, cy + size * 0.10, -0.45),
        (cx - size * 0.04, cy + size * 0.16, -0.15),
        (cx + size * 0.04, cy + size * 0.16, 0.15),
        (cx + size * 0.11, cy + size * 0.10, 0.45),
        (cx, cy + size * 0.09, 0.0),
    ]

    raw_rows = bytearray()
    for y in range(size):
        raw_rows.append(0)
        py = y + 0.5
        t = py / size
        # Soft deep emerald gradient background
        bg_r = 16 + 24 * t
        bg_g = 72 + 56 * (1.0 - t * 0.5)
        bg_b = 52 + 28 * (1.0 - t)

        for x in range(size):
            px = x + 0.5
            dx_box = max(abs(px - half) - half_box, 0.0)
            dy_box = max(abs(py - half) - half_box, 0.0)
            sdf_bg = math.hypot(dx_box, dy_box) - corner_r
            bg_a = max(0.0, min(1.0, 0.5 - sdf_bg))
            if bg_a <= 0.0:
                raw_rows.extend((0, 0, 0, 0))
                continue

            col = (bg_r, bg_g, bg_b, bg_a)

            # Subtle warm highlight glow in top-left
            glow_d = math.hypot(px - size * 0.3, py - size * 0.25) / (size * 0.65)
            if glow_d < 1.0:
                col = _blend(col, (120.0, 235.0, 175.0, (1.0 - glow_d) ** 2 * 0.22))

            # Watermelon half-circle wedge (flat top edge with slight tilt)
            dx = px - cx
            dy = py - cy
            dist = math.hypot(dx, dy)
            top_cut = -dy  # positive above center

            # Outer green rind
            sdf_rind = max(dist - outer_r, top_cut)
            a_rind = max(0.0, min(1.0, 0.5 - sdf_rind))
            if a_rind > 0.0:
                col = _blend(col, (46.0, 204.0, 113.0, a_rind))

            # Light pith ring
            sdf_pith = max(dist - pith_r, top_cut)
            a_pith = max(0.0, min(1.0, 0.5 - sdf_pith))
            if a_pith > 0.0:
                col = _blend(col, (236.0, 248.0, 232.0, a_pith))

            # Bright red watermelon flesh
            sdf_flesh = max(dist - flesh_r, top_cut)
            a_flesh = max(0.0, min(1.0, 0.5 - sdf_flesh))
            if a_flesh > 0.0:
                shade = max(0.0, min(1.0, dist / flesh_r))
                fr = 246.0 - 18.0 * shade
                fg = 76.0 - 18.0 * shade
                fb = 88.0 - 12.0 * shade
                col = _blend(col, (fr, fg, fb, a_flesh))

            # Dark teardrop seeds
            for sx, sy, ang in seeds:
                ca = math.cos(-ang)
                sa = math.sin(-ang)
                rx = (px - sx) * ca - (py - sy) * sa
                ry = (px - sx) * sa + (py - sy) * ca
                # Elliptical seed shape
                sd = math.hypot(rx / (size * 0.015), ry / (size * 0.025)) - 1.0
                a_seed = max(0.0, min(1.0, 0.5 - sd * size * 0.018))
                if a_seed > 0.0 and a_flesh > 0.0:
                    col = _blend(col, (34.0, 32.0, 36.0, a_seed * a_flesh))

            r, g, b, a = col
            raw_rows.extend((
                int(max(0, min(255, round(r)))),
                int(max(0, min(255, round(g)))),
                int(max(0, min(255, round(b)))),
                int(max(0, min(255, round(a * 255)))),
            ))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png_bytes = (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw_rows), 9))
        + _png_chunk(b"IEND", b"")
    )
    dest.write_bytes(png_bytes)


def build_github_headers() -> dict[str, str]:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def http_get_json(url: str, headers: dict[str, str], timeout: int = 30, retries: int = 2) -> Any:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
    assert last_exc is not None
    raise last_exc


def fetch_repo_info(repo: str, headers: dict[str, str]) -> dict[str, Any]:
    return http_get_json(f"https://api.github.com/repos/{repo}", headers)


def fetch_repo_releases(repo: str, headers: dict[str, str], max_pages: int = 2) -> list[dict[str, Any]]:
    all_releases: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        url = f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}"
        batch = http_get_json(url, headers)
        if not isinstance(batch, list) or not batch:
            break
        all_releases.extend(batch)
        if len(batch) < 100:
            break
    return all_releases


def _pick_icon_member(zf: zipfile.ZipFile, app_dir: str, plist_data: dict[str, Any]) -> str | None:
    prefix = f"{app_dir}/"
    root_pngs = [
        info
        for info in zf.infolist()
        if info.filename.startswith(prefix)
        and "/" not in info.filename[len(prefix) :]
        and info.filename.lower().endswith(".png")
    ]
    if not root_pngs:
        return None

    primary_prefixes: list[str] = []
    for key in ("CFBundleIcons", "CFBundleIcons~ipad"):
        icons_dict = plist_data.get(key)
        if not isinstance(icons_dict, dict):
            continue
        primary = icons_dict.get("CFBundlePrimaryIcon")
        if not isinstance(primary, dict):
            continue
        files = primary.get("CFBundleIconFiles")
        if isinstance(files, list):
            for name in files:
                if isinstance(name, str) and name:
                    primary_prefixes.append(name.lower())

    def score(info: zipfile.ZipInfo) -> tuple[int, int, int]:
        basename = info.filename[len(prefix) :].lower()
        matches_primary = 1 if any(basename.startswith(p) for p in primary_prefixes) else 0
        has_icon_word = 1 if "icon" in basename else 0
        if "@3x" in basename:
            scale_rank = 3
        elif "@2x" in basename:
            scale_rank = 2
        else:
            scale_rank = 1
        if matches_primary:
            return (3, scale_rank, info.file_size)
        if has_icon_word:
            return (2, scale_rank, info.file_size)
        return (0, 0, info.file_size)

    candidates = [info for info in root_pngs if score(info)[0] > 0]
    if not candidates:
        return None
    best = max(candidates, key=score)
    return best.filename


def _parse_ipa_zip(zf: zipfile.ZipFile) -> dict[str, Any]:
    plist_candidates = [
        name
        for name in zf.namelist()
        if name.startswith("Payload/")
        and name.endswith(".app/Info.plist")
        and name.count("/") == 2
    ]
    if not plist_candidates:
        raise ValueError("No Payload/*.app/Info.plist found inside IPA")

    plist_path = sorted(plist_candidates)[0]
    app_dir = plist_path.rsplit("/", 1)[0]
    plist_data = plistlib.loads(zf.read(plist_path))

    bundle_id = str(plist_data.get("CFBundleIdentifier") or "").strip()
    app_name = str(
        plist_data.get("CFBundleDisplayName")
        or plist_data.get("CFBundleName")
        or ""
    ).strip()
    short_version = str(plist_data.get("CFBundleShortVersionString") or "").strip()
    build_version = str(plist_data.get("CFBundleVersion") or "").strip()
    min_os_version = str(plist_data.get("MinimumOSVersion") or "").strip()

    icon_bytes: bytes | None = None
    icon_member = _pick_icon_member(zf, app_dir, plist_data)
    if icon_member:
        try:
            decoded = decode_cgbi_png(zf.read(icon_member))
            if decoded.startswith(PNG_SIGNATURE) and b"CgBI" not in decoded[:64]:
                icon_bytes = decoded
        except Exception as exc:
            print(f"[warn] Failed to decode icon {icon_member}: {exc}", file=sys.stderr)

    return {
        "bundle_id": bundle_id,
        "app_name": app_name,
        "short_version": short_version,
        "build_version": build_version,
        "min_os_version": min_os_version,
        "icon_bytes": icon_bytes,
    }


def inspect_ipa_metadata(
    download_url: str,
    headers: dict[str, str] | None = None,
    stats: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Read Info.plist and app icon from a remote IPA using HTTP Range when possible."""
    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers and headers.get("User-Agent"):
        req_headers["User-Agent"] = headers["User-Agent"]

    final_url = download_url
    size = 0
    accept_ranges = ""
    try:
        head_req = urllib.request.Request(download_url, headers=req_headers, method="HEAD")
        with urllib.request.urlopen(head_req, timeout=30) as resp:
            final_url = resp.geturl()
            size = int(resp.headers.get("Content-Length") or 0)
            accept_ranges = (resp.headers.get("Accept-Ranges") or "").lower()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        pass

    if size > 0 and accept_ranges == "bytes":
        try:
            hf = HTTPRangeFile(final_url, size, headers=req_headers)
            with zipfile.ZipFile(io.BufferedReader(hf, buffer_size=65536)) as zf:
                meta = _parse_ipa_zip(zf)
            if stats is not None:
                stats["range_bytes"] = stats.get("range_bytes", 0) + hf.bytes_fetched
                stats["range_reqs"] = stats.get("range_reqs", 0) + hf.reqs
            return meta
        except (RangeNotSupportedError, zipfile.BadZipFile, OSError, urllib.error.URLError) as exc:
            print(f"[warn] HTTP Range failed, falling back to temp download: {exc}", file=sys.stderr)

    with tempfile.TemporaryDirectory(prefix="esign_ipa_") as tmpdir:
        tmp_path = pathlib.Path(tmpdir) / "app.ipa"
        req = urllib.request.Request(final_url, headers=req_headers)
        with urllib.request.urlopen(req, timeout=180) as resp, tmp_path.open("wb") as fh:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
        if stats is not None:
            stats["fallback_downloads"] = stats.get("fallback_downloads", 0) + 1
        with zipfile.ZipFile(tmp_path) as zf:
            return _parse_ipa_zip(zf)


def parse_github_full_name(remote_url: str) -> str:
    """Extract owner/repo from a GitHub HTTPS or SSH URL."""
    url = remote_url.strip()
    if not url:
        return ""
    patterns = [
        r"^https?://github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$",
        r"^git@github\.com:([^/\s]+)/([^/\s]+?)(?:\.git)?/?$",
        r"^ssh://git@github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$",
    ]
    for pat in patterns:
        match = re.match(pat, url, re.IGNORECASE)
        if match:
            return f"{match.group(1)}/{match.group(2)}"
    return ""


def github_repo_to_pages_url(full_name: str) -> str:
    owner, repo = full_name.split("/", 1)
    if repo.lower() == f"{owner.lower()}.github.io":
        return f"https://{owner}.github.io"
    return f"https://{owner}.github.io/{repo}"


def resolve_base_url(
    cli_base_url: str,
    config_base_url: str,
    repo_root: pathlib.Path,
) -> tuple[str, str]:
    """Return (pages_base_url, repo_web_url)."""
    detected_repo = ""
    env_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if "/" in env_repo and env_repo.count("/") == 1:
        detected_repo = env_repo
    else:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            if proc.returncode == 0:
                detected_repo = parse_github_full_name(proc.stdout)
        except (OSError, subprocess.SubprocessError):
            detected_repo = ""

    repo_web_url = f"https://github.com/{detected_repo}" if detected_repo else ""

    if cli_base_url.strip():
        return cli_base_url.strip().rstrip("/"), repo_web_url
    if config_base_url.strip():
        return config_base_url.strip().rstrip("/"), repo_web_url
    if detected_repo:
        return github_repo_to_pages_url(detected_repo), repo_web_url
    return "", repo_web_url


def apply_download_mirror(url: str, mirror: str) -> str:
    mirror = mirror.strip()
    if not mirror:
        return url
    if "{url}" in mirror:
        return mirror.replace("{url}", url)
    return f"{mirror.rstrip('/')}/{url.lstrip('/')}"


def select_matching_releases(
    releases: list[dict[str, Any]],
    app_cfg: dict[str, Any],
    max_versions: int = DEFAULT_MAX_VERSIONS,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    include_prerelease = bool(app_cfg.get("include_prerelease", False))
    tag_regex = str(app_cfg.get("tag_regex") or "").strip()
    asset_regex = str(app_cfg.get("asset_regex") or r"(?i)\.ipa$").strip()

    tag_pat = re.compile(tag_regex) if tag_regex else None
    asset_pat = re.compile(asset_regex)

    matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for release in releases:
        if not isinstance(release, dict):
            continue
        if release.get("draft"):
            continue
        if release.get("prerelease") and not include_prerelease:
            continue
        tag = str(release.get("tag_name") or "")
        if tag_pat and not tag_pat.search(tag):
            continue

        assets = [
            a
            for a in (release.get("assets") or [])
            if isinstance(a, dict)
            and asset_pat.search(str(a.get("name") or ""))
            and str(a.get("browser_download_url") or "")
        ]
        if not assets:
            continue
        assets.sort(key=lambda a: str(a.get("name") or ""))
        matched.append((release, assets[0]))

    matched.sort(
        key=lambda pair: str(
            pair[0].get("published_at") or pair[0].get("created_at") or ""
        ),
        reverse=True,
    )
    if max_versions > 0:
        return matched[:max_versions]
    return matched


def _clean_tag_version(tag: str) -> str:
    m = re.search(r"(\d+(?:\.\d+)+(?:[-._][0-9A-Za-z]+)*)", tag)
    if m:
        return m.group(1)
    return tag.lstrip("vV")


def format_versions(items: list[dict[str, Any]], strategy: str = "auto") -> None:
    """Populate item['version'] in place according to the chosen version strategy."""
    strategy = (strategy or "auto").strip().lower()
    if strategy not in ("auto", "plist", "plist_with_build", "tag"):
        raise ValueError(f"Unsupported version_strategy: {strategy}")

    short_counts: dict[str, int] = {}
    if strategy == "auto":
        for item in items:
            sv = str(item.get("short_version") or "").strip()
            if sv:
                short_counts[sv] = short_counts.get(sv, 0) + 1

    for item in items:
        short_v = str(item.get("short_version") or "").strip()
        build_v = str(item.get("build_version") or "").strip()
        tag_v = _clean_tag_version(str(item.get("tag_name") or ""))

        if strategy == "tag":
            item["version"] = tag_v or short_v or build_v
        elif strategy == "plist":
            item["version"] = short_v or tag_v or build_v
        elif strategy == "plist_with_build":
            if short_v and build_v and build_v != short_v:
                item["version"] = f"{short_v}.{build_v}"
            else:
                item["version"] = short_v or build_v or tag_v
        else:  # auto
            if short_v and short_counts.get(short_v, 0) > 1 and build_v and build_v != short_v:
                item["version"] = f"{short_v}.{build_v}"
            else:
                item["version"] = short_v or tag_v or build_v


def truncate_changelog(body: str | None, max_chars: int = DEFAULT_MAX_CHANGELOG_CHARS) -> str:
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text or max_chars <= 0 or len(text) <= max_chars:
        return text
    cutoff = text.rfind("\n", 0, max_chars)
    if cutoff < max_chars // 2:
        cutoff = text.rfind(" ", 0, max_chars)
    if cutoff < max_chars // 2:
        cutoff = max_chars
    return text[:cutoff].rstrip() + CHANGELOG_TRUNCATE_SUFFIX


def _sanitize_icon_stem(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("._")
    return cleaned or "app-icon"


def _load_json_file(path: pathlib.Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json_file(path: pathlib.Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _join_asset_url(pages_base_url: str, rel_path: str) -> str:
    rel = rel_path.lstrip("/")
    if pages_base_url:
        return f"{pages_base_url.rstrip('/')}/{rel}"
    return rel


def build_source(
    config_path: pathlib.Path,
    docs_dir: pathlib.Path,
    base_url: str = "",
    strict: bool = False,
) -> dict[str, Any]:
    config = _load_json_file(config_path, {})
    src_cfg = config.get("source") or {}
    apps_cfg = config.get("apps") or []

    repo_root = config_path.resolve().parent.parent
    pages_base_url, repo_web_url = resolve_base_url(
        base_url, str(src_cfg.get("base_url") or ""), repo_root
    )
    mirror = str(src_cfg.get("download_mirror") or "")
    default_max_versions = int(src_cfg.get("max_versions_per_app") or DEFAULT_MAX_VERSIONS)
    default_max_changelog = int(
        src_cfg.get("max_changelog_chars") or DEFAULT_MAX_CHANGELOG_CHARS
    )

    icons_dir = docs_dir / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    source_icon_path = icons_dir / "source-icon.png"
    generate_default_source_icon(source_icon_path)

    cache_path = docs_dir / "cache.json"
    source_path = docs_dir / "source.json"
    cache: dict[str, Any] = _load_json_file(cache_path, {})
    previous_source: dict[str, Any] = _load_json_file(source_path, {})
    prev_apps_by_key: dict[str, dict[str, Any]] = {}
    for prev_app in previous_source.get("apps") or []:
        if not isinstance(prev_app, dict):
            continue
        for key in (
            str(prev_app.get("bundleIdentifier") or ""),
            str(prev_app.get("developerName") or ""),
            str(prev_app.get("name") or ""),
        ):
            if key:
                prev_apps_by_key[key.lower()] = prev_app

    headers = build_github_headers()
    stats = {"cache_hits": 0, "ipa_parsed": 0, "range_bytes": 0, "range_reqs": 0, "fallback_downloads": 0}
    apps_output: list[dict[str, Any]] = []
    new_cache: dict[str, Any] = dict(cache)

    for app_cfg in apps_cfg:
        if not isinstance(app_cfg, dict) or not app_cfg.get("enabled", True):
            continue
        repo = str(app_cfg.get("repo") or "").strip()
        if not repo or "/" not in repo:
            continue

        max_versions = int(app_cfg.get("max_versions") or default_max_versions)
        max_changelog = int(app_cfg.get("max_changelog_chars") or default_max_changelog)
        strategy = str(app_cfg.get("version_strategy") or "auto")

        try:
            repo_info = fetch_repo_info(repo, headers)
            releases = fetch_repo_releases(repo, headers)
            pairs = select_matching_releases(releases, app_cfg, max_versions=max_versions)
            if not pairs:
                raise RuntimeError(f"No matching IPA releases found for {repo}")

            parsed_items: list[dict[str, Any]] = []
            resolved_icon_rel = ""

            for release, asset in pairs:
                asset_id = str(asset.get("id") or "")
                updated_at = str(asset.get("updated_at") or "")
                raw_download_url = str(asset.get("browser_download_url") or "")
                cached = new_cache.get(asset_id) if asset_id else None

                cache_valid = (
                    isinstance(cached, dict)
                    and cached.get("updated_at") == updated_at
                    and cached.get("bundle_id")
                    and (
                        not cached.get("icon_file")
                        or (docs_dir / str(cached["icon_file"])).exists()
                    )
                )

                if cache_valid:
                    assert isinstance(cached, dict)
                    meta = {
                        "bundle_id": str(cached.get("bundle_id") or ""),
                        "app_name": str(cached.get("app_name") or ""),
                        "short_version": str(cached.get("short_version") or ""),
                        "build_version": str(cached.get("build_version") or ""),
                        "min_os_version": str(cached.get("min_os_version") or ""),
                        "icon_file": str(cached.get("icon_file") or ""),
                    }
                    stats["cache_hits"] += 1
                else:
                    raw_meta = inspect_ipa_metadata(raw_download_url, headers=headers, stats=stats)
                    icon_file = ""
                    icon_bytes = raw_meta.get("icon_bytes")
                    if icon_bytes and not resolved_icon_rel:
                        stem = _sanitize_icon_stem(raw_meta.get("bundle_id") or repo)
                        icon_rel = f"icons/{stem}.png"
                        (docs_dir / icon_rel).write_bytes(icon_bytes)
                        icon_file = icon_rel
                    elif icon_bytes:
                        icon_file = resolved_icon_rel

                    meta = {
                        "bundle_id": str(raw_meta.get("bundle_id") or ""),
                        "app_name": str(raw_meta.get("app_name") or ""),
                        "short_version": str(raw_meta.get("short_version") or ""),
                        "build_version": str(raw_meta.get("build_version") or ""),
                        "min_os_version": str(raw_meta.get("min_os_version") or ""),
                        "icon_file": icon_file,
                    }
                    if asset_id:
                        new_cache[asset_id] = {
                            "repo": repo,
                            "asset_name": str(asset.get("name") or ""),
                            "updated_at": updated_at,
                            **meta,
                        }
                    stats["ipa_parsed"] += 1

                if not resolved_icon_rel and meta["icon_file"]:
                    resolved_icon_rel = meta["icon_file"]

                published_at = str(release.get("published_at") or release.get("created_at") or "")
                parsed_items.append(
                    {
                        "tag_name": str(release.get("tag_name") or ""),
                        "release_name": str(release.get("name") or ""),
                        "date": published_at,
                        "changelog": truncate_changelog(release.get("body"), max_changelog),
                        "download_url": apply_download_mirror(raw_download_url, mirror),
                        "size": int(asset.get("size") or 0),
                        "bundle_id": meta["bundle_id"],
                        "app_name": meta["app_name"],
                        "short_version": meta["short_version"],
                        "build_version": meta["build_version"],
                        "min_os_version": meta["min_os_version"],
                    }
                )

            format_versions(parsed_items, strategy=strategy)
            latest = parsed_items[0]

            bundle_id = str(
                app_cfg.get("bundle_id")
                or latest["bundle_id"]
                or f"com.github.{_sanitize_icon_stem(repo.replace('/', '.'))}"
            )
            app_name = str(
                app_cfg.get("name")
                or latest["app_name"]
                or repo.split("/", 1)[1]
            )
            developer_name = str(
                app_cfg.get("developer_name")
                or (repo_info.get("owner") or {}).get("login")
                or repo.split("/", 1)[0]
            )
            subtitle = str(
                app_cfg.get("subtitle")
                or repo_info.get("description")
                or ""
            )
            description = str(
                app_cfg.get("description")
                or repo_info.get("description")
                or subtitle
                or f"跟踪自 GitHub 仓库 {repo}"
            )
            tint_color = str(app_cfg.get("tint_color") or src_cfg.get("tint_color") or "#007AFF")

            if resolved_icon_rel and (docs_dir / resolved_icon_rel).exists():
                icon_url = _join_asset_url(pages_base_url, resolved_icon_rel)
            elif str(app_cfg.get("icon_url") or "").strip():
                icon_url = str(app_cfg["icon_url"]).strip()
            else:
                icon_url = str((repo_info.get("owner") or {}).get("avatar_url") or "")

            versions_list: list[dict[str, Any]] = []
            for item in parsed_items:
                v_entry: dict[str, Any] = {
                    "version": item["version"],
                    "date": item["date"],
                    "localizedDescription": item["changelog"],
                    "downloadURL": item["download_url"],
                    "size": item["size"],
                }
                if item["build_version"]:
                    v_entry["buildVersion"] = item["build_version"]
                if item["min_os_version"]:
                    v_entry["minOSVersion"] = item["min_os_version"]
                versions_list.append(v_entry)

            app_entry: dict[str, Any] = {
                "name": app_name,
                "bundleIdentifier": bundle_id,
                "developerName": developer_name,
                "subtitle": subtitle,
                "localizedDescription": description,
                "iconURL": icon_url,
                "tintColor": tint_color,
                "version": latest["version"],
                "versionDate": latest["date"],
                "versionDescription": latest["changelog"],
                "downloadURL": latest["download_url"],
                "size": latest["size"],
                "versions": versions_list,
            }
            apps_output.append(app_entry)
            print(
                f"[ok] {repo} -> {app_name} ({bundle_id}) v{latest['version']} "
                f"[{len(versions_list)} versions]"
            )
        except Exception as exc:
            print(f"[error] Failed to sync {repo}: {exc}", file=sys.stderr)
            if strict:
                raise
            fallback = (
                prev_apps_by_key.get(str(app_cfg.get("bundle_id") or "").lower())
                or prev_apps_by_key.get(str(app_cfg.get("developer_name") or "").lower())
                or prev_apps_by_key.get(str(app_cfg.get("name") or "").lower())
                or prev_apps_by_key.get(repo.split("/", 1)[1].lower())
            )
            if fallback:
                print(f"[warn] Keeping previous entry for {repo}", file=sys.stderr)
                apps_output.append(fallback)

    source_doc: dict[str, Any] = {
        "name": str(src_cfg.get("name") or "西瓜软件源"),
        "identifier": str(src_cfg.get("identifier") or "com.xigua.esign.source"),
        "subtitle": str(src_cfg.get("subtitle") or ""),
        "description": str(src_cfg.get("description") or ""),
        "iconURL": _join_asset_url(pages_base_url, "icons/source-icon.png"),
        "tintColor": str(src_cfg.get("tint_color") or "#2ECC71"),
        "apps": apps_output,
        "news": [],
    }
    website = str(src_cfg.get("website") or repo_web_url or "").strip()
    if website:
        source_doc["website"] = website
    if pages_base_url:
        source_doc["sourceURL"] = f"{pages_base_url}/source.json"

    _write_json_file(source_path, source_doc)
    _write_json_file(cache_path, new_cache)

    print(
        f"[summary] apps={len(apps_output)} cache_hits={stats['cache_hits']} "
        f"ipa_parsed={stats['ipa_parsed']} range_reqs={stats['range_reqs']} "
        f"range_bytes={stats['range_bytes']} fallback_downloads={stats['fallback_downloads']}"
    )
    return source_doc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate ESign/AltStore JSON source.")
    parser.add_argument(
        "--config",
        default="config/apps.json",
        help="Path to apps config JSON (default: config/apps.json)",
    )
    parser.add_argument(
        "--docs-dir",
        default="docs",
        help="Output docs directory for GitHub Pages (default: docs)",
    )
    parser.add_argument(
        "--base-url",
        default="",
        help="Override GitHub Pages base URL (e.g. https://user.github.io/repo)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail immediately if any configured repository cannot be synced",
    )
    args = parser.parse_args(argv)

    build_source(
        config_path=pathlib.Path(args.config),
        docs_dir=pathlib.Path(args.docs_dir),
        base_url=args.base_url,
        strict=args.strict,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

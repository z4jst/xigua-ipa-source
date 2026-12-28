#!/usr/bin/env python3
"""Offline unit tests for generate_source.py."""

from __future__ import annotations

import pathlib
import struct
import sys
import unittest
import zlib
from unittest import mock

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import generate_source as gs  # noqa: E402


def _make_cgbi_png(width: int, height: int, rgba_pixels: list[tuple[int, int, int, int]]) -> bytes:
    """Build a synthetic Apple CgBI PNG exercising all 5 PNG filter types."""
    assert len(rgba_pixels) == width * height

    # Convert RGBA to premultiplied BGRA rows
    bgra_rows: list[bytearray] = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            r, g, b, a = rgba_pixels[y * width + x]
            pr = round(r * a / 255)
            pg = round(g * a / 255)
            pb = round(b * a / 255)
            row.extend((pb, pg, pr, a))
        bgra_rows.append(row)

    bpp = 4
    stride = width * bpp
    filtered = bytearray()
    prev = bytearray(stride)
    for y, row in enumerate(bgra_rows):
        ftype = y % 5  # exercise 0=None, 1=Sub, 2=Up, 3=Average, 4=Paeth
        filtered.append(ftype)
        for i in range(stride):
            left = row[i - bpp] if i >= bpp else 0
            up = prev[i]
            up_left = prev[i - bpp] if i >= bpp else 0
            if ftype == 0:
                val = row[i]
            elif ftype == 1:
                val = (row[i] - left) & 0xFF
            elif ftype == 2:
                val = (row[i] - up) & 0xFF
            elif ftype == 3:
                val = (row[i] - ((left + up) >> 1)) & 0xFF
            else:
                val = (row[i] - gs._paeth_predictor(left, up, up_left)) & 0xFF
            filtered.append(val)
        prev = row

    # Raw deflate stream (wbits=-15) as used by CgBI PNGs
    comp = zlib.compressobj(level=9, wbits=-15)
    raw_deflate = comp.compress(bytes(filtered)) + comp.flush()

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        gs.PNG_SIGNATURE
        + gs._png_chunk(b"CgBI", b"\x50\x00\x20\x06")
        + gs._png_chunk(b"IHDR", ihdr)
        + gs._png_chunk(b"iDOT", b"\x00" * 28)
        + gs._png_chunk(b"IDAT", raw_deflate)
        + gs._png_chunk(b"IEND", b"")
    )


def _parse_standard_png_rgba(png_bytes: bytes) -> tuple[list[bytes], list[tuple[int, int, int, int]]]:
    assert png_bytes.startswith(gs.PNG_SIGNATURE)
    offset = len(gs.PNG_SIGNATURE)
    chunk_types: list[bytes] = []
    ihdr = None
    idat = bytearray()
    while offset < len(png_bytes):
        length, ctype = struct.unpack(">I4s", png_bytes[offset : offset + 8])
        cdata = png_bytes[offset + 8 : offset + 8 + length]
        crc_got = struct.unpack(">I", png_bytes[offset + 8 + length : offset + 12 + length])[0]
        crc_exp = zlib.crc32(ctype + cdata) & 0xFFFFFFFF
        assert crc_got == crc_exp, f"CRC mismatch for {ctype!r}"
        chunk_types.append(ctype)
        if ctype == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", cdata)
        elif ctype == b"IDAT":
            idat.extend(cdata)
        offset += 12 + length

    assert ihdr is not None
    width, height, bit_depth, color_type, *_ = ihdr
    assert bit_depth == 8 and color_type == 6
    raw = zlib.decompress(bytes(idat))  # standard zlib stream
    rows = gs._unfilter_scanlines(raw, width, height, 4)
    pixels: list[tuple[int, int, int, int]] = []
    for row in rows:
        for i in range(0, len(row), 4):
            pixels.append((row[i], row[i + 1], row[i + 2], row[i + 3]))
    return chunk_types, pixels


class GenerateSourceTests(unittest.TestCase):
    def test_decode_cgbi_png_all_filters_and_alpha(self) -> None:
        width, height = 4, 5
        pixels = [
            # row 0 (filter 0): opaque + transparent + semi-transparent
            (255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 128), (123, 45, 67, 0),
            # row 1 (filter 1)
            (10, 200, 150, 255), (200, 100, 50, 200), (255, 255, 255, 255), (40, 80, 120, 64),
            # row 2 (filter 2)
            (15, 25, 35, 255), (240, 120, 60, 255), (80, 160, 240, 180), (0, 0, 0, 0),
            # row 3 (filter 3)
            (90, 10, 200, 255), (200, 200, 10, 150), (30, 180, 90, 255), (255, 0, 255, 255),
            # row 4 (filter 4)
            (60, 120, 180, 255), (250, 50, 100, 220), (12, 34, 56, 255), (220, 220, 220, 128),
        ]
        cgbi = _make_cgbi_png(width, height, pixels)
        decoded = gs.decode_cgbi_png(cgbi)

        chunks, got_pixels = _parse_standard_png_rgba(decoded)
        self.assertNotIn(b"CgBI", chunks)
        self.assertNotIn(b"iDOT", chunks)
        self.assertEqual(chunks, [b"IHDR", b"IDAT", b"IEND"])

        for exp, got in zip(pixels, got_pixels):
            if exp[3] == 0:
                self.assertEqual(got, (0, 0, 0, 0))
            elif exp[3] == 255:
                self.assertEqual(got, exp)
            else:
                # Allow +-2 rounding tolerance from premultiply -> unpremultiply
                self.assertEqual(got[3], exp[3])
                for c_exp, c_got in zip(exp[:3], got[:3]):
                    self.assertLessEqual(abs(c_exp - c_got), 2)

    def test_decode_cgbi_png_passthrough_for_standard_png(self) -> None:
        ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
        std = (
            gs.PNG_SIGNATURE
            + gs._png_chunk(b"IHDR", ihdr)
            + gs._png_chunk(b"IDAT", zlib.compress(b"\x00\x11\x22\x33\xff"))
            + gs._png_chunk(b"IEND", b"")
        )
        self.assertEqual(gs.decode_cgbi_png(std), std)

    def test_select_matching_releases_filters_and_sorts_by_published_at(self) -> None:
        releases = [
            {
                "tag_name": "0-beta-build51",
                "prerelease": True,
                "draft": False,
                "published_at": "2026-12-25T00:00:00Z",
                "assets": [
                    {"name": "app.apk", "browser_download_url": "https://example/app.apk"}
                ],
            },
            {
                "tag_name": "ios-v1.17-beta-build16",
                "prerelease": True,
                "draft": False,
                "published_at": "2026-12-13T15:41:59Z",
                "assets": [
                    {"name": "Minis-1.17-16-basic-jit.ipa", "browser_download_url": "https://example/basic16.ipa"},
                    {"name": "Minis-1.17-16-full-jit.ipa", "browser_download_url": "https://example/full16.ipa"},
                ],
            },
            {
                "tag_name": "ios-v1.17-beta-build99",
                "prerelease": True,
                "draft": True,
                "published_at": "2026-12-28T00:00:00Z",
                "assets": [
                    {"name": "Minis-1.17-99-full-jit.ipa", "browser_download_url": "https://example/full99.ipa"},
                ],
            },
            {
                "tag_name": "ios-v1.17-beta-build30",
                "prerelease": True,
                "draft": False,
                "published_at": "2026-12-24T16:53:41Z",
                "assets": [
                    {"name": "Minis-1.17-30-basic-jit.ipa", "browser_download_url": "https://example/basic30.ipa"},
                    {"name": "Minis-1.17-30-full-jit.ipa", "browser_download_url": "https://example/full30.ipa"},
                    {"name": "Minis-1.17-30-trollstore-jit.ipa", "browser_download_url": "https://example/ts30.ipa"},
                ],
            },
            {
                "tag_name": "ios-v1.15-stable",
                "prerelease": False,
                "draft": False,
                "published_at": "2026-11-01T00:00:00Z",
                "assets": [
                    {"name": "Minis-1.15-10-full.ipa", "browser_download_url": "https://example/full15.ipa"},
                ],
            },
        ]
        cfg = {
            "include_prerelease": True,
            "tag_regex": "^ios-",
            "asset_regex": r"(?i)-full(-jit)?\.ipa$",
        }
        matched = gs.select_matching_releases(releases, cfg, max_versions=5)
        self.assertEqual(
            [(r["tag_name"], a["name"]) for r, a in matched],
            [
                ("ios-v1.17-beta-build30", "Minis-1.17-30-full-jit.ipa"),
                ("ios-v1.17-beta-build16", "Minis-1.17-16-full-jit.ipa"),
                ("ios-v1.15-stable", "Minis-1.15-10-full.ipa"),
            ],
        )

        # When include_prerelease is False, only stable release remains
        cfg_stable = dict(cfg, include_prerelease=False)
        matched_stable = gs.select_matching_releases(releases, cfg_stable, max_versions=5)
        self.assertEqual([r["tag_name"] for r, _ in matched_stable], ["ios-v1.15-stable"])

    def test_format_versions_auto_disambiguates_duplicate_short_versions(self) -> None:
        dup_items = [
            {"short_version": "1.17", "build_version": "30", "tag_name": "ios-v1.17-beta-build30"},
            {"short_version": "1.17", "build_version": "16", "tag_name": "ios-v1.17-beta-build16"},
            {"short_version": "1.16", "build_version": "10", "tag_name": "ios-v1.16"},
        ]
        gs.format_versions(dup_items, strategy="auto")
        self.assertEqual([i["version"] for i in dup_items], ["1.17.30", "1.17.16", "1.16"])

        unique_items = [
            {"short_version": "1.17", "build_version": "30", "tag_name": "ios-v1.17-beta-build30"},
            {"short_version": "1.16", "build_version": "16", "tag_name": "ios-v1.16"},
        ]
        gs.format_versions(unique_items, strategy="auto")
        self.assertEqual([i["version"] for i in unique_items], ["1.17", "1.16"])

        plist_build_items = [
            {"short_version": "1.17", "build_version": "30", "tag_name": "ios-v1.17-beta-build30"},
        ]
        gs.format_versions(plist_build_items, strategy="plist_with_build")
        self.assertEqual(plist_build_items[0]["version"], "1.17.30")

    def test_resolve_base_url_priority_and_user_site(self) -> None:
        root = pathlib.Path("/tmp/nonexistent-repo")
        with mock.patch.dict("os.environ", {"GITHUB_REPOSITORY": "alice/my-source"}, clear=True):
            self.assertEqual(
                gs.resolve_base_url("", "", root),
                ("https://alice.github.io/my-source", "https://github.com/alice/my-source"),
            )
            self.assertEqual(
                gs.resolve_base_url("", "https://cfg.example.com/", root),
                ("https://cfg.example.com", "https://github.com/alice/my-source"),
            )
            self.assertEqual(
                gs.resolve_base_url("https://cli.example.com/", "https://cfg.example.com/", root),
                ("https://cli.example.com", "https://github.com/alice/my-source"),
            )

        with mock.patch.dict("os.environ", {"GITHUB_REPOSITORY": "alice/alice.github.io"}, clear=True):
            self.assertEqual(
                gs.resolve_base_url("", "", root),
                ("https://alice.github.io", "https://github.com/alice/alice.github.io"),
            )

    def test_apply_download_mirror(self) -> None:
        src = "https://github.com/OpenMinis/OpenMinis/releases/download/v1/app.ipa"
        self.assertEqual(gs.apply_download_mirror(src, ""), src)
        self.assertEqual(
            gs.apply_download_mirror(src, "https://ghproxy.example/"),
            f"https://ghproxy.example/{src}",
        )
        self.assertEqual(
            gs.apply_download_mirror(src, "https://mirror.example/fetch?u={url}"),
            f"https://mirror.example/fetch?u={src}",
        )


if __name__ == "__main__":
    unittest.main()

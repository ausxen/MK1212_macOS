#!/usr/bin/env python3
"""Reversible native macOS launcher and compatibility builder for MK1212.

Workshop packs and the signed Feral application are read-only inputs.  The
tool creates APFS clone-on-write movie packs, loose winning Lua files, DDS
repair overlays, an isolated Feral launcher preference tree, and a ledger.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Callable, Iterable


APP_ID = "325610"
TOOL_VERSION = "0.8.4"
PROFILE_COMPATIBILITY_REVISION = "mac-runtime-slots-no-windows-helper-ui-v15-dds-contracts"
SUPPORTED_RUNTIME_EXECUTABLE_SHA256 = (
    "13f5d523019f291f489353fa5d3661bc9a668bb2b0375d6c3201e01d74525c5e"
)
SUPPORTED_RUNTIME_DESCRIPTION = "Feral ATTILA 1.6.1 build 480285.103778"
NATIVE_ERROR_EXIT_CODE = 3
DEFAULT_STATE = Path.home() / "Library/Application Support/MK1212 Mac Launcher"
FERAL_STATE = Path.home() / "Library/Application Support/Feral Interactive/Total War ATTILA"
GENERATED_PREFIX = "zzz_mk1212shim_"
EXECUTABLE_RELATIVE = Path("Total War ATTILA.app/Contents/MacOS/Total War ATTILA")
NATIVE_CLONE_DIRNAME = "Total War ATTILA MK1212.app"

# Feral 1.6.1 build 480285.103778, arm64.  Each context is the exact three
# instruction sequence: store capital, set maximum slots, store it.  The tool
# changes only the middle ARM64 instruction in a private, locally generated
# clone.  It refuses every other binary or byte sequence.
NATIVE_SLOT_PATCHES = (
    {
        "virtual_address": 0x103457244,
        "file_offset": 0x03457244,
        "before_context": bytes.fromhex("08c00139c8008052087400b9"),
        "after_context": bytes.fromhex("08c0013948018052087400b9"),
    },
    {
        "virtual_address": 0x1034577F4,
        "file_offset": 0x034577F4,
        "before_context": bytes.fromhex("08c00139c8008052087400b9"),
        "after_context": bytes.fromhex("08c0013948018052087400b9"),
    },
)
SUPPORTED_NATIVE_EXECUTABLES = {
    "13f5d523019f291f489353fa5d3661bc9a668bb2b0375d6c3201e01d74525c5e": {
        "feral_version": "1.6.1",
        "feral_build": "480285.103778",
    },
}
CANONICAL_PACKS = [
    ("1934544571", "1-1212scripts.pack"),
    ("3010246623", "Custom cities beta.pack"),
    ("1429109380", "1212compbuild_v2.pack"),
    ("1429140619", "1212models1_v2.pack"),
    ("1371434091", "1212models2.pack"),
    ("1371420895", "1212models3.pack"),
    ("1371491650", "1212models4.pack"),
    ("1592154821", "1212models5.pack"),
    ("1934591700", "1212models6.pack"),
    ("2221976170", "1212models7.pack"),
    ("2660365008", "1212models8.pack"),
    ("3003589041", "1212models9.pack"),
    ("1582067661", "1212music.pack"),
]
STOCK_PACK_NAMES = {
    "blood.pack", "boot.pack", "charlemagne.pack", "data.pack", "models.pack",
    "models2.pack", "models3.pack", "movies.pack", "music.pack", "slavs.pack",
    "sound.pack", "terrain.pack", "terrain2.pack", "tiles.pack", "tiles2.pack",
    "tiles3.pack", "tiles4.pack", "local_en.pack", "local_en_shared_rome2.pack",
    "music_en_shared_rome2.pack",
}


class ToolError(RuntimeError):
    pass


class MissingGameExecutableError(ToolError):
    def __init__(self, path: Path):
        self.path = path
        super().__init__(f"selected ATTILA executable is missing: {path}")


class UnsupportedGameExecutableError(ToolError):
    def __init__(self, path: Path, detected_sha256: str):
        self.path = path
        self.detected_sha256 = detected_sha256
        super().__init__(
            f"unsupported ATTILA executable SHA-256 {detected_sha256}; "
            f"expected {SUPPORTED_RUNTIME_EXECUTABLE_SHA256}"
        )


class GameExecutableVerificationError(ToolError):
    pass


class NativeErrorDisplayed(ToolError):
    """A fatal error already shown in the launcher's native foreground UI."""


@dataclass(frozen=True)
class PackEntry:
    internal_path: str
    relative_path: str
    size: int
    offset: int
    path_offset: int


@dataclass(frozen=True)
class DDSInfo:
    width: int
    height: int
    mip_count: int
    fourcc: str
    rgb_bits: int
    pf_flags: int
    pitch_or_linear: int
    flags: int
    caps: int
    caps2: int
    depth: int
    masks: tuple[int, int, int, int]
    byte_size: int

    @property
    def effective_mips(self) -> int:
        return max(1, self.mip_count)

    @property
    def full_mips(self) -> int:
        return int(math.floor(math.log2(max(self.width, self.height)))) + 1

    @property
    def format_name(self) -> str:
        return self.fourcc if self.fourcc else f"RGB{self.rgb_bits}"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_path_with_progress(path: Path, progress: Callable[[str], None]) -> str:
    """Hash a Workshop source while leaving visible progress breadcrumbs."""
    total = path.stat().st_size
    digest = hashlib.sha256()
    done = 0
    next_report = 25
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
            done += len(chunk)
            percent = 100 if total == 0 else min(100, int(done * 100 / total))
            if percent >= next_report:
                progress(f"Hashing {path.name}: {percent}%")
                next_report += 25
    if next_report <= 100:
        progress(f"Hashing {path.name}: 100%")
    return digest.hexdigest()


def report_rebuild_progress(state_dir: Path, message: str, notify: bool = False) -> None:
    """Persist rebuild status without producing macOS notification banners."""
    now = utc_now()
    log_dir = Path.home() / "Library/Logs/MK1212 Mac Launcher"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "rebuild-progress.log").open("a", encoding="utf-8") as stream:
            stream.write(f"{now}\t{message}\n")
        save_json(state_dir / "rebuild-progress.json", {"updated_at": now, "message": message})
    except OSError:
        # Progress reporting must never make the compatibility rebuild fail.
        pass


def quick_fingerprint(path: Path) -> str:
    size = path.stat().st_size
    digest = hashlib.sha256(struct.pack("<Q", size))
    with path.open("rb") as stream:
        head = stream.read(min(size, 2 * 1024 * 1024))
        digest.update(head)
        if size > 4 * 1024 * 1024:
            stream.seek(size - 2 * 1024 * 1024)
            digest.update(stream.read(2 * 1024 * 1024))
    return digest.hexdigest()


def safe_relative_path(raw: str) -> str:
    path = PurePosixPath(raw.replace("\\", "/"))
    if path.is_absolute() or not path.parts or any(p in ("", ".", "..") for p in path.parts):
        raise ToolError(f"unsafe pack path: {raw!r}")
    return path.as_posix()


def read_pack(path: Path) -> tuple[dict, list[PackEntry]]:
    total = path.stat().st_size
    with path.open("rb") as stream:
        header = stream.read(24)
        if len(header) != 24:
            raise ToolError(f"truncated PFH4 header: {path}")
        sig, kind, dep_count, dep_bytes, file_count, index_bytes = struct.unpack("<4s5I", header)
        if sig != b"PFH4":
            raise ToolError(f"unsupported pack signature in {path}: {sig!r}")
        if dep_count or dep_bytes:
            raise ToolError(f"dependency-bearing PFH4 is not supported: {path}")
        index = stream.read(index_bytes + 4)
    if len(index) != index_bytes + 4:
        raise ToolError(f"truncated PFH4 index: {path}")
    pos = 4
    raw: list[tuple[str, str, int, int]] = []
    for _ in range(file_count):
        if pos + 4 > len(index):
            raise ToolError(f"PFH4 index ended early: {path}")
        size = struct.unpack_from("<I", index, pos)[0]
        pos += 4
        path_offset = 24 + pos
        try:
            end = index.index(0, pos)
        except ValueError as exc:
            raise ToolError(f"unterminated PFH4 path in {path}") from exc
        raw_path = index[pos:end]
        try:
            internal = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            # A few stock CA indexes contain legacy Windows-1252 names.  They
            # are read only for path comparison and are never rewritten.
            internal = raw_path.decode("cp1252")
        pos = end + 1
        raw.append((internal, safe_relative_path(internal), size, path_offset))
    if pos != len(index):
        raise ToolError(f"unexpected PFH4 index trailer in {path}: {len(index) - pos} bytes")
    offset = 28 + index_bytes
    entries: list[PackEntry] = []
    for internal, relative, size, path_offset in raw:
        entries.append(PackEntry(internal, relative, size, offset, path_offset))
        offset += size
    if offset != total:
        raise ToolError(f"PFH4 size mismatch for {path}: index={offset}, file={total}")
    return ({
        "signature": "PFH4", "pack_type": kind, "file_count": file_count,
        "file_index_bytes": index_bytes, "index_timestamp": struct.unpack_from("<I", index, 0)[0],
        "pack_bytes": total,
    }, entries)


def read_entry(stream: BinaryIO, entry: PackEntry) -> bytes:
    stream.seek(entry.offset)
    data = stream.read(entry.size)
    if len(data) != entry.size:
        raise ToolError(f"truncated member: {entry.internal_path}")
    return data


def parse_dds(data: bytes) -> DDSInfo:
    if len(data) < 128 or data[:4] != b"DDS " or struct.unpack_from("<I", data, 4)[0] != 124:
        raise ToolError("invalid legacy DDS header")
    flags, height, width, pitch, depth, mips = struct.unpack_from("<6I", data, 8)
    pf_size, pf_flags = struct.unpack_from("<2I", data, 76)
    if pf_size != 32 or width < 1 or height < 1:
        raise ToolError("invalid DDS dimensions or pixel-format header")
    fourcc = data[84:88].rstrip(b"\0").decode("ascii", errors="replace")
    rgb_bits = struct.unpack_from("<I", data, 88)[0]
    masks = struct.unpack_from("<4I", data, 92)
    caps = struct.unpack_from("<I", data, 108)[0]
    caps2 = struct.unpack_from("<I", data, 112)[0]
    return DDSInfo(width, height, mips, fourcc, rgb_bits, pf_flags, pitch, flags, caps, caps2,
                   max(1, depth), masks, len(data))


def is_luminance8(info: DDSInfo) -> bool:
    return (not info.fourcc and info.rgb_bits == 8 and info.pf_flags == 0x20000
            and info.masks == (255, 0, 0, 0))


def dds_level_size(info: DDSInfo, width: int, height: int) -> int:
    if is_luminance8(info):
        return width * height
    if info.fourcc == "DXT1":
        return max(1, (width + 3) // 4) * max(1, (height + 3) // 4) * 8
    if info.fourcc in ("DXT3", "DXT5"):
        return max(1, (width + 3) // 4) * max(1, (height + 3) // 4) * 16
    if not info.fourcc and info.rgb_bits == 32:
        return width * height * 4
    raise ToolError(f"unsupported DDS format: {info.format_name}")


def dds_row_size(info: DDSInfo, width: int) -> int:
    if is_luminance8(info):
        return width
    if info.fourcc in ("DXT1", "DXT3", "DXT5"):
        return dds_level_size(info, width, 4)
    if not info.fourcc and info.rgb_bits == 32:
        return width * 4
    raise ToolError(f"unsupported DDS format: {info.format_name}")


def dds_pitch_or_linear(info: DDSInfo, width: int, height: int, flags: int | None = None) -> int:
    """Match the header's declared pitch or linear-size convention."""
    flags = info.flags if flags is None else flags
    if flags & 0x80000:  # DDSD_LINEARSIZE
        return dds_level_size(info, width, height)
    if flags & 0x8:  # DDSD_PITCH
        return dds_row_size(info, width)
    return dds_level_size(info, width, height) if info.fourcc else dds_row_size(info, width)


def split_dds_levels(data: bytes, info: DDSInfo) -> list[bytes]:
    if info.caps2 & (0xFE00 | 0x200000) or info.depth > 1:
        raise ToolError("cubemap/volume DDS transformation is not supported")
    levels, pos, width, height = [], 128, info.width, info.height
    for _ in range(info.effective_mips):
        size = dds_level_size(info, width, height)
        levels.append(data[pos:pos + size])
        if len(levels[-1]) != size:
            raise ToolError("DDS mip data is truncated")
        pos += size
        width, height = max(1, width // 2), max(1, height // 2)
    if pos != len(data):
        raise ToolError(f"DDS has {len(data) - pos} unaccounted bytes")
    return levels


def expected_dds_size(info: DDSInfo) -> int:
    width, height = info.width, info.height
    per_surface = 0
    for _ in range(info.effective_mips):
        per_surface += dds_level_size(info, width, height)
        width, height = max(1, width // 2), max(1, height // 2)
    surfaces = 6 if info.caps2 & 0x200 else 1
    if info.depth > 1:
        # Legacy volume layouts shrink depth with each level; avoid guessing.
        raise ToolError("volume DDS validation is not supported")
    return 128 + per_surface * surfaces


def validate_dds_size(data: bytes, info: DDSInfo) -> None:
    expected = expected_dds_size(info)
    if len(data) != expected:
        raise ToolError(f"DDS byte count is {len(data)}, expected {expected}")


def patch_dds_header(header: bytes, width: int, height: int, mips: int, linear: int) -> bytes:
    out = bytearray(header[:128])
    flags = struct.unpack_from("<I", out, 8)[0] | 0x20000
    caps = struct.unpack_from("<I", out, 108)[0] | 0x8 | 0x400000
    struct.pack_into("<I", out, 8, flags)
    struct.pack_into("<I", out, 12, height)
    struct.pack_into("<I", out, 16, width)
    struct.pack_into("<I", out, 20, linear)
    struct.pack_into("<I", out, 28, mips)
    struct.pack_into("<I", out, 108, caps)
    return bytes(out)


def downsample_rgba32(raw: bytes, width: int, height: int) -> tuple[bytes, int, int]:
    new_w, new_h = max(1, width // 2), max(1, height // 2)
    out = bytearray(new_w * new_h * 4)
    for y in range(new_h):
        ys = (min(height - 1, y * 2), min(height - 1, y * 2 + 1))
        for x in range(new_w):
            xs = (min(width - 1, x * 2), min(width - 1, x * 2 + 1))
            points = [((yy * width + xx) * 4) for yy in ys for xx in xs]
            base = (y * new_w + x) * 4
            for channel in range(4):
                out[base + channel] = sum(raw[p + channel] for p in points) // 4
    return bytes(out), new_w, new_h


def upscale_rgba32(raw: bytes, width: int, height: int) -> tuple[bytes, int, int]:
    new_w, new_h = width * 2, height * 2
    out = bytearray(new_w * new_h * 4)
    for y in range(new_h):
        for x in range(new_w):
            src = ((y // 2) * width + (x // 2)) * 4
            dst = (y * new_w + x) * 4
            out[dst:dst + 4] = raw[src:src + 4]
    return bytes(out), new_w, new_h


def expand_block_indices(value: int, bits: int, qx: int, qy: int) -> int:
    mask = (1 << bits) - 1
    matrix = [[(value >> (bits * (y * 4 + x))) & mask for x in range(4)] for y in range(4)]
    child = 0
    for y in range(4):
        for x in range(4):
            item = matrix[qy * 2 + y // 2][qx * 2 + x // 2]
            child |= item << (bits * (y * 4 + x))
    return child


def upscale_dxt(raw: bytes, width: int, height: int, fourcc: str) -> tuple[bytes, int, int]:
    if width % 4 or height % 4:
        raise ToolError(f"{fourcc} promotion requires dimensions divisible by four")
    block_size = 8 if fourcc == "DXT1" else 16
    src_bw, src_bh = width // 4, height // 4
    out = bytearray(width * 2 // 4 * (height * 2 // 4) * block_size)
    out_bw = width * 2 // 4
    for by in range(src_bh):
        for bx in range(src_bw):
            block = raw[(by * src_bw + bx) * block_size:(by * src_bw + bx + 1) * block_size]
            if len(block) != block_size:
                raise ToolError(f"truncated {fourcc} block")
            for qy in range(2):
                for qx in range(2):
                    if fourcc == "DXT1":
                        color = expand_block_indices(int.from_bytes(block[4:8], "little"), 2, qx, qy)
                        child = block[:4] + color.to_bytes(4, "little")
                    elif fourcc == "DXT3":
                        alpha = expand_block_indices(int.from_bytes(block[:8], "little"), 4, qx, qy)
                        color = expand_block_indices(int.from_bytes(block[12:16], "little"), 2, qx, qy)
                        child = alpha.to_bytes(8, "little") + block[8:12] + color.to_bytes(4, "little")
                    elif fourcc == "DXT5":
                        alpha = expand_block_indices(int.from_bytes(block[2:8], "little"), 3, qx, qy)
                        color = expand_block_indices(int.from_bytes(block[12:16], "little"), 2, qx, qy)
                        child = block[:2] + alpha.to_bytes(6, "little") + block[8:12] + color.to_bytes(4, "little")
                    else:
                        raise ToolError(f"unsupported block format: {fourcc}")
                    obx, oby = bx * 2 + qx, by * 2 + qy
                    pos = (oby * out_bw + obx) * block_size
                    out[pos:pos + block_size] = child
    return bytes(out), width * 2, height * 2


def pad_dxt_bottom(raw: bytes, width: int, height: int, target_height: int, fourcc: str) -> bytes:
    """Extend a BC texture with copies of its last pixel row, without recompression."""
    block_size = 8 if fourcc == "DXT1" else 16
    blocks_w, blocks_h = (width + 3) // 4, (height + 3) // 4
    row_bytes = blocks_w * block_size
    if len(raw) != row_bytes * blocks_h or target_height < height:
        raise ToolError("invalid DDS edge-padding dimensions or data")
    if target_height == height:
        return raw
    # Preserve all existing pixel rows. The unused rows of the last block are
    # filled from the final valid row, then that block row can be repeated.
    last = bytearray(raw[-row_bytes:])
    source_row = (height - 1) % 4
    fields = [(4, 4, 8)] if fourcc == "DXT1" else (
        [(0, 8, 16), (12, 4, 8)] if fourcc == "DXT3" else
        [(2, 6, 12), (12, 4, 8)])
    for bx in range(blocks_w):
        for offset, size, row_bits in fields:
            pos = bx * block_size + offset
            indices = int.from_bytes(last[pos:pos + size], "little")
            mask = (1 << row_bits) - 1
            value = (indices >> (source_row * row_bits)) & mask
            for row in range(source_row + 1, 4):
                indices = (indices & ~(mask << (row * row_bits))) | (value << (row * row_bits))
            # Also create a block in which every row repeats the edge.
            last[pos:pos + size] = indices.to_bytes(size, "little")
    repeated = bytearray(last)
    for bx in range(blocks_w):
        for offset, size, row_bits in fields:
            pos = bx * block_size + offset
            indices = int.from_bytes(repeated[pos:pos + size], "little")
            value = (indices >> (source_row * row_bits)) & ((1 << row_bits) - 1)
            repeated[pos:pos + size] = sum(value << (row * row_bits) for row in range(4)).to_bytes(size, "little")
    target_blocks_h = (target_height + 3) // 4
    return raw[:-row_bytes] + bytes(last) + bytes(repeated) * (target_blocks_h - blocks_h)


_DDS_CODEC_PATH = None  # Overridden by tests; production loads the bundled helper.
_DDS_CODEC = None


def load_dds_codec():
    global _DDS_CODEC
    if _DDS_CODEC is not None:
        return _DDS_CODEC
    source_dir = Path(__file__).resolve().parent
    path = Path(_DDS_CODEC_PATH) if _DDS_CODEC_PATH else source_dir / "libmk1212-dds-codec.dylib"
    if _DDS_CODEC_PATH is None and source_dir.name == "src" and not path.is_file():
        path = source_dir.parent / "build/libmk1212-dds-codec.dylib"
    if not path.is_file():
        raise ToolError("DDS converter is missing or inaccessible in the launcher app. "
                        "Make sure the entire test app is present and try opening it from a local folder.")
    try:
        lib = ctypes.CDLL(str(path))
        fn = lib.mk1212_dds_resize
        fn.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                       ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        fn.restype = ctypes.c_int
        convert = lib.mk1212_dds_convert
        convert.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        convert.restype = ctypes.c_int
        alpha = lib.mk1212_dds_alpha_mask
        alpha.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        alpha.restype = ctypes.c_int
        _DDS_CODEC = lib
        return lib
    except (OSError, AttributeError) as exc:
        # dyld errors can contain personal paths. Retain the actual reason
        # while redacting filesystem paths before it reaches the UI or log.
        detail = re.sub(r"/(?:[^\s'\"():]+/)*[^\s'\"():]+", "<path>", str(exc))
        raise ToolError(f"DDS converter could not be loaded: {detail}") from exc


def dds_native_format(info: DDSInfo) -> int:
    compressed = {"DXT1": 1, "DXT3": 2, "DXT5": 3}
    if info.fourcc in compressed:
        return compressed[info.fourcc]
    if not info.fourcc and info.rgb_bits == 32 and (info.pf_flags & 0x41) == 0x41:
        if info.masks == (0x000000ff, 0x0000ff00, 0x00ff0000, 0xff000000):
            return 4
        if info.masks == (0x00ff0000, 0x0000ff00, 0x000000ff, 0xff000000):
            return 5
    raise ToolError(f"unsupported DDS pixel layout for format conversion: {info.format_name}")


def needs_bc1_opaque(data: bytes, info: DDSInfo, stock: DDSInfo) -> bool:
    """Match same-size BC1 layouts only for opaque, tightly packed 32-bit mip repairs."""
    if (stock.fourcc != "DXT1" or stock.pf_flags != 4 or info.fourcc
            or info.rgb_bits != 32 or info.pf_flags != 0x41
            or info.masks not in ((0xff, 0xff00, 0xff0000, 0xff000000),
                                  (0xff0000, 0xff00, 0xff, 0xff000000))
            or (info.width, info.height) != (stock.width, stock.height)
            or info.effective_mips >= stock.effective_mips
            or (info.flags & 8 and info.pitch_or_linear != info.width * 4)):
        return False
    for level in split_dds_levels(data, info):
        alpha = level[3::4]
        if alpha.count(255) != len(alpha):
            return False
    return True


def needs_bc1_compressed(data: bytes, info: DDSInfo, stock: DDSInfo) -> bool:
    """Allow opaque same-size overrides and binary cutouts without losing graded alpha."""
    if (stock.fourcc != "DXT1" or info.fourcc not in ("DXT3", "DXT5")
            or info.pf_flags != 4 or stock.pf_flags != 4
            or info.width < stock.width or info.height < stock.height):
        return False
    mask = 0
    for index, level in enumerate(split_dds_levels(data, info)):
        flags = load_dds_codec().mk1212_dds_alpha_mask(
            level, len(level), max(1, info.width >> index), max(1, info.height >> index),
            dds_native_format(info))
        if flags < 0:
            raise ToolError("invalid DDS level for alpha inspection")
        if not flags:
            return False
        mask |= flags
    if mask == 2:
        return (info.width, info.height) == (stock.width, stock.height)
    return mask == 3 and info.effective_mips < stock.effective_mips


def convert_mip_chain(info: DDSInfo, levels: list[bytes], width: int, height: int,
                      srcfmt: int, dstfmt: int) -> list[bytes]:
    """Use authored levels directly. Filter missing levels in RGBA before encoding."""
    ratio = width // info.width if width % info.width == 0 else 0
    aligned = ratio > 0 and not ratio & (ratio - 1) and height == info.height * ratio
    offset = ratio.bit_length() - 1 if aligned else 0

    def convert(raw, sw, sh, fmt, dw, dh, dest):
        def size(w, h, encoding):
            if encoding >= 4:
                return w * h * 4
            return ((w + 3) // 4) * ((h + 3) // 4) * (8 if encoding == 1 else 16)
        if len(raw) != size(sw, sh, fmt):
            raise ToolError("invalid DDS mip data size")
        if (sw, sh, fmt) == (dw, dh, dest):
            return raw
        output = ctypes.create_string_buffer(size(dw, dh, dest))
        status = load_dds_codec().mk1212_dds_convert(raw, sw, sh, fmt, output, dw, dh, dest)
        if status:
            raise ToolError(f"DDS format conversion failed (status {status})")
        return output.raw

    result = []
    full_mips = max(width, height).bit_length()
    for index in range(full_mips):
        dw, dh = max(1, width >> index), max(1, height >> index)
        source_index = max(0, index - offset)
        if source_index < len(levels):
            raw = levels[source_index]
            sw, sh = max(1, info.width >> source_index), max(1, info.height >> source_index)
            fmt = srcfmt
            # Keep the last authored mip as the filter input, even when the
            # output is being transcoded. Resize it first for aspect changes.
            if source_index == len(levels) - 1 and index >= offset and index + 1 < full_mips:
                if (sw, sh) != (dw, dh):
                    raw = convert(raw, sw, sh, fmt, dw, dh, 4)
                    sw, sh, fmt = dw, dh, 4
        else:
            raw = convert(raw, sw, sh, fmt, dw, dh, 4)
            sw, sh, fmt = dw, dh, 4
        result.append(convert(raw, sw, sh, fmt, dw, dh, dstfmt))
    return result


def convert_dds_format(data: bytes, stock: DDSInfo) -> tuple[bytes, str]:
    """Convert mod pixels to the stock encoding for incompatible storage layouts."""
    info = parse_dds(data)
    if stock.caps2 & (0xFE00 | 0x200000) or stock.depth > 1:
        raise ToolError("cubemap/volume DDS stock contract is not supported")
    if max(info.width, info.height, stock.width, stock.height) > 16384:
        raise ToolError("DDS dimensions exceed conversion limit")
    if info.effective_mips > max(info.width, info.height).bit_length() or stock.effective_mips > max(stock.width, stock.height).bit_length():
        raise ToolError("invalid DDS mip count")
    levels = split_dds_levels(data, info)
    srcfmt, dstfmt = dds_native_format(info), dds_native_format(stock)
    out_info = replace(info, fourcc=stock.fourcc, rgb_bits=stock.rgb_bits,
                       pf_flags=stock.pf_flags, masks=stock.masks)
    width, height = max(info.width, stock.width), max(info.height, stock.height)
    result = convert_mip_chain(info, levels, width, height, srcfmt, dstfmt)
    full_mips = len(result)
    flags = (info.flags & ~(0x8 | 0x80000)) | (stock.flags & (0x8 | 0x80000))
    pitch = dds_pitch_or_linear(out_info, width, height, flags)
    header = bytearray(patch_dds_header(data, width, height, full_mips, pitch))
    if not info.fourcc and stock.fourcc == "DXT1":
        # A re-encoded image no longer carries the source editor's layout metadata.
        header[32:76] = bytes(44)
    struct.pack_into("<I", header, 8, flags | 0x20000)
    # A format conversion does not repack normal vectors into different channels.
    pixel_flags = (stock.pf_flags & ~0x80000000) | (info.pf_flags & 0x80000000)
    struct.pack_into("<2I", header, 76, 32, pixel_flags)
    header[84:88] = stock.fourcc.encode("ascii").ljust(4, b"\0")
    struct.pack_into("<I", header, 88, stock.rgb_bits)
    struct.pack_into("<4I", header, 92, *stock.masks)
    converted = bytes(header) + b"".join(result)
    validate_dds_size(converted, parse_dds(converted))
    return converted, f"{info.format_name} -> {stock.format_name}; {info.width}x{info.height}/{info.effective_mips} mips -> {width}x{height}/{full_mips} mips (stock format contract)"


def convert_dds_levels(data: bytes, info: DDSInfo, levels: list[bytes], target_w: int,
                       target_h: int, target_mips: int) -> tuple[bytes, str]:
    full_mips = max(target_w, target_h).bit_length()
    if target_mips > full_mips or len(levels) > max(info.width, info.height).bit_length():
        raise ToolError("invalid DDS mip count")
    if max(info.width, info.height, target_w, target_h) > 16384:
        raise ToolError("DDS dimensions exceed conversion limit")
    fmt = dds_native_format(info)
    result = convert_mip_chain(info, levels, target_w, target_h, fmt, fmt)
    pitch = dds_pitch_or_linear(info, target_w, target_h)
    output = patch_dds_header(data, target_w, target_h, len(result), pitch) + b"".join(result)
    validate_dds_size(output, parse_dds(output))
    return output, f"{info.width}x{info.height}/{info.effective_mips} mips -> {target_w}x{target_h}/{len(result)} mips (converted)"


def transform_dds(data: bytes, target: DDSInfo) -> tuple[bytes, str]:
    info = parse_dds(data)
    if target.caps2 & (0xFE00 | 0x200000) or target.depth > 1:
        raise ToolError("cubemap/volume DDS stock contract is not supported")
    if max(info.width, info.height, target.width, target.height) > 16384:
        raise ToolError("DDS dimensions exceed conversion limit")
    if info.effective_mips > max(info.width, info.height).bit_length():
        raise ToolError("invalid DDS mip count")
    if target.effective_mips > max(target.width, target.height).bit_length():
        raise ToolError("invalid stock DDS mip count")
    levels = split_dds_levels(data, info)
    target_w, target_h = max(info.width, target.width), max(info.height, target.height)
    # Handle small bottom-edge deficits independently at every existing mip.
    # Wider aspect-ratio changes and incomplete chains remain fail-closed.
    full_mips = int(math.floor(math.log2(max(target_w, target_h)))) + 1
    if (info.fourcc in ("DXT1", "DXT3", "DXT5") and target_w == info.width
            and info.height < target_h and (target_h - info.height) * 32 <= target_h
            and info.effective_mips == full_mips and target.effective_mips <= full_mips):
        padded = [pad_dxt_bottom(level, max(1, info.width >> i), max(1, info.height >> i),
                                 max(1, target_h >> i), info.fourcc)
                  for i, level in enumerate(levels)]
        header = patch_dds_header(data, target_w, target_h, len(padded), dds_pitch_or_linear(info, target_w, target_h))
        result = header + b"".join(padded)
        validate_dds_size(result, parse_dds(result))
        return result, f"{info.width}x{info.height}/{info.effective_mips} mips -> {target_w}x{target_h}/{len(padded)} mips (bottom edge extended)"
    if target_w % info.width or target_h % info.height or target_w // info.width != target_h // info.height:
        return convert_dds_levels(data, info, levels, target_w, target_h, target.effective_mips)
    ratio = target_w // info.width
    if ratio < 1 or ratio & (ratio - 1):
        return convert_dds_levels(data, info, levels, target_w, target_h, target.effective_mips)
    if ratio > 1 and info.fourcc in ("DXT1", "DXT3", "DXT5") and (info.width % 4 or info.height % 4):
        return convert_dds_levels(data, info, levels, target_w, target_h, target.effective_mips)
    if info.fourcc in ("DXT1", "DXT3", "DXT5") and len(levels) < max(info.width, info.height).bit_length():
        return convert_dds_levels(data, info, levels, target_w, target_h, target.effective_mips)
    prepended: list[bytes] = []
    current, width, height = levels[0], info.width, info.height
    while width < target_w:
        if info.fourcc in ("DXT1", "DXT3", "DXT5"):
            current, width, height = upscale_dxt(current, width, height, info.fourcc)
        elif not info.fourcc and info.rgb_bits == 32:
            current, width, height = upscale_rgba32(current, width, height)
        else:
            raise ToolError(f"cannot promote {info.format_name} DDS dimensions")
        prepended.insert(0, current)
    combined = prepended + levels
    width, height = target_w, target_h
    desired_mips = max(target.effective_mips, int(math.floor(math.log2(max(target_w, target_h)))) + 1)
    while len(combined) < desired_mips:
        last_index = len(combined) - 1
        last_w, last_h = max(1, target_w >> last_index), max(1, target_h >> last_index)
        next_w, next_h = max(1, last_w // 2), max(1, last_h // 2)
        if not info.fourcc and info.rgb_bits == 32:
            new, _, _ = downsample_rgba32(combined[-1], last_w, last_h)
        elif info.fourcc in ("DXT1", "DXT3", "DXT5") and next_w <= 4 and next_h <= 4:
            # BC formats always occupy one block below 4x4.  Reusing the
            # smallest available block is structurally valid and affects only
            # the last, sub-pixel mip used for distant filtering.
            new = combined[-1][:8 if info.fourcc == "DXT1" else 16]
        else:
            raise ToolError(f"cannot synthesize missing {info.format_name} mip levels")
        combined.append(new)
    linear = dds_pitch_or_linear(info, target_w, target_h)
    header = patch_dds_header(data, target_w, target_h, len(combined), linear)
    reason = f"{info.width}x{info.height}/{info.effective_mips} mips -> {target_w}x{target_h}/{len(combined)} mips"
    return header + b"".join(combined), reason


def parse_manifest(raw: bytes) -> list[tuple[str, int]]:
    if b"\r" in raw:
        raise ToolError("manifest has CR line endings")
    lines = raw.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    records = []
    for number, line in enumerate(lines, 1):
        name, sep, size = line.rpartition(b"\t")
        if not name or not sep or not size.isdigit():
            raise ToolError(f"malformed manifest record at line {number}")
        records.append((name.decode("utf-8"), int(size)))
    names = [name for name, _ in records]
    if len(names) != len(set(names)):
        raise ToolError("manifest contains duplicate paths")
    return records


def replace_manifest_entries(raw: bytes, remove: set[str], additions: list[tuple[str, int]]) -> bytes:
    records = [(name, size) for name, size in parse_manifest(raw) if name not in remove]
    names = {name for name, _ in records}
    duplicates = [name for name, _ in additions if name in names]
    if duplicates:
        raise ToolError("manifest path collision: " + ", ".join(duplicates[:5]))
    records.extend(additions)
    return b"\n".join(f"{name}\t{size}".encode("utf-8") for name, size in records)


def atomic_write_like(path: Path, data: bytes) -> None:
    temp = path.with_name(f".{path.name}.mk1212-{os.getpid()}")
    try:
        shutil.copy2(path, temp)
        with temp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def clonefile(source: Path, destination: Path) -> None:
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    clone = libc.clonefile
    clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    clone.restype = ctypes.c_int
    if clone(os.fsencode(source), os.fsencode(destination), 0) != 0:
        error = ctypes.get_errno()
        if error in (errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
            shutil.copy2(source, destination)
            return
        raise OSError(error, os.strerror(error), str(destination))


def clone_tree(source: Path, destination: Path) -> None:
    """Make an APFS clone of an app bundle without ever changing its source."""
    if not source.is_dir():
        raise ToolError(f"native clone source is not an app bundle: {source}")
    if destination.exists():
        raise ToolError(f"native clone destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    created = []
    try:
        for current, directories, files in os.walk(source, followlinks=False):
            current_path = Path(current)
            relative = current_path.relative_to(source)
            target_dir = destination / relative
            target_dir.mkdir()
            created.append(target_dir)
            for directory in directories[:]:
                original = current_path / directory
                if original.is_symlink():
                    (target_dir / directory).symlink_to(os.readlink(original))
                    directories.remove(directory)
            for filename in files:
                original = current_path / filename
                target = target_dir / filename
                if original.is_symlink():
                    target.symlink_to(os.readlink(original))
                else:
                    clonefile(original, target)
        for directory in reversed(created):
            shutil.copystat(source / directory.relative_to(destination), directory, follow_symlinks=False)
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def native_clone_root(state_dir: Path, state: dict | None = None) -> Path:
    if state is not None and state.get("game_root"):
        return Path(state["game_root"])
    return state_dir / "native-clone"


def native_clone_app_path(state_dir: Path, state: dict | None = None) -> Path:
    return native_clone_root(state_dir, state) / NATIVE_CLONE_DIRNAME


def native_clone_executable_path(state_dir: Path, state: dict | None = None) -> Path:
    return native_clone_app_path(state_dir, state) / "Contents/MacOS/Total War ATTILA"


def native_clone_data_link_path(state_dir: Path, state: dict) -> Path:
    """The Feral executable resolves its data directory beside its app bundle."""
    data_directory = Path(state["data_root"])
    feral_data_root = data_directory.parent
    if data_directory.name != "data" or feral_data_root.name != "TotalWarAttilaData":
        raise ToolError(f"unexpected Feral data-directory layout: {data_directory}")
    return native_clone_root(state_dir, state) / feral_data_root.name


def ensure_native_clone_data_link(state_dir: Path, state: dict) -> Path:
    """Give the independently located clone the original bundle-relative data view.

    This is a directory symlink in shim state, never a change to the Steam game
    directory.  ATTILA's macOS startup code expects TotalWarAttilaData to be a
    sibling of the .app bundle.
    """
    data_directory = Path(state["data_root"]).resolve()
    data_root = data_directory.parent
    if data_directory.name != "data" or data_root.name != "TotalWarAttilaData" or not data_root.is_dir():
        raise ToolError(f"Feral data directory is unavailable: {data_directory}")
    link = native_clone_data_link_path(state_dir, state)
    if os.path.lexists(link):
        if link.resolve() != data_root or (not link.is_symlink() and not link.is_dir()):
            raise ToolError(f"unexpected native clone data-link target: {link}")
    else:
        if not link.parent.is_dir():
            raise ToolError(f"native clone root is unavailable: {link.parent}")
        link.symlink_to(data_root, target_is_directory=True)
    return link


def verify_native_preimage(executable: Path) -> dict:
    """Return supported-build metadata only if every patch guard matches."""
    digest = sha256_path(executable)
    metadata = SUPPORTED_NATIVE_EXECUTABLES.get(digest)
    if metadata is None:
        raise ToolError(
            "unsupported Feral executable hash; native ten-slot patch is refused: " + digest
        )
    with executable.open("rb") as stream:
        for patch in NATIVE_SLOT_PATCHES:
            start = patch["file_offset"] - 4
            stream.seek(start)
            actual = stream.read(len(patch["before_context"]))
            if actual != patch["before_context"]:
                raise ToolError(
                    "unsupported Feral instruction context at "
                    f"0x{patch['virtual_address']:x}; native patch is refused"
                )
    return {"sha256": digest, **metadata}


def patch_native_clone(executable: Path) -> list[dict]:
    """Patch the independently generated clone after exact preimage checks."""
    applied = []
    with executable.open("r+b") as stream:
        for patch in NATIVE_SLOT_PATCHES:
            start = patch["file_offset"] - 4
            stream.seek(start)
            actual = stream.read(len(patch["before_context"]))
            if actual != patch["before_context"]:
                raise ToolError(
                    "native clone preimage mismatch at "
                    f"0x{patch['virtual_address']:x}; clone is left unmodified"
                )
        for patch in NATIVE_SLOT_PATCHES:
            stream.seek(patch["file_offset"])
            stream.write(patch["after_context"][4:8])
            applied.append({
                "virtual_address": f"0x{patch['virtual_address']:x}",
                "file_offset": f"0x{patch['file_offset']:x}",
                "before": patch["before_context"][4:8].hex(),
                "after": patch["after_context"][4:8].hex(),
            })
        stream.flush()
        os.fsync(stream.fileno())
    with executable.open("rb") as stream:
        for patch in NATIVE_SLOT_PATCHES:
            stream.seek(patch["file_offset"] - 4)
            if stream.read(len(patch["after_context"])) != patch["after_context"]:
                raise ToolError("native clone post-write verification failed")
    return applied


def codesign_local_clone(app: Path) -> None:
    result = subprocess.run(
        ["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(app)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise ToolError("local clone signing failed: " + result.stderr.strip())
    verify = subprocess.run(
        ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)],
        capture_output=True, text=True,
    )
    if verify.returncode != 0:
        raise ToolError("local clone signature verification failed: " + verify.stderr.strip())


def build_native_clone(state_dir: Path, state: dict) -> dict:
    if game_running():
        raise ToolError("ATTILA is running; native clone creation is refused")
    source = Path(state["game_root"]) / EXECUTABLE_RELATIVE
    source_metadata = verify_native_preimage(source)
    app_source = source.parents[2]
    clone = native_clone_app_path(state_dir, state)
    if clone.exists():
        raise ToolError(f"native clone already exists: {clone}")
    try:
        clone_tree(app_source, clone)
        data_link = ensure_native_clone_data_link(state_dir, state)
        cloned_executable = native_clone_executable_path(state_dir, state)
        applied = patch_native_clone(cloned_executable)
        codesign_local_clone(clone)
        result = {
            "status": "ready", "created_at": utc_now(),
            "source_app": str(app_source), "source_executable": str(source),
            "source": source_metadata, "clone_app": str(clone),
            "clone_executable": str(cloned_executable),
            "data_root_link": str(data_link),
            "clone_executable_sha256": sha256_path(cloned_executable),
            "patches": applied, "locally_signed": True,
        }
        state["native_slot_clone"] = result
        save_json(state_dir / "state.json", state)
        return result
    except BaseException:
        shutil.rmtree(clone, ignore_errors=True)
        raise


def safe_destination(root: Path, relative_path: str) -> Path:
    normalized = PurePosixPath(relative_path.replace("\\", "/"))
    if (normalized.is_absolute() or not normalized.parts or ".." in normalized.parts
            or re.match(r"^[A-Za-z]:", normalized.as_posix())):
        raise ToolError(f"unsafe generated relative path: {relative_path!r}")
    destination = root.joinpath(*normalized.parts)
    resolved_root = root.resolve()
    resolved_parent = destination.parent.resolve()
    if resolved_parent != resolved_root and resolved_root not in resolved_parent.parents:
        raise ToolError(f"generated path escapes data root: {relative_path!r}")
    return destination


def steam_libraries() -> list[Path]:
    root = Path.home() / "Library/Application Support/Steam"
    result = [root]
    config = root / "steamapps/libraryfolders.vdf"
    if config.is_file():
        for raw in re.findall(r'"path"\s+"([^"]+)"', config.read_text(errors="replace")):
            candidate = Path(raw.replace(r"\\", "\\"))
            if candidate not in result:
                result.append(candidate)
    return result


def discover_game_root(explicit=None) -> Path:
    if explicit:
        candidates = [Path(explicit).expanduser().resolve()]
    else:
        candidates = []
        for library in steam_libraries():
            acf = library / f"steamapps/appmanifest_{APP_ID}.acf"
            if not acf.is_file():
                continue
            match = re.search(r'"installdir"\s+"([^"]+)"', acf.read_text(errors="replace"))
            if match:
                candidates.append(library / "steamapps/common" / match.group(1))
    valid = [p for p in candidates if (p / EXECUTABLE_RELATIVE).is_file()]
    if len(candidates) == 1 and not valid:
        raise MissingGameExecutableError(candidates[0] / EXECUTABLE_RELATIVE)
    if len(valid) != 1:
        raise ToolError(f"expected one ATTILA installation, found {len(valid)}")
    return valid[0]


def validate_supported_game_executable(game_root: Path) -> tuple[Path, str]:
    """Return the supported executable and digest, failing closed otherwise."""
    executable = Path(game_root) / EXECUTABLE_RELATIVE
    if not executable.is_file():
        raise MissingGameExecutableError(executable)
    try:
        digest = sha256_path(executable)
    except OSError as exc:
        raise GameExecutableVerificationError(
            f"could not verify the ATTILA executable at {executable}: {exc}"
        ) from exc
    if digest != SUPPORTED_RUNTIME_EXECUTABLE_SHA256:
        raise UnsupportedGameExecutableError(executable, digest)
    return executable, digest


def inventory_packs(game_root: Path) -> dict[str, list[Path]]:
    roots: list[Path] = []
    for library in steam_libraries():
        root = library / f"steamapps/workshop/content/{APP_ID}"
        if root.is_dir():
            roots.append(root)
    roots.append(game_root / "TotalWarAttilaData/data")
    found: dict[str, list[Path]] = {}
    for root in roots:
        depth = 2 if "workshop/content" in str(root) else 1
        pattern = "*/*.pack" if depth == 2 else "*.pack"
        for path in root.glob(pattern):
            if path.name.startswith(GENERATED_PREFIX) or path.name in STOCK_PACK_NAMES:
                continue
            found.setdefault(path.name.casefold(), []).append(path)
    return found


def feral_mod_records(preferences: Path = FERAL_STATE / "Preferences Data") -> list[dict]:
    if not preferences.is_file():
        return []
    root = ET.parse(preferences).getroot()
    records = []
    for launcher in root.iter("key"):
        if launcher.get("name") != "Launcher":
            continue
        mods = next((child for child in launcher.findall("key") if child.get("name") == "mods"), None)
        if mods is None:
            continue
        for value in mods.findall("value"):
            raw = (value.text or "").split("|")
            if len(raw) != 3:
                continue
            records.append({
                "name": value.get("name", ""), "timestamp": int(raw[0]),
                "enabled": raw[1] == "1", "order": int(raw[2]),
            })
    return records


def load_order_names(path: Path) -> list[str]:
    if not path.is_file():
        raise ToolError(f"load-order file does not exist: {path}")
    names = []
    seen = set()
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        name = raw.strip()
        if not name or name.startswith("#"):
            continue
        if "/" in name or "\\" in name:
            raise ToolError(f"load-order line {number} must be a bare pack filename: {name!r}")
        key = name.casefold()
        if key in seen:
            raise ToolError(f"duplicate pack on load-order line {number}: {name!r}")
        seen.add(key)
        names.append(name)
    if not names:
        raise ToolError(f"load-order file is empty: {path}")
    return names


def selected_packs(game_root: Path, profile: str, load_order_file: str | None = None) -> list[Path]:
    inventory = inventory_packs(game_root)
    records = feral_mod_records()
    selected_names: list[str]
    if load_order_file:
        selected_names = load_order_names(Path(load_order_file).expanduser().resolve())
    elif profile == "feral":
        selected_names = [r["name"] for r in sorted(records, key=lambda x: (x["order"], x["name"].casefold())) if r["enabled"]]
    else:
        selected_names = [name for _, name in CANONICAL_PACKS]
        canonical = {name.casefold() for name in selected_names}
        # Feral retains stale records for unsubscribed packs.  Only import an
        # enabled submod when its source still exists; canonical MK1212 packs
        # remain mandatory and are diagnosed below if absent.
        extras = [r for r in records if r["enabled"] and r["name"].casefold() not in canonical
                  and r["name"].casefold() in inventory]
        selected_names.extend(r["name"] for r in sorted(extras, key=lambda x: (x["order"], x["name"].casefold())))
    result = []
    for name in selected_names:
        matches = inventory.get(name.casefold(), [])
        if len(matches) != 1:
            if profile == "feral" and not matches:
                continue
            raise ToolError(f"expected one installed source for {name!r}, found {len(matches)}")
        result.append(matches[0])
    if not result:
        raise ToolError("selected mod set is empty")
    return result


def disabled_internal_name(path: str, occupied: set[str]) -> str:
    slash = max(path.rfind("/"), path.rfind("\\"))
    if slash < 0 or slash + 1 >= len(path):
        raise ToolError(f"cannot rename unsafe member: {path}")
    for char in ("~", "!", "#", "$", "%"):
        candidate = path[:slash + 1] + char + path[slash + 2:]
        if candidate.casefold().replace("\\", "/") not in occupied:
            return candidate
    raise ToolError(f"cannot find unused disabled name for {path}")


def read_dds_info(stream: BinaryIO, entry: PackEntry) -> DDSInfo:
    """Index metadata without copying texture payloads or crossing member boundaries."""
    stream.seek(entry.offset)
    return replace(parse_dds(stream.read(min(128, entry.size))), byte_size=entry.size)


def stock_dds_contracts(data_root: Path, wanted: set[str]) -> dict[str, DDSInfo]:
    result: dict[str, DDSInfo] = {}
    for pack in sorted(data_root.glob("*.pack"), key=lambda p: p.name.casefold()):
        if pack.name not in STOCK_PACK_NAMES:
            continue
        try:
            _, entries = read_pack(pack)
        except ToolError:
            continue
        matches = [e for e in entries if e.relative_path.casefold() in wanted]
        if not matches:
            continue
        with pack.open("rb") as stream:
            for entry in matches:
                try:
                    info = read_dds_info(stream, entry)
                except ToolError:
                    continue
                key = entry.relative_path.casefold()
                old = result.get(key)
                if old is None or (info.width * info.height, info.effective_mips) > (old.width * old.height, old.effective_mips):
                    result[key] = info
    return result


MATERIAL_ROLES = ("_diffuse.dds", "_normal.dds", "_gloss_map.dds")


def material_keys(key: str) -> tuple[str, ...]:
    for suffix in MATERIAL_ROLES:
        if key.endswith(suffix):
            return tuple(key[:-len(suffix)] + role for role in MATERIAL_ROLES)
    return ()


def atlas_offset(key: str, info: DDSInfo, stock: DDSInfo, contracts: dict[str, DDSInfo]) -> int:
    """Recognize vertical material sheets by the stock texture set, independent of folder."""
    if (stock.height <= stock.width or stock.fourcc not in ("DXT1", "DXT3", "DXT5")
            or info.fourcc != stock.fourcc or info.width <= stock.width):
        return 0
    group = material_keys(key)
    if not group:
        return 0
    for member in group:
        sibling = contracts.get(member)
        if sibling is None or (sibling.width, sibling.height) != (stock.width, stock.height):
            return 0
    scale, remainder = divmod(info.width, stock.width)
    if remainder or scale & (scale - 1) or info.height != scale * stock.height:
        return 0
    return scale.bit_length() - 1


def fit_atlas(data: bytes, info: DDSInfo, stock: DDSInfo, offset: int) -> tuple[bytes, str]:
    """Keep the mod artwork and use the stock row width and mip count."""
    if (max(info.width, info.height) > 16384 or info.effective_mips > info.full_mips
            or stock.effective_mips > stock.full_mips or stock.depth > 1
            or stock.caps2 & (0xFE00 | 0x200000)):
        raise ToolError("invalid material atlas dimensions or surface layout")
    levels = split_dds_levels(data, info)
    end = offset + stock.effective_mips
    if len(levels) < end:
        # Generate missing levels by successive 2x filtering, avoiding a
        # single bilinear sample over a large footprint.
        fmt = dds_native_format(info)
        levels = convert_mip_chain(info, levels, info.width, info.height, fmt, fmt)
    size = dds_pitch_or_linear(info, stock.width, stock.height)
    header = patch_dds_header(data, stock.width, stock.height, stock.effective_mips, size)
    result = header + b"".join(levels[offset:end])
    validate_dds_size(result, parse_dds(result))
    return result, (f"{info.width}x{info.height}/{info.effective_mips} mips -> "
                    f"{stock.width}x{stock.height}/{stock.effective_mips} mips (material atlas)")


def storage_shortfall(info: DDSInfo, stock: DDSInfo) -> bool:
    """Compare each available row and level after any required size promotion."""
    # A raw pixel row has no minimum BC block. Comparing the 1x1 tail
    # against a padded block would discard graded alpha in 32-bit images.
    if not info.fourcc and stock.fourcc:
        return False
    width, height = max(info.width, stock.width), max(info.height, stock.height)
    for mip in range(stock.effective_mips):
        sw, sh = max(1, width >> mip), max(1, height >> mip)
        tw, th = max(1, stock.width >> mip), max(1, stock.height >> mip)
        if (dds_level_size(info, sw, sh) < dds_level_size(stock, tw, th)
                or dds_row_size(info, sw) < dds_row_size(stock, tw)):
            return True
    return False


def validate_repair(data: bytes, stock: DDSInfo, expected: DDSInfo) -> DDSInfo:
    info = parse_dds(data)
    if (info.width < stock.width or info.height < stock.height
            or not stock.effective_mips <= info.effective_mips <= info.full_mips
            or info.depth != 1 or info.caps2 & (0xFE00 | 0x200000)
            or not info.flags & 0x20000 or info.caps & 0x401008 != 0x401008
            or info.pitch_or_linear != dds_pitch_or_linear(info, info.width, info.height)):
        raise ToolError("invalid generated DDS dimensions, mip count, caps or pitch")
    if dds_native_format(info) != dds_native_format(expected) or storage_shortfall(info, stock):
        raise ToolError("generated DDS has incompatible channels or insufficient storage")
    validate_dds_size(data, info)
    return info


def plan_dds_repair(stream: BinaryIO, entry: PackEntry, contracts: dict[str, DDSInfo]):
    key = entry.relative_path.casefold()
    stock = contracts[key]
    info = read_dds_info(stream, entry)
    if stock.effective_mips > stock.full_mips or info.effective_mips > info.full_mips:
        raise ToolError("invalid DDS mip count")
    offset = atlas_offset(key, info, stock, contracts)
    resize = (info.width < stock.width or info.height < stock.height
              or info.effective_mips < stock.effective_mips)
    try:
        src_fmt = dds_native_format(info)
        # L8 is a storage constraint only. Never guess a color-to-luminance mapping.
        dst_fmt = None if is_luminance8(stock) else dds_native_format(stock)
    except ToolError:
        if resize or offset or (info.fourcc in ("DXT1", "DXT3", "DXT5")
                                and stock.rgb_bits == 32 and not stock.fourcc):
            raise
        return None, "unclassified"
    if info.depth == 1 and not info.caps2 and entry.size < expected_dds_size(info):
        raise ToolError("truncated DDS payload for declared mip chain")
    short = storage_shortfall(info, stock)
    same_size = (info.width, info.height) == (stock.width, stock.height)
    inspect_alpha = dst_fmt == 1 and src_fmt in (2, 3) and same_size
    reorder = same_size and src_fmt >= 4 and dst_fmt in (4, 5) and src_fmt != dst_fmt
    if not (resize or offset or short or inspect_alpha or reorder):
        return None, "unchanged"
    data = read_entry(stream, entry)
    if offset:
        transformed, reason = fit_atlas(data, info, stock, offset)
        expected = info
    elif (short or reorder or needs_bc1_compressed(data, info, stock)
          or needs_bc1_opaque(data, info, stock)):
        transformed, reason = convert_dds_format(data, stock)
        expected = stock
    elif resize:
        transformed, reason = transform_dds(data, stock)
        expected = info
    else:
        return None, "preserved_alpha"
    result = validate_repair(transformed, stock, expected)
    return {"entry": entry, "data": transformed, "reason": reason,
            "source": vars(info), "target": vars(result)}, "repaired"


def plan_compatibility(game_root: Path, packs: list[Path]) -> tuple[list[dict], dict[str, tuple[Path, PackEntry]]]:
    parsed = []
    wanted: set[str] = set()
    for pack in packs:
        metadata, entries = read_pack(pack)
        if metadata["pack_type"] not in (3, 4):
            raise ToolError(f"selected pack has unsupported type {metadata['pack_type']}: {pack}")
        dds_entries = [e for e in entries if e.relative_path.casefold().endswith(".dds")]
        for entry in dds_entries:
            key = entry.relative_path.casefold()
            wanted.add(key)
            wanted.update(material_keys(key))
        parsed.append((pack, metadata, entries, dds_entries))
    stock_contracts = stock_dds_contracts(game_root / "TotalWarAttilaData/data", wanted)
    # The confirmed ARM64 failures violate same-path stock asset contracts.
    # Check each override independently against that immutable contract.  Do
    # not coerce intentional mod-to-mod replacements: those may differ in DDS
    # format and dimensions, and rewriting them would alter mod semantics.
    plan: list[dict] = []
    winners: dict[str, int] = {}
    for order, (pack, metadata, entries, dds_entries) in enumerate(parsed, 1):
        repairs = []
        audit = {"winning": 0, "shadowed": 0, "no_stock": 0, "unchanged": 0,
                 "unclassified": 0, "preserved_alpha": 0, "repaired": 0}
        with pack.open("rb") as stream:
            for entry in dds_entries:
                key = entry.relative_path.casefold()
                winner = winners.setdefault(key, order)
                audit["winning" if winner == order else "shadowed"] += 1
                if key not in stock_contracts:
                    audit["no_stock"] += 1
                    continue
                try:
                    repair, decision = plan_dds_repair(stream, entry, stock_contracts)
                except ToolError as exc:
                    raise ToolError(f"unsafe DDS override needs unsupported transformation: {entry.relative_path} in {pack.name}: {exc}") from exc
                audit[decision] += 1
                if repair:
                    repair["winning_order"] = winner
                    repairs.append(repair)
        # ATTILA resolves collisions between auto-loaded movie packs in
        # ascending filename order, with the later pack winning.  `packs` is
        # intentionally highest-priority first, so reverse only the generated
        # filename rank.  Keep each repair overlay immediately after its
        # content clone at the same rank.
        autoload_order = len(parsed) - order + 1
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", pack.stem)[:64]
        content_name = f"{GENERATED_PREFIX}{autoload_order:03d}_content_{safe}_movie.pack"
        overlay_name = f"{GENERATED_PREFIX}{autoload_order:03d}_repair_{safe}_movie.pack" if repairs else None
        plan.append({"order": order, "autoload_order": autoload_order,
                     "source": pack, "metadata": metadata, "entries": entries,
                     "dds_audit": audit, "repairs": repairs, "content_name": content_name, "overlay_name": overlay_name})
    lua_winners: dict[str, tuple[Path, PackEntry]] = {}
    for pack, _, entries, _ in parsed:
        for entry in entries:
            if entry.relative_path.casefold().endswith(".lua"):
                lua_winners.setdefault(entry.relative_path.casefold(), (pack, entry))
    return plan, lua_winners


def write_overlay(path: Path, repairs: list[dict], timestamp: int) -> None:
    index_bytes = sum(4 + len(item["entry"].internal_path.encode()) + 1 for item in repairs)
    with path.open("xb") as stream:
        stream.write(struct.pack("<4s5I", b"PFH4", 4, 0, 0, len(repairs), index_bytes))
        stream.write(struct.pack("<I", timestamp))
        for item in repairs:
            entry, data = item["entry"], item["data"]
            stream.write(struct.pack("<I", len(data)))
            stream.write(entry.internal_path.encode() + b"\0")
        for item in repairs:
            stream.write(item["data"])
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(path, 0o644)
    metadata, entries = read_pack(path)
    if metadata["pack_type"] != 4 or len(entries) != len(repairs):
        raise ToolError("repair pack index verification failed")
    with path.open("rb") as stream:
        for entry, repair in zip(entries, repairs):
            if (entry.internal_path != repair["entry"].internal_path
                    or read_entry(stream, entry) != repair["data"]):
                raise ToolError(f"repair pack verification failed for {entry.relative_path}")


def write_content_clone(source: Path, destination: Path, metadata: dict, entries: list[PackEntry], repairs: list[dict]) -> None:
    clonefile(source, destination)
    occupied = {e.relative_path.casefold() for e in entries}
    with destination.open("r+b") as stream:
        stream.seek(4)
        stream.write(struct.pack("<I", 4))
        for item in repairs:
            entry = item["entry"]
            replacement = disabled_internal_name(entry.internal_path, occupied)
            old, new = entry.internal_path.encode(), replacement.encode()
            if len(old) != len(new):
                raise ToolError("disabled pack path changed byte length")
            stream.seek(entry.path_offset)
            if stream.read(len(old)) != old:
                raise ToolError(f"pack index changed while patching {entry.internal_path}")
            stream.seek(entry.path_offset)
            stream.write(new)
            item["disabled_path"] = replacement
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(destination, 0o644)


def save_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}")
    temp.write_text(json.dumps(value, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    os.replace(temp, path)


def load_state(state_dir: Path) -> dict:
    path = state_dir / "state.json"
    if not path.is_file():
        raise ToolError(f"no installed launcher state at {path}")
    return json.loads(path.read_text())


def game_running() -> bool:
    result = subprocess.run(["/usr/bin/pgrep", "-f", "Total War ATTILA.app/Contents/MacOS/Total War ATTILA"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return result.returncode == 0


def manifest_backup(manifest: Path, state_dir: Path, operation: str) -> dict:
    raw = manifest.read_bytes()
    digest = sha256_bytes(raw)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S.%f")
    path = state_dir / "backups" / f"manifest.{stamp}.{operation}.{digest}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise ToolError(f"refusing to overwrite manifest backup: {path}")
    shutil.copy2(manifest, path)
    if path.read_bytes() != raw:
        raise ToolError("manifest backup verification failed")
    return {"path": str(path), "sha256": digest, "bytes": len(raw), "created_at": utc_now(), "operation": operation}


def prepare_isolated_home(state_dir: Path) -> Path:
    home = state_dir / "runtime-home"
    isolated = home / "Library/Application Support/Feral Interactive/Total War ATTILA"
    isolated.mkdir(parents=True, exist_ok=True)
    source_prefs = FERAL_STATE / "Preferences Data"
    target_prefs = isolated / "Preferences Data"
    tree = ET.parse(source_prefs)
    for launcher in tree.getroot().iter("key"):
        if launcher.get("name") != "Launcher":
            continue
        for mods in launcher.findall("key"):
            if mods.get("name") == "mods":
                for value in mods.findall("value"):
                    parts = (value.text or "").split("|")
                    if len(parts) == 3:
                        value.text = f"{parts[0]}|0|-1"
    tree.write(target_prefs, encoding="UTF-8", xml_declaration=True)
    real_vfs = FERAL_STATE / "VFS"
    isolated_vfs = isolated / "VFS"
    isolated_vfs.mkdir(exist_ok=True)
    for name in ("User", "Local"):
        link, target = isolated_vfs / name, real_vfs / name
        if link.is_symlink() and link.resolve() == target.resolve():
            continue
        if link.exists() or link.is_symlink():
            raise ToolError(f"unexpected isolated VFS path: {link}")
        link.symlink_to(target, target_is_directory=True)
    return home


def used_mods_text(packs: list[Path]) -> bytes:
    dirs = []
    seen = set()
    for pack in packs:
        if pack.parent not in seen:
            seen.add(pack.parent)
            dirs.append(pack.parent)
    lines = [f'add_working_directory "{path}";' for path in dirs]
    lines.extend(f'mod "{pack.name}";' for pack in packs)
    return ("\n".join(lines) + "\n").encode()


def inspect_command(args: argparse.Namespace) -> None:
    game_root = discover_game_root(args.game_root)
    packs = selected_packs(game_root, args.profile, args.load_order_file)
    plan, lua = plan_compatibility(game_root, packs)
    report = {
        "tool_version": TOOL_VERSION, "game_root": str(game_root), "profile": args.profile,
        "load_order_file": str(Path(args.load_order_file).expanduser().resolve()) if args.load_order_file else None,
        "working_directory": str(game_root / "TotalWarAttilaData"),
        "executable": str(game_root / "Total War ATTILA.app/Contents/MacOS/Total War ATTILA"),
        "selected_packs": [str(p) for p in packs], "lua_winner_count": len(lua),
        "packs": [{"order": p["order"], "source": str(p["source"]), "content_name": p["content_name"],
                   "overlay_name": p["overlay_name"], "repair_count": len(p["repairs"]),
                   "repairs": [{"path": r["entry"].relative_path, "reason": r["reason"]} for r in p["repairs"]]}
                  for p in plan],
    }
    print(json.dumps(report, indent=2))


def source_record(pack: Path, pack_type: int,
                  progress: Callable[[str], None] | None = None) -> dict:
    stat = pack.stat()
    digest = sha256_path_with_progress(pack, progress) if progress else sha256_path(pack)
    after = pack.stat()
    if (after.st_size != stat.st_size or after.st_mtime_ns != stat.st_mtime_ns or
            after.st_dev != stat.st_dev or after.st_ino != stat.st_ino or after.st_ctime_ns != stat.st_ctime_ns):
        raise ToolError(f"Workshop source changed while it was being hashed: {pack}")
    return {"name": pack.name, "path": str(pack), "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns, "ctime_ns": stat.st_ctime_ns, "device": stat.st_dev, "inode": stat.st_ino,
            "sha256": digest, "pack_type": pack_type,
            "optional": pack.name.casefold() not in {name.casefold() for _, name in CANONICAL_PACKS}}


def refresh_optional_sources(state: dict) -> list[str]:
    """Add installed Workshop submods to the launcher's selectable set.

    Feral keeps disabled Workshop entries in its preferences, but a newly
    subscribed pack may not appear there until Feral's own launcher has seen
    it.  Use the immutable Workshop inventory as the discovery source and use
    Feral's records only for deterministic preference order where available.
    This makes newly downloaded packs selectable without enabling them in
    Feral or modifying the Workshop file.
    """
    game_root = Path(state["game_root"])
    inventory = inventory_packs(game_root)
    existing = {record["name"].casefold() for record in state.get("source_packs", [])}
    canonical = {name.casefold() for _, name in CANONICAL_PACKS}
    added: list[str] = []
    feral_records = feral_mod_records()
    preference_order = {record["name"].casefold(): record["order"] for record in feral_records}
    candidates: list[tuple[int, str, Path]] = []
    for key, matches in inventory.items():
        if key in existing or key in canonical or len(matches) != 1:
            continue
        candidates.append((preference_order.get(key, 1_000_000), key, matches[0]))
    for _, key, pack in sorted(candidates, key=lambda item: (item[0], item[1])):
        name = pack.name
        key = name.casefold()
        metadata, _ = read_pack(pack)
        if metadata["pack_type"] not in (3, 4):
            continue
        state.setdefault("source_packs", []).append(source_record(pack, metadata["pack_type"]))
        existing.add(key)
        added.append(name)
    # Keep a separate, user-controlled order for optional packs.  Newly
    # discovered Workshop content is appended instead of silently changing
    # the priority of packs the user has already arranged.
    if added:
        if "optional_load_order" in state:
            current = list(state.get("optional_load_order") or [])
        else:
            added_keys = {name.casefold() for name in added}
            current = [record["name"] for record in state["source_packs"]
                       if record.get("optional") and record["name"].casefold() not in added_keys]
        known = {name.casefold() for name in current}
        for name in added:
            if name.casefold() not in known:
                current.append(name)
                known.add(name.casefold())
        state["optional_load_order"] = current
    return added


def profile_key(records: list[dict], compatibility_revision: str = PROFILE_COMPATIBILITY_REVISION) -> str:
    value = {
        "compatibility_revision": compatibility_revision,
        "sources": [{"name": item["name"], "sha256": item["sha256"]} for item in records],
    }
    return sha256_bytes(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())[:20]


def apply_lua_compatibility(relative_path: str, data: bytes) -> tuple[bytes, list[str]]:
    """Apply narrowly-scoped, reversible Feral UI compatibility edits.

    Feral's scaled frontend turns the implicit ``resize children=true`` on the
    MK1212 faction-details parent into a severe horizontal compression.  Keep
    the requested parent bounds while preserving the authored child bounds.
    """
    relative_folded = relative_path.casefold()
    if relative_folded == "lua_scripts/frontend_disclaimer.lua":
        # This entire frontend file exists to offer/run the Windows helper.
        # No other MK1212 Lua calls its functions.  The native patch is applied
        # before the game starts, so do not register its events or create a UI.
        if sha256_bytes(data) != "34cca8fb4cee6d0a53c5b1a78b3a2ab60214f3d9c2a58caf33610b6473908b4d":
            raise ToolError("unexpected MK1212 frontend disclaimer script; refusing an unsafe replacement")
        return b"-- macOS: native ten-slot support needs no Windows helper prompt.\n", [
            "disabled the Windows-only frontend executable prompt and its listeners",
        ]
    if relative_folded == "campaigns/main_attila/mk1212_slots.lua":
        if sha256_bytes(data) != "6baa1d7dc93d0ad4fdf38308d91fb6cdd7fa9851ac44344809368ab9ec64cda5":
            raise ToolError("unexpected MK1212 campaign slot script; refusing an unsafe replacement")
        # The original file implements only the Windows executable prompt.
        # mk1212_start.lua calls Add_MK1212_Slots_Listeners(), so retain that
        # entry point. The separate native library supplies ten functional
        # slots; this script only hides the obsolete layout-owned button.
        return b'''-- MK1212 macOS: the native runtime patch supplies ten settlement slots.
-- Keep the original listener entry point without constructing the Windows UI.
function Add_MK1212_Slots_Listeners()
    cm:add_listener("MK1212_Hide_Windows_Button_OnPanel", "PanelOpenedCampaign", true,
        function(context) cm:add_time_trigger("MK1212_Hide_Windows_Button", 0.1) end, true);
    cm:add_listener("MK1212_Hide_Windows_Button_OnSettlement", "SettlementSelected", true,
        function(context) cm:add_time_trigger("MK1212_Hide_Windows_Button", 0.1) end, true);
    cm:add_listener("MK1212_Hide_Windows_Button_OnTimer", "TimeTrigger",
        function(context) return context.string == "MK1212_Hide_Windows_Button" end,
        function(context)
            local root = cm:ui_root();
            local panel_found = root:Find("main_settlement_panel");
            if panel_found then
                local panel = UIComponent(panel_found);
                if panel:Visible() then
                    local button_found = panel:Find("button_disclaimer");
                    if button_found then
                        UIComponent(button_found):SetVisible(false);
                    end
                end
            end
        end, true);
end
''', ["removed the Windows-only slot dialog and click handler; hide its layout button on settlement events"]
    if relative_folded == "campaigns/main_attila/mk1212_change_capital.lua":
        if sha256_bytes(data) != "7d373cac86abc7fa65ab32fdd1bca35a94c8c23e71f1ea32598b4c65f53a9dfc":
            raise ToolError("unexpected MK1212 change-capital script; refusing an unsafe replacement")
        # The original file implements only a Windows helper: confirming its
        # prompt autosaves, writes faction_capital_change.exe and its .config
        # into the working directory, runs it with os.execute and quick-loads
        # three seconds later.  On macOS the helper cannot run, so the capital
        # never changes, two Windows files are left in TotalWarAttilaData and
        # the campaign reloads.  scripting.lua loads this file and
        # mk1212_start.lua calls Add_MK1212_Change_Capital_Listeners(), so keep
        # that entry point and only keep the script-owned button hidden.
        return b'''-- MK1212 macOS: changing capital needs a Windows-only helper executable.
-- Keep the original listener entry point without the prompt, dropper or reload.
function Add_MK1212_Change_Capital_Listeners()
    cm:add_listener("MK1212_Hide_Change_Capital_OnPanel", "PanelOpenedCampaign", true,
        function(context) cm:add_time_trigger("MK1212_Hide_Change_Capital", 0.1) end, true);
    cm:add_listener("MK1212_Hide_Change_Capital_OnSettlement", "SettlementSelected", true,
        function(context) cm:add_time_trigger("MK1212_Hide_Change_Capital", 0.1) end, true);
    cm:add_listener("MK1212_Hide_Change_Capital_OnTimer", "TimeTrigger",
        function(context) return context.string == "MK1212_Hide_Change_Capital" end,
        function(context)
            local root = cm:ui_root();
            local panel_found = root:Find("main_settlement_panel");
            if panel_found then
                local button_found = UIComponent(panel_found):Find("button_change_capital");
                if button_found then
                    UIComponent(button_found):SetVisible(false);
                end
            end
        end, true);
end
''', ["removed the Windows-only change-capital prompt, executable dropper and quick-load; hide its button"]
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    if relative_folded == "lua_scripts/frontend_cb_crash_fix.lua":
        # CheckPreferences() builds Windows %APPDATA% paths.  On macOS
        # os.getenv("APPDATA") is nil, so the concatenation raises inside the
        # first frontend UICreated listener.  Feral keeps these preference
        # files in its own VFS, which this Windows cleanup never reaches.
        cb_old = b"function CheckPreferences()" + newline
        cb_new = (cb_old + b'\tif not os.getenv("APPDATA") then return end '
                  b"-- macOS: no %APPDATA%; skip the Windows-only cleanup." + newline)
        if data.count(cb_old) != 1 or data.count(b'os.getenv("APPDATA")') != 2:
            raise ToolError("unexpected MK1212 custom-battle preferences script; refusing a partial Lua compatibility edit")
        return data.replace(cb_old, cb_new), [
            "skipped the Windows-only preferences cleanup when APPDATA is unset",
        ]
    if relative_folded == "campaigns/main_attila/ironman/ironman.lua":
        # Rename_Save_Ironman() renames auto_save.save in %APPDATA%; with
        # APPDATA unset the concatenation raises and Ironman saves are never
        # renamed.  Use Feral's save folder under the real home directory.
        # The launcher's isolated home links VFS/User to that same folder.
        ironman_old = (b'\t\tlocal save_path = os.getenv("APPDATA")..'
                       b'[[\\The Creative Assembly\\Attila\\save_games\\]];' + newline)
        ironman_new = newline.join([
            b"\t\tlocal save_path;",
            b'\t\tif os.getenv("APPDATA") then',
            b'\t\t\tsave_path = os.getenv("APPDATA")..[[\\The Creative Assembly\\Attila\\save_games\\]];',
            b'\t\telseif os.getenv("HOME") then -- macOS: Feral keeps saves in its VFS.',
            b'\t\t\tsave_path = os.getenv("HOME").."/Library/Application Support/Feral Interactive/'
            b'Total War ATTILA/VFS/User/AppData/Roaming/The Creative Assembly/Attila/save_games/";',
            b"\t\telse",
            b"\t\t\treturn;",
            b"\t\tend",
            b"",
        ])
        if data.count(ironman_old) != 1:
            raise ToolError("unexpected MK1212 Ironman script; refusing a partial Lua compatibility edit")
        return data.replace(ironman_old, ironman_new), [
            "renamed Ironman saves in Feral's save folder when APPDATA is unset",
        ]

    if relative_folded != "lua_scripts/frontend_scripted.lua":
        return data, []

    faction_old = b"faction_details_parent_uic:Resize(436, 616);"
    faction_new = b"faction_details_parent_uic:Resize(436, 616, false);"
    faction_occurrences = data.count(faction_old)
    if faction_occurrences not in (0, 2):
        raise ToolError(
            "unexpected MK1212 faction layout script shape; refusing a partial Lua compatibility edit"
        )

    popup_old = (
        b"popup_menu_uic:Resize((225 * num_columns), (30 * max_rows) + 12);\n"
        b"\t\t\t\t\t\t\t\t\t\t\t--popup_menu_uic:SetMoveable(true);\n"
        b"\t\t\t\t\t\t\t\t\t\t\t--popup_menu_uic:MoveTo(popup_menuX - ((boundsX * num_columns) / 2), popup_menuY);\n"
        b"\t\t\t\t\t\t\t\t\t\t\t--popup_menu_uic:SetMoveable(false);\n"
        b"\n"
        b"\t\t\t\t\t\t\t\t\t\t\tpopup_listX, popup_listY = popup_list_uic:Position(); -- Reset pos."
    )
    popup_new = (
        b"popup_menu_uic:Resize((225 * num_columns), (30 * max_rows) + 12, false);\n"
        b"\t\t\t\t\t\t\t\t\t\t\t-- Keep the pre-resize popup-list origin on Feral."
    )
    popup_occurrences = data.count(popup_old)
    if popup_occurrences not in (0, 1):
        raise ToolError(
            "unexpected MK1212 custom-battle popup script shape; refusing a partial Lua compatibility edit"
        )

    hide_start_old = (
        b"if popup_menu_uic and popup_menu_uic:Visible() then\n"
        b"\t\t\t\t\t\t\ttm:callback("
    )
    hide_start_new = (
        b"if popup_menu_uic and popup_menu_uic:Visible() then\n"
        b"\t\t\t\t\t\t\tpopup_list_uic:SetVisible(false);\n"
        b"\t\t\t\t\t\t\ttm:callback("
    )
    hide_end_old = (
        b"uic:SetMoveable(false);\n"
        b"\t\t\t\t\t\t\t\t\t\t\t\tuic:SetVisible(true);\n"
        b"\t\t\t\t\t\t\t\t\t\t\tend"
    )
    hide_end_new = (
        b"uic:SetMoveable(false);\n"
        b"\t\t\t\t\t\t\t\t\t\t\t\tuic:SetVisible(true);\n"
        b"\t\t\t\t\t\t\t\t\t\t\tend\n"
        b"\t\t\t\t\t\t\t\t\t\t\tpopup_list_uic:SetVisible(true);"
    )
    hide_counts = (data.count(hide_start_old), data.count(hide_end_old))
    if (popup_occurrences, *hide_counts) not in ((0, 0, 0), (1, 1, 1)):
        raise ToolError(
            "unexpected MK1212 custom-battle visibility script shape; refusing a partial Lua compatibility edit"
        )

    repairs = []
    if faction_occurrences:
        data = data.replace(faction_old, faction_new)
        repairs.append("preserved faction-details child bounds during two parent resizes")
    if popup_occurrences:
        data = data.replace(popup_old, popup_new)
        data = data.replace(hide_start_old, hide_start_new)
        data = data.replace(hide_end_old, hide_end_new)
        repairs.append(
            "preserved custom-battle faction-popup geometry and hid its entries during delayed arrangement"
        )
    return data, repairs


def profile_cache_path(profile: dict, record: dict) -> Path:
    return safe_destination(Path(profile["cache_dir"]), record["cache_relative_path"])


def verify_profile(profile: dict) -> list[str]:
    failures = []
    for record in profile["files"]:
        path = profile_cache_path(profile, record)
        if not path.is_file() or path.stat().st_size != record["size"]:
            failures.append(f"missing or wrong cache size: {path}")
            continue
        if record["kind"] == "content_pack":
            if quick_fingerprint(path) != record["quick_fingerprint"]:
                failures.append(f"cache fingerprint mismatch: {path}")
            elif read_pack(path)[0]["pack_type"] != 4:
                failures.append(f"cached content pack is not type 4: {path}")
        elif sha256_path(path) != record["sha256"]:
            failures.append(f"cache hash mismatch: {path}")
    used = profile["used_mods"]
    used_path = safe_destination(Path(profile["cache_dir"]), used["cache_relative_path"])
    if not used_path.is_file() or sha256_path(used_path) != used["sha256"]:
        failures.append(f"cached used_mods.txt mismatch: {used_path}")
    return failures


def build_profile_cache(state_dir: Path, game_root: Path, records: list[dict],
                        prepared: tuple[list[dict], dict[str, tuple[Path, PackEntry]]] | None = None,
                        progress: Callable[[str], None] | None = None) -> dict:
    key = profile_key(records)
    cache_root = game_root / "TotalWarAttilaData/.mk1212-cache/profiles"
    profile_dir = cache_root / key
    if profile_dir.exists():
        raise ToolError(f"unledgered profile cache already exists: {profile_dir}")
    cache_root.mkdir(parents=True, exist_ok=True)
    staging = cache_root / f".{key}.building-{os.getpid()}"
    if staging.exists():
        raise ToolError(f"stale profile staging directory exists: {staging}")
    packs = [Path(record["path"]) for record in records]
    if progress:
        progress(f"Inspecting {len(packs)} packs for the {key} cache profile")
    plan, lua_winners = prepared if prepared is not None else plan_compatibility(game_root, packs)
    staging.mkdir()
    profile = {"key": key, "created_at": utc_now(), "cache_dir": str(profile_dir),
               "dds_audit": [item.get("dds_audit", {}) for item in plan],
               "pack_names": [record["name"] for record in records], "source_packs": records,
               "compatibility_revision": PROFILE_COMPATIBILITY_REVISION,
               "files": [], "dds_repairs": [], "lua_repairs": [],
               "lua_count": len(lua_winners), "used_mods": None}
    try:
        pack_dir = staging / "packs"
        pack_dir.mkdir()
        for index, item in enumerate(plan, start=1):
            source = item["source"]
            if progress:
                progress(f"Cloning pack {index}/{len(plan)}: {source.name}")
            content = pack_dir / item["content_name"]
            write_content_clone(source, content, item["metadata"], item["entries"], item["repairs"])
            os.chmod(content, 0o444)
            profile["files"].append({"kind": "content_pack", "cache_relative_path": f"packs/{content.name}",
                                     "relative_path": content.name, "size": content.stat().st_size,
                                     "quick_fingerprint": quick_fingerprint(content), "source": str(source),
                                     "pack_order": item["order"]})
            if item["repairs"]:
                overlay = pack_dir / item["overlay_name"]
                write_overlay(overlay, item["repairs"], item["metadata"]["index_timestamp"])
                os.chmod(overlay, 0o444)
                profile["files"].append({"kind": "repair_pack", "cache_relative_path": f"packs/{overlay.name}",
                                         "relative_path": overlay.name, "size": overlay.stat().st_size,
                                         "sha256": sha256_path(overlay), "pack_order": item["order"]})
                for repair in item["repairs"]:
                    profile["dds_repairs"].append({"source_pack": str(source),
                                                   "path": repair["entry"].relative_path,
                                                   "reason": repair["reason"],
                                                   "winning_order": repair["winning_order"],
                                                   "disabled_path": repair["disabled_path"]})
        for index, (_, (source, entry)) in enumerate(sorted(lua_winners.items()), start=1):
            if progress and (index == 1 or index % 25 == 0 or index == len(lua_winners)):
                progress(f"Extracting winning Lua files: {index}/{len(lua_winners)}")
            destination = safe_destination(staging / "lua", entry.relative_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as stream:
                data = read_entry(stream, entry)
            data, lua_repairs = apply_lua_compatibility(entry.relative_path, data)
            for reason in lua_repairs:
                profile["lua_repairs"].append({"source_pack": str(source),
                                               "path": entry.relative_path,
                                               "reason": reason})
            destination.write_bytes(data)
            os.chmod(destination, 0o444)
            profile["files"].append({"kind": "lua", "cache_relative_path": f"lua/{entry.relative_path}",
                                     "relative_path": entry.relative_path, "size": len(data),
                                     "sha256": sha256_bytes(data), "source": str(source)})
        used_data = used_mods_text(packs)
        used_path = staging / "used_mods.txt"
        used_path.write_bytes(used_data)
        os.chmod(used_path, 0o444)
        profile["used_mods"] = {"cache_relative_path": "used_mods.txt", "size": len(used_data),
                                "sha256": sha256_bytes(used_data)}
        failures = verify_profile(dict(profile, cache_dir=str(staging)))
        if failures:
            raise ToolError("staged cache verification failed: " + failures[0])
        if any(not source_matches(record) for record in records):
            raise ToolError("Workshop files changed during cache preparation. Retry when Steam finishes updating.")
        save_json(staging / "profile.json", profile)
        os.replace(staging, profile_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if progress:
        progress(f"Cache profile {key} is complete and verified")
    return profile


def records_for_names(state: dict, names: list[str]) -> list[dict]:
    by_name = {record["name"].casefold(): record for record in state["source_packs"]}
    missing = [name for name in names if name.casefold() not in by_name]
    if missing:
        raise ToolError("profile sources are missing: " + ", ".join(missing))
    return [by_name[name.casefold()] for name in names]


def ensure_profile(
    state_dir: Path,
    state: dict,
    names: list[str],
    progress: Callable[[str], None] | None = None,
) -> dict:
    records = records_for_names(state, names)
    key = profile_key(records)
    cached = state.get("profiles", {}).get(key)
    if cached is not None:
        failures = verify_profile(cached)
        if failures:
            raise ToolError("profile cache verification failed:\n  " + "\n  ".join(failures))
        return cached
    profile = build_profile_cache(
        state_dir, Path(state["game_root"]), records, progress=progress,
    )
    state.setdefault("profiles", {})[key] = profile
    save_json(state_dir / "state.json", state)
    return profile


def active_file_matches(path: Path, record: dict) -> bool:
    if not path.is_file() or path.stat().st_size != record["size"]:
        return False
    if record["kind"] == "content_pack":
        return quick_fingerprint(path) == record["quick_fingerprint"]
    return sha256_path(path) == record["sha256"]


def remove_empty_parents(path: Path, stop: Path) -> None:
    parent = path.parent
    while parent != stop and stop in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def deactivate_profile(state_dir: Path, state: dict, activation: dict) -> None:
    if game_running():
        raise ToolError("ATTILA is still running; transient compatibility cleanup is refused")
    data_root = Path(state["data_root"])
    manifest = Path(state["manifest"])
    backup = manifest_backup(manifest, state_dir, "deactivate")
    names = {record["relative_path"] for record in activation["files"]}
    current = manifest.read_bytes()
    updated = replace_manifest_entries(current, names, [])
    atomic_write_like(manifest, updated)
    recovery_root = Path(state["cache_root"]) / "recovery" / activation["id"]
    recovered = []
    for record in reversed(activation["files"]):
        path = safe_destination(data_root, record["relative_path"])
        if not path.exists():
            continue
        if active_file_matches(path, record):
            path.unlink()
        else:
            recovery = safe_destination(recovery_root, record["relative_path"])
            recovery.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, recovery)
            recovered.append(str(recovery))
        remove_empty_parents(path, data_root)
    used = Path(activation["used_mods_path"])
    if used.exists():
        if used.is_file() and sha256_path(used) == activation["used_mods_sha256"]:
            used.unlink()
        else:
            recovery = recovery_root / "used_mods.txt"
            recovery.parent.mkdir(parents=True, exist_ok=True)
            os.replace(used, recovery)
            recovered.append(str(recovery))
    activation["status"] = "deactivated"
    activation["deactivated_at"] = utc_now()
    activation["deactivate_manifest_backup"] = backup
    activation["manifest_after_deactivate_sha256"] = sha256_bytes(updated)
    activation["recovered_changed_files"] = recovered
    history = state_dir / "activation-history" / f"{activation['id']}.json"
    save_json(history, activation)
    (state_dir / "activation.json").unlink(missing_ok=True)


def recover_stale_activation(state_dir: Path, state: dict) -> None:
    path = state_dir / "activation.json"
    if not path.is_file():
        return
    activation = json.loads(path.read_text())
    if game_running():
        raise ToolError("an active transient profile already owns the running ATTILA process")
    deactivate_profile(state_dir, state, activation)
    print("Recovered and removed a stale transient compatibility activation.")


def activate_profile(state_dir: Path, state: dict, profile: dict) -> dict:
    if game_running():
        raise ToolError("ATTILA is already running; transient activation is refused")
    data_root = Path(state["data_root"])
    manifest = Path(state["manifest"])
    used_path = Path(state["game_root"]) / "TotalWarAttilaData/used_mods.txt"
    destinations = [(record, safe_destination(data_root, record["relative_path"]))
                    for record in profile["files"]]
    collisions = [str(path) for _, path in destinations if path.exists()]
    if used_path.exists():
        collisions.append(str(used_path))
    if collisions:
        raise ToolError("transient activation would overwrite existing files: " + ", ".join(collisions[:8]))
    backup = manifest_backup(manifest, state_dir, "activate")
    activation_id = datetime.now().strftime("%Y%m%dT%H%M%S") + f"-{os.getpid()}"
    activation = {"schema": 1, "id": activation_id, "status": "activating", "created_at": utc_now(),
                  "profile_key": profile["key"], "pack_names": profile["pack_names"],
                  "manifest_backup": backup, "files": profile["files"],
                  "used_mods_path": str(used_path),
                  "used_mods_sha256": profile["used_mods"]["sha256"]}
    save_json(state_dir / "activation.json", activation)
    try:
        for record, destination in destinations:
            cache = profile_cache_path(profile, record)
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.link(cache, destination)
        cached_used = safe_destination(Path(profile["cache_dir"]), profile["used_mods"]["cache_relative_path"])
        os.link(cached_used, used_path)
        additions = [(record["relative_path"], record["size"]) for record in profile["files"]]
        updated = replace_manifest_entries(manifest.read_bytes(), set(), additions)
        atomic_write_like(manifest, updated)
        activation["status"] = "active"
        activation["activated_at"] = utc_now()
        activation["manifest_active_sha256"] = sha256_bytes(updated)
        save_json(state_dir / "activation.json", activation)
        return activation
    except BaseException:
        if not game_running():
            deactivate_profile(state_dir, state, activation)
        raise


def optional_pack_names(state: dict) -> list[str]:
    return [record["name"] for record in state["source_packs"] if record.get("optional")]


def optional_load_order(state: dict) -> list[str]:
    """Return all installed optional packs in the user's persisted order.

    Older state files have no explicit order.  In that case the source-pack
    order is the compatibility-preserving fallback, and missing/new packs are
    appended deterministically.
    """
    available = optional_pack_names(state)
    by_key = {name.casefold(): name for name in available}
    result: list[str] = []
    seen: set[str] = set()
    for name in state.get("optional_load_order", []):
        key = str(name).casefold()
        if key in by_key and key not in seen:
            result.append(by_key[key])
            seen.add(key)
    for name in available:
        key = name.casefold()
        if key not in seen:
            result.append(name)
            seen.add(key)
    return result


def selected_names(state: dict, optionals: list[str]) -> list[str]:
    enabled = {name.casefold() for name in optionals}
    # MK1212's own pack-checker expects optional utilities above the required
    # core packs.  Preserve the user's explicit optional priority while
    # keeping the source-order fallback for older state files.
    optional = [name for name in optional_load_order(state) if name.casefold() in enabled]
    core = [record["name"] for record in state["source_packs"] if not record.get("optional")]
    return optional + core


LAUNCHER_HELP = """Using the MK1212 macOS Launcher

1. Check each optional submod you want to use.

2. Drag submods into priority order. The top row has highest priority, matching the ordering shown by Feral's launcher. Core MK1212 packs are included automatically and do not appear in this list.

3. Click Launch. The first launch of a new combination can take a little longer while its compatibility cache is prepared.

4. Feral's Total War: ATTILA launcher will appear next. Do not enable any mods there. Leave every mod unchecked and start the game normally. This launcher has already activated the selected MK1212 packs and submods in the correct order.

Launcher Updates

Click Check for Updates in the top right to compare your launcher with the latest GitHub release. Choose Download Update to open the disk image in your browser. Quit the launcher before running the installer.

ATTILA Updates

This launcher deliberately supports only Feral ATTILA 1.6.1 build 480285.103778. If Steam or Feral changes the ATTILA executable, the launcher stops before enabling mods or applying the ten-slot patch and asks you to check for a newer launcher version. This is a safety measure and does not mean your game installation is damaged.

Clear Cache

Clear Cache deletes the entire launcher cache to free disk space, including saved recovery files. Your submod choices are kept. Rebuild Cache or Launch recreates the needed files.

Rebuild Cache

When installed Workshop packs change, the launcher refreshes the cache automatically after you confirm your selection. Let Steam finish downloading before launching. Use Rebuild Cache for troubleshooting if the game still shows the wrong content. It recreates the launcher’s cache and leaves Workshop downloads unchanged.

Cancelling this window does not launch ATTILA.
"""


def launcher_gui_path() -> Path:
    source = Path(__file__).resolve()
    candidates = [
        source.with_name("MK1212 Launcher UI.app") / "Contents/MacOS/mk1212-launcher-gui",
        source.with_name("mk1212-launcher-gui"),
        source.parents[1] / "build/mk1212-launcher-gui",
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise ToolError("the native launcher window helper is missing; reinstall the launcher")


def launcher_gui_app(gui_executable: Path) -> Path | None:
    return next((parent for parent in gui_executable.parents
                 if parent.suffix.casefold() == ".app"), None)


def executable_error_presentation(exc: ToolError) -> dict[str, str]:
    if isinstance(exc, UnsupportedGameExecutableError):
        return {
            "title": "ATTILA has been updated",
            "message": (
                f"This version of MK1212 Mac Launcher has only been tested with "
                f"{SUPPORTED_RUNTIME_DESCRIPTION}.\n\n"
                "Your ATTILA executable has changed, so the launcher stopped rather than "
                "applying an untested compatibility patch.\n\n"
                "Check for a newer version of MK1212 Mac Launcher.\n\n"
                "Your game installation has not been modified."
            ),
            "detail": f"Detected executable SHA-256: {exc.detected_sha256}",
        }
    if isinstance(exc, MissingGameExecutableError):
        return {
            "title": "ATTILA could not be found",
            "message": (
                "The launcher could not find the Feral ATTILA executable where Steam "
                "reported the game installation.\n\n"
                "Verify or reinstall Total War: ATTILA in Steam, then try again.\n\n"
                "No compatibility patch was applied."
            ),
            "detail": f"Expected executable: {exc.path}",
        }
    raise TypeError(f"no native executable-error presentation for {type(exc).__name__}")


def show_native_error(title: str, message: str, detail: str = "") -> None:
    config = json.dumps({
        "mode": "error", "items": [], "actionLabel": "OK", "helpText": "",
        "status": None, "errorTitle": title, "errorMessage": message,
        "errorDetail": detail,
    })
    gui_executable = launcher_gui_path()
    gui_app = launcher_gui_app(gui_executable)
    if gui_app is not None:
        with tempfile.TemporaryDirectory(prefix="mk1212-launcher-error-") as directory:
            config_path = Path(directory) / "config.json"
            config_path.write_text(config, encoding="utf-8")
            result = subprocess.run(
                ["/usr/bin/open", "-n", "-W", str(gui_app), "--args",
                 "--config", str(config_path)],
                capture_output=True, text=True,
            )
    else:
        result = subprocess.run([str(gui_executable), config], capture_output=True, text=True)
    if result.returncode != 0:
        raise ToolError("launcher error window failed: " + result.stderr.strip())


def show_executable_compatibility_error(exc: ToolError) -> None:
    presentation = executable_error_presentation(exc)
    try:
        show_native_error(**presentation)
    except ToolError as ui_exc:
        raise ToolError(f"{exc}; additionally, the native error window failed: {ui_exc}") from exc
    raise NativeErrorDisplayed(str(exc)) from exc


def choose_optional_packs(state: dict, action_label: str = "Launch",
                          status: str | None = None) -> dict | None:
    optionals = optional_load_order(state)
    current = {name.casefold() for name in state.get("selected_optional_packs", optionals)}
    items = [{"name": name, "selected": name.casefold() in current} for name in optionals]
    config = json.dumps({"items": items, "actionLabel": action_label,
                         "helpText": LAUNCHER_HELP, "status": status,
                         "showSplash": action_label == "Launch" and status is None})
    gui_executable = launcher_gui_path()
    gui_app = launcher_gui_app(gui_executable)
    if gui_app is not None:
        with tempfile.TemporaryDirectory(prefix="mk1212-launcher-ui-") as directory:
            exchange = Path(directory)
            config_path = exchange / "config.json"
            result_path = exchange / "result.json"
            config_path.write_text(config, encoding="utf-8")
            result = subprocess.run(
                ["/usr/bin/open", "-n", "-W", str(gui_app), "--args",
                 "--config", str(config_path), "--result", str(result_path)],
                capture_output=True, text=True,
            )
            if result.returncode != 0:
                raise ToolError("launcher window failed: " + result.stderr.strip())
            if not result_path.is_file():
                raise ToolError("launcher window closed without returning a selection")
            value = result_path.read_text(encoding="utf-8").strip()
    else:
        # Source-tree development builds are standalone executables.
        result = subprocess.run([str(gui_executable), config], capture_output=True, text=True)
        if result.returncode != 0:
            raise ToolError("launcher window failed: " + result.stderr.strip())
        value = result.stdout.strip()
    try:
        picked = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ToolError(f"launcher window returned invalid data: {value!r}") from exc
    if not isinstance(picked, dict) or picked.get("action") not in ("confirm", "rebuild", "clear", "cancel") \
            or not isinstance(picked.get("selected"), list) or not isinstance(picked.get("order"), list):
        raise ToolError("launcher window returned an invalid selection")
    order = picked["order"]
    selected = picked["selected"]
    if (len(order) != len(optionals) or {str(item).casefold() for item in order} !=
            {name.casefold() for name in optionals} or
            any(item not in order for item in selected) or
            len({str(item).casefold() for item in selected}) != len(selected)):
        raise ToolError("launcher window returned an invalid order or selection")
    canonical = {name.casefold(): name for name in optionals}
    order = [canonical[str(name).casefold()] for name in order]
    selected_set = {str(name).casefold() for name in selected}
    if picked["action"] == "cancel":
        return None
    return {"action": picked["action"],
            "selected": [name for name in order if name.casefold() in selected_set],
            "order": order}


def start_rebuild_progress_window(
    state_dir: Path,
    title: str = "Rebuilding compatibility cache",
    detail: str = "This can take a few minutes. Please leave the launcher open.",
) -> Path:
    """Launch a non-blocking foreground progress window and return its done file."""
    progress_path = state_dir / "rebuild-progress.json"
    done_path = state_dir / "rebuild-progress-ui-done.json"
    config_path = state_dir / "rebuild-progress-ui-config.json"
    result_path = state_dir / "rebuild-progress-ui-result.json"
    done_path.unlink(missing_ok=True)
    result_path.unlink(missing_ok=True)
    save_json(config_path, {
        "mode": "progress", "items": [], "actionLabel": "Launch",
        "helpText": "", "status": None,
        "progressPath": str(progress_path), "donePath": str(done_path),
        "progressTitle": title, "progressDetail": detail,
    })
    gui_executable = launcher_gui_path()
    gui_app = launcher_gui_app(gui_executable)
    if gui_app is not None:
        result = subprocess.run(
            ["/usr/bin/open", "-n", str(gui_app), "--args",
             "--config", str(config_path), "--result", str(result_path)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise ToolError("cache progress window failed: " + result.stderr.strip())
    else:
        subprocess.Popen(
            [str(gui_executable), config_path.read_text(encoding="utf-8")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    return done_path


def install_command(args: argparse.Namespace) -> None:
    if game_running():
        raise ToolError("ATTILA is running; installation is refused")
    state_dir = Path(args.state_dir).expanduser().resolve()
    report_rebuild_progress(state_dir, "Locating ATTILA and installed Workshop packs")
    game_root = discover_game_root(args.game_root)
    data_root = game_root / "TotalWarAttilaData/data"
    manifest = game_root / "TotalWarAttilaData/feral/en/manifest.txt"
    state_file = state_dir / "state.json"
    if (state_dir / "activation.json").exists():
        old = load_state(state_dir)
        recover_stale_activation(state_dir, old)
    if state_file.exists() and load_state(state_dir).get("status") == "prepared":
        if not cache_is_missing_and_inactive(state_dir, load_state(state_dir)):
            raise ToolError("launcher cache is already prepared; verify or uninstall it first")
    active = list(data_root.glob(f"{GENERATED_PREFIX}*"))
    if active:
        raise ToolError("persistent compatibility files are still active: " + ", ".join(p.name for p in active[:8]))
    cache_root = game_root / "TotalWarAttilaData/.mk1212-cache"
    if cache_root.exists():
        raise ToolError(f"unledgered compatibility cache already exists: {cache_root}")
    packs = selected_packs(game_root, args.profile, args.load_order_file)
    initial_stats = [pack.stat() for pack in packs]
    report_rebuild_progress(state_dir, f"Analyzing {len(packs)} installed mod packs")
    plan, lua_winners = plan_compatibility(game_root, packs)
    current_manifest = manifest.read_bytes()
    legacy_lua = [name for name, _ in parse_manifest(current_manifest) if name.casefold().endswith(".lua")]
    if legacy_lua:
        raise ToolError(f"loose-Lua manifest entries are already active ({len(legacy_lua)} found)")
    backup = manifest_backup(manifest, state_dir, "install")
    metadata_by_path = {str(item["source"]): item["metadata"] for item in plan}
    sources = [source_record(pack, metadata_by_path[str(pack)]["pack_type"]) for pack in packs]
    for before, record in zip(initial_stats, sources):
        if (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
                record["device"], record["inode"], record["mtime_ns"], record["ctime_ns"], record["size"]):
            raise ToolError("Workshop files changed during analysis. Retry when Steam finishes updating.")
    state = {"schema": 3, "tool_version": TOOL_VERSION, "status": "preparing", "created_at": utc_now(),
             "game_root": str(game_root), "data_root": str(data_root), "manifest": str(manifest),
             "cache_root": str(cache_root), "profile": args.profile,
             "load_order_file": ({"path": str(Path(args.load_order_file).expanduser().resolve()),
                                  "sha256": sha256_path(Path(args.load_order_file).expanduser().resolve())}
                                 if args.load_order_file else None),
             "manifest_backups": [backup], "source_packs": sources, "profiles": {},
             "selected_optional_packs": [item["name"] for item in sources if item["optional"]],
             "optional_load_order": [item["name"] for item in sources if item["optional"]]}
    state_dir.mkdir(parents=True, exist_ok=True)
    save_json(state_file, state)
    try:
        progress = lambda message: report_rebuild_progress(state_dir, message)
        full = build_profile_cache(state_dir, game_root, sources, (plan, lua_winners), progress)
        state["profiles"][full["key"]] = full
        state["default_profile_key"] = full["key"]
        core_records = [item for item in sources if not item["optional"]]
        if len(core_records) != len(sources):
            core = build_profile_cache(state_dir, game_root, core_records, progress=progress)
            state["profiles"][core["key"]] = core
            state["core_profile_key"] = core["key"]
        prepare_isolated_home(state_dir)
        state["status"] = "prepared"
        state["prepared_at"] = utc_now()
        save_json(state_file, state)
        report_rebuild_progress(state_dir, "Verifying the completed compatibility cache")
        verify_command(argparse.Namespace(state_dir=str(state_dir), quick=True, json=False))
    except BaseException:
        shutil.rmtree(cache_root, ignore_errors=True)
        state["status"] = "rolled_back"
        state["rolled_back_at"] = utc_now()
        save_json(state_file, state)
        raise
    full_files = len(full["files"])
    print(f"Prepared {len(state['profiles'])} transient profiles; default has {len(sources)} packs, "
          f"{full_files} cached files, {len(full['dds_repairs'])} DDS repairs, and {full['lua_count']} Lua files.")
    print(f"The live data tree and manifest remain vanilla while the launcher is not running.")
    print(f"Manifest backup: {backup['path']} ({backup['sha256']})")


def inactive_live_tree_failures(state: dict, manifest_names: Iterable[str]) -> list[str]:
    failures = []
    live_packs = list(Path(state["data_root"]).glob(f"{GENERATED_PREFIX}*"))
    if live_packs:
        failures.append("inactive launcher left generated packs in the live data tree")
    runtime_names = {record["relative_path"] for profile in state.get("profiles", {}).values()
                     for record in profile["files"]}
    leftovers = [name for name in runtime_names if safe_destination(Path(state["data_root"]), name).exists()]
    if leftovers:
        failures.append("inactive launcher left runtime files: " + ", ".join(leftovers[:8]))
    leaked_manifest = [name for name in runtime_names if name in manifest_names]
    if leaked_manifest:
        failures.append("inactive launcher left manifest entries: " + ", ".join(leaked_manifest[:8]))
    used = Path(state["game_root"]) / "TotalWarAttilaData/used_mods.txt"
    if used.exists():
        failures.append(f"inactive launcher left used_mods.txt: {used}")
    return failures


def cache_is_missing_and_inactive(state_dir: Path, state: dict) -> bool:
    """Recognize a missing generated cache without treating live files as disposable."""
    game_data = Path(state["game_root"]) / "TotalWarAttilaData"
    cache_root = Path(state["cache_root"])
    if (cache_root != game_data / ".mk1212-cache"
            or cache_root.is_symlink() or cache_root.exists()):
        return False
    if game_running() or os.path.lexists(state_dir / "activation.json"):
        raise ToolError("cannot recover a missing cache while ATTILA or a launcher activation is active")

    data_root = Path(state["data_root"])
    manifest = Path(state["manifest"])
    if data_root != game_data / "data" or not data_root.is_dir() or manifest != game_data / "feral/en/manifest.txt":
        raise ToolError("cannot recover a missing cache with unexpected ATTILA paths")
    manifest_names = {name for name, _ in parse_manifest(manifest.read_bytes())}
    failures = inactive_live_tree_failures(state, manifest_names)
    if any(name.casefold().startswith(GENERATED_PREFIX) or name.casefold().endswith(".lua")
           for name in manifest_names):
        failures.append("live manifest still contains generated packs or loose Lua")
    if failures:
        raise ToolError("cannot recover a missing cache while compatibility files are active:\n  " +
                        "\n  ".join(failures))
    return True


def verify_command(args: argparse.Namespace) -> None:
    state_dir = Path(args.state_dir).expanduser().resolve()
    state = load_state(state_dir)
    if state.get("status") != "prepared":
        raise ToolError(f"state is {state.get('status')!r}, not prepared")
    activation_path = state_dir / "activation.json"
    if activation_path.exists() and not game_running():
        recover_stale_activation(state_dir, state)
    failures = []
    cached_count = 0
    for profile in state.get("profiles", {}).values():
        cached_count += len(profile["files"])
        failures.extend(verify_profile(profile))
    changed_sources = []
    for record in state["source_packs"]:
        path = Path(record["path"])
        if not source_matches(record):
            changed_sources.append(str(path))
        elif not args.quick and sha256_path(path) != record["sha256"]:
            changed_sources.append(str(path))
    if changed_sources:
        failures.append("Workshop sources changed; rebuild required: " + ", ".join(changed_sources))
    native = state.get("native_slot_clone")
    if native is not None:
        clone_executable = Path(native.get("clone_executable", ""))
        source_executable = Path(native.get("source_executable", ""))
        if native.get("status") != "ready" or not clone_executable.is_file():
            failures.append("native ten-slot clone is missing or incomplete")
        else:
            try:
                data_link = native_clone_data_link_path(state_dir, state)
                if (data_link.resolve() != Path(state["data_root"]).resolve().parent
                        or (not data_link.is_symlink() and not data_link.is_dir())):
                    raise ToolError("native clone is missing its TotalWarAttilaData sibling link")
                with clone_executable.open("rb") as stream:
                    for patch in NATIVE_SLOT_PATCHES:
                        stream.seek(patch["file_offset"] - 4)
                        if stream.read(len(patch["after_context"])) != patch["after_context"]:
                            raise ToolError(f"native clone patch mismatch at 0x{patch['virtual_address']:x}")
                signed = subprocess.run(
                    ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(Path(native["clone_app"]))],
                    capture_output=True, text=True,
                )
                if signed.returncode != 0:
                    raise ToolError("native clone signature is invalid")
                if not source_executable.is_file() or sha256_path(source_executable) != native["source"]["sha256"]:
                    raise ToolError("original Feral executable changed; native clone rebuild required")
            except (OSError, KeyError, ToolError) as exc:
                failures.append(str(exc))
    active = activation_path.exists()
    manifest = Path(state["manifest"])
    manifest_map: dict[str, list[int]] = {}
    for name, size in parse_manifest(manifest.read_bytes()):
        manifest_map.setdefault(name, []).append(size)
    if active:
        activation = json.loads(activation_path.read_text())
        for record in activation["files"]:
            path = safe_destination(Path(state["data_root"]), record["relative_path"])
            if not active_file_matches(path, record):
                failures.append(f"active runtime file mismatch: {path}")
            if manifest_map.get(record["relative_path"], []) != [record["size"]]:
                failures.append(f"active manifest mismatch: {record['relative_path']}")
        used = Path(activation["used_mods_path"])
        if not used.is_file() or sha256_path(used) != activation["used_mods_sha256"]:
            failures.append(f"active used_mods.txt mismatch: {used}")
    else:
        failures.extend(inactive_live_tree_failures(state, manifest_map))
    result = {"ok": not failures, "failures": failures, "active": active,
              "profile_count": len(state.get("profiles", {})), "cached_file_count": cached_count,
              "source_count": len(state["source_packs"]), "manifest_sha256": sha256_path(manifest),
              "mode": "quick" if args.quick else "full"}
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    elif failures:
        raise ToolError("verification failed:\n  " + "\n  ".join(failures))
    else:
        location = "active transiently" if active else "inactive/vanilla"
        print(f"Verified {result['profile_count']} cached profiles, {result['source_count']} sources, "
              f"and the {location} live tree ({result['mode']}).")


def source_matches(record: dict) -> bool:
    path = Path(record["path"])
    if not path.is_file():
        return False
    stat = path.stat()
    return (stat.st_size == record["size"] and stat.st_mtime_ns == record["mtime_ns"]
            and stat.st_dev == record.get("device", stat.st_dev)
            and stat.st_ino == record.get("inode", stat.st_ino)
            and stat.st_ctime_ns == record.get("ctime_ns", stat.st_ctime_ns))


def changed_source_records(state: dict) -> list[dict]:
    return [record for record in state["source_packs"] if not source_matches(record)]


def load_resumable_orphan_profile(cache_root: Path, records: list[dict]) -> dict | None:
    """Reuse a complete profile left on disk before the state ledger was saved."""
    key = profile_key(records)
    profile_dir = cache_root / key
    if not profile_dir.exists() and not profile_dir.is_symlink():
        return None
    if profile_dir.is_symlink() or not profile_dir.is_dir():
        raise ToolError(f"unregistered cache path is not a normal directory; preserving it: {profile_dir}")
    profile_path = profile_dir / "profile.json"
    if not profile_path.is_file():
        raise ToolError(f"unregistered cache is incomplete and was preserved for inspection: {profile_dir}")
    try:
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError(f"unregistered cache metadata is unreadable and was preserved: {profile_path}") from exc

    source_fields = ("name", "path", "size", "mtime_ns", "sha256", "pack_type", "optional")
    expected_sources = [{field: record.get(field) for field in source_fields} for record in records]
    actual_sources = [{field: record.get(field) for field in source_fields}
                      for record in profile.get("source_packs", [])]
    if (profile.get("key") != key or profile.get("pack_names") != [r["name"] for r in records] or
            profile.get("compatibility_revision") != PROFILE_COMPATIBILITY_REVISION or
            actual_sources != expected_sources or
            Path(profile.get("cache_dir", "")).resolve() != profile_dir.resolve()):
        raise ToolError(f"unregistered cache does not match current sources; preserving it: {profile_dir}")
    failures = verify_profile(profile)
    if failures:
        raise ToolError("unregistered cache failed verification and was preserved:\n  " +
                        "\n  ".join(failures[:12]))
    return profile


def rebuild_profiles_for_current_sources(state_dir: Path, state: dict) -> None:
    """Refresh selected and core caches, reusing verified output after interruption."""
    progress = lambda message, notify=False: report_rebuild_progress(state_dir, message, notify)
    current_sources = state["source_packs"]
    progress(f"Checking {len(current_sources)} Workshop source files", notify=True)
    new_sources = []
    changed_count = 0
    for index, old_record in enumerate(current_sources, start=1):
        path = Path(old_record["path"])
        if not path.is_file():
            raise ToolError(f"Workshop source is missing; resubscribe before rebuilding: {path}")
        if source_matches(old_record) and "ctime_ns" in old_record:
            new_sources.append(dict(old_record))
            progress(f"Workshop sources checked: {index}/{len(current_sources)} ({path.name} unchanged)")
            continue
        changed_count += 1
        progress(f"Hashing updated Workshop source {changed_count}: {path.name}", notify=True)
        metadata, _ = read_pack(path)
        if metadata["pack_type"] not in (3, 4):
            raise ToolError(f"updated Workshop source has unsupported pack type: {path}")
        new_sources.append(source_record(
            path, metadata["pack_type"],
            progress=lambda detail, name=path.name: progress(
                f"{name}: {detail}",
                notify=any(detail.endswith(f": {percent}%") for percent in (25, 50, 75, 100)),
            ),
        ))

    if not changed_count:
        progress("No changed source files needed refreshing")
    names = selected_names(state, state.get("selected_optional_packs", optional_pack_names(state)))
    source_by_name = {record["name"].casefold(): record for record in new_sources}
    try:
        selected = [source_by_name[name.casefold()] for name in names]
        core = [record for record in new_sources if not record["optional"]]
    except KeyError as exc:
        raise ToolError(f"selected pack is missing from the source inventory: {exc.args[0]}") from exc

    profiles = dict(state.get("profiles", {}))
    cache_root = Path(state["game_root"]) / "TotalWarAttilaData/.mk1212-cache/profiles"

    def prepare(records: list[dict], label: str) -> dict:
        key = profile_key(records)
        cached = profiles.get(key)
        if cached is not None:
            progress(f"Verifying saved {label} cache", notify=True)
            failures = verify_profile(cached)
            if failures:
                raise ToolError("existing profile cache verification failed:\n  " +
                                "\n  ".join(failures[:12]))
            progress(f"Reused saved {label} cache")
            return cached
        orphan = load_resumable_orphan_profile(cache_root, records)
        if orphan is not None:
            progress(f"Resuming: found and verified completed {label} cache {key}", notify=True)
            profiles[key] = orphan
            return orphan
        progress(f"Building {label} compatibility cache {key}", notify=True)
        profile = build_profile_cache(
            state_dir, Path(state["game_root"]), records,
            progress=lambda message: progress(f"{label}: {message}"),
        )
        profiles[profile["key"]] = profile
        return profile

    try:
        selected_profile = prepare(selected, "selected")
        core_profile = prepare(core, "core")
        progress("Checking that Workshop packs stayed unchanged during the rebuild", notify=True)
        for index, record in enumerate(new_sources, start=1):
            path = Path(record["path"])
            if not source_matches(record):
                raise ToolError(f"Workshop source changed during rebuild; retry after it finishes updating: {path}")
            if index % 4 == 0 or index == len(new_sources):
                progress(f"Workshop stability check: {index}/{len(new_sources)}")

        updated = dict(state)
        updated["source_packs"] = new_sources
        updated["profiles"] = profiles
        updated["default_profile_key"] = selected_profile["key"]
        updated["core_profile_key"] = core_profile["key"]
        updated["rebuilt_at"] = utc_now()
        progress("Saving the refreshed cache ledger", notify=True)
        save_json(state_dir / "state.json", updated)
        state.clear()
        state.update(updated)
        progress("Workshop cache refresh complete", notify=True)
    except Exception as exc:
        progress(f"Refresh paused before the state file was updated: {exc}. "
                 "Completed cache folders were preserved for resume.", notify=True)
        raise


def clear_profile_cache(state_dir: Path, state: dict) -> None:
    """Erase the cache only after validating its location and the inactive live tree."""
    cache_root = Path(state["cache_root"])
    game_data = Path(state["game_root"]) / "TotalWarAttilaData"
    if cache_root != game_data / ".mk1212-cache" or cache_root.is_symlink():
        raise ToolError(f"refusing unexpected cache removal target: {cache_root}")
    if game_data.is_symlink() or (cache_root.exists() and not cache_root.is_dir()):
        raise ToolError(f"refusing unexpected cache removal target: {cache_root}")
    if game_running() or os.path.lexists(state_dir / "activation.json"):
        raise ToolError("cannot clear cache while ATTILA or a launcher activation is active")
    if (Path(state["data_root"]) != game_data / "data" or
            Path(state["manifest"]) != game_data / "feral/en/manifest.txt"):
        raise ToolError("cannot clear cache with unexpected ATTILA paths")
    manifest_names = {name for name, _ in parse_manifest(Path(state["manifest"]).read_bytes())}
    failures = inactive_live_tree_failures(state, manifest_names)
    if any(name.casefold().startswith(GENERATED_PREFIX) or name.casefold().endswith(".lua")
           for name in manifest_names):
        failures.append("live manifest still contains generated packs or loose Lua")
    if failures:
        raise ToolError("cannot clear cache while compatibility files are active:\n  " +
                        "\n  ".join(failures))
    # Persist invalidation first so an interrupted deletion can be retried safely.
    state["profiles"] = {}
    state.pop("default_profile_key", None)
    state.pop("core_profile_key", None)
    state["cache_cleared_at"] = utc_now()
    save_json(state_dir / "state.json", state)
    report_rebuild_progress(state_dir, "Removing the compatibility cache")
    if cache_root.exists():
        shutil.rmtree(cache_root)


def force_rebuild_profile_cache(state_dir: Path, state: dict) -> None:
    """Clear existing output, including interrupted builds, then rebuild."""
    clear_profile_cache(state_dir, state)
    rebuild_profiles_for_current_sources(state_dir, state)


def repair_incomplete_cache(state_dir: Path, state: dict) -> None:
    """Rebuild damaged saved profiles after the user has chosen to continue."""
    if not any(verify_profile(profile) for profile in state.get("profiles", {}).values()):
        return
    report_rebuild_progress(state_dir, "Repairing missing or damaged compatibility cache files")
    done_path = start_rebuild_progress_window(
        state_dir, "Repairing compatibility cache",
        "Cached files are missing or damaged. Rebuilding from installed Workshop files.",
    )
    try:
        force_rebuild_profile_cache(state_dir, state)
    except BaseException as exc:
        save_json(done_path, {"status": "failed", "message": f"Cache repair stopped: {exc}"})
        time.sleep(0.5)
        raise
    save_json(done_path, {"status": "success", "message": "Cache repair complete."})
    time.sleep(0.5)


def choose_with_cache_actions(state_dir: Path, state: dict,
                              action_label: str = "Launch") -> dict | None:
    """Run the picker, servicing cache rebuild requests before confirmation."""
    status = None
    while True:
        choice = choose_optional_packs(state, action_label, status)
        if choice is None:
            return None
        state["optional_load_order"] = choice["order"]
        state["selected_optional_packs"] = choice["selected"]
        save_json(state_dir / "state.json", state)
        if choice["action"] == "confirm":
            return choice
        report_rebuild_progress(state_dir, "Starting compatibility cache rebuild")
        clearing = choice["action"] == "clear"
        done_path = start_rebuild_progress_window(
            state_dir, "Clearing compatibility cache" if clearing else "Rebuilding compatibility cache",
            "Removing cached files. Please leave the launcher open." if clearing else
            "Recreating compatibility packs from installed Workshop files. Please leave the launcher open.",
        )
        try:
            if clearing:
                clear_profile_cache(state_dir, state)
            else:
                force_rebuild_profile_cache(state_dir, state)
        except BaseException as exc:
            save_json(done_path, {"status": "failed", "message": f"Cache rebuild stopped: {exc}"})
            time.sleep(0.5)
            raise
        save_json(done_path, {"status": "success", "message": "Cache cleared." if clearing else "Cache rebuild complete."})
        time.sleep(0.5)
        status = ("Cache cleared. Rebuild Cache or Launch will recreate the files when needed."
                  if clearing else "Cache rebuilt successfully from the installed Workshop files.")


def uninstall_command(args: argparse.Namespace) -> None:
    if game_running():
        raise ToolError("ATTILA is running; uninstall is refused")
    state_dir = Path(args.state_dir).expanduser().resolve()
    state = load_state(state_dir)
    status = state.get("status")
    if status == "uninstalled":
        print("Compatibility cache was already removed.")
        return
    if status != "prepared":
        raise ToolError(f"state is {status!r}, not prepared")
    recover_stale_activation(state_dir, state)
    cache_missing = cache_is_missing_and_inactive(state_dir, state)
    if not cache_missing:
        verify_command(argparse.Namespace(state_dir=str(state_dir), quick=True, json=False))
    backup = manifest_backup(Path(state["manifest"]), state_dir, "uninstall")
    cache_root = Path(state["cache_root"])
    expected = Path(state["game_root"]) / "TotalWarAttilaData/.mk1212-cache"
    if cache_root.resolve() != expected.resolve():
        raise ToolError(f"refusing unexpected cache removal target: {cache_root}")
    if not cache_missing:
        shutil.rmtree(cache_root)
    native = state.get("native_slot_clone")
    if native:
        native_app = Path(native.get("clone_app", ""))
        expected_native_app = Path(state["game_root"]) / NATIVE_CLONE_DIRNAME
        if native_app.resolve() != expected_native_app.resolve():
            raise ToolError(f"refusing unexpected native clone removal target: {native_app}")
        if native_app.exists():
            shutil.rmtree(native_app)
    state["status"] = "uninstalled"
    state["uninstalled_at"] = utc_now()
    state["uninstall_manifest_backup"] = backup
    save_json(state_dir / "state.json", state)
    if cache_missing:
        print("Compatibility cache was already absent. The live ATTILA tree was verified inactive.")
    else:
        print(f"Removed {len(state.get('profiles', {}))} cached profiles. The live ATTILA tree was already vanilla.")


def configure_command(args: argparse.Namespace) -> None:
    if game_running():
        raise ToolError("ATTILA is running; configuration is refused")
    state_dir = Path(args.state_dir).expanduser().resolve()
    state = load_state(state_dir)
    if state.get("status") != "prepared":
        raise ToolError(f"state is {state.get('status')!r}, not prepared")
    recover_stale_activation(state_dir, state)
    refresh_optional_sources(state)
    choice = choose_with_cache_actions(state_dir, state, "Save")
    if choice is None:
        print("Submod selection cancelled.")
        return
    state["optional_load_order"] = choice["order"]
    state["selected_optional_packs"] = choice["selected"]
    repair_incomplete_cache(state_dir, state)
    rebuild_changed_workshop_sources_for_launch(state_dir, state)
    names = selected_names(state, choice["selected"])
    profile = ensure_profile_with_progress(state_dir, state, names)
    save_json(state_dir / "state.json", state)
    print("Selected optional submods: " +
          (", ".join(choice["selected"]) if choice["selected"] else "none (core only)"))
    print(f"Prepared profile {profile['key']} with {len(profile['pack_names'])} packs.")


def ensure_profile_with_progress(state_dir: Path, state: dict, names: list[str]) -> dict:
    """Prepare a new submod combination behind a foreground progress window."""
    key = profile_key(records_for_names(state, names))
    if key in state.get("profiles", {}):
        return ensure_profile(state_dir, state, names)

    report_rebuild_progress(state_dir, "Starting first-use preparation for this submod combination")
    done_path = start_rebuild_progress_window(
        state_dir,
        "Preparing submods for first use",
        "The launcher is building this combination's compatibility cache. ATTILA will open automatically when it is ready.",
    )
    try:
        profile = ensure_profile(
            state_dir, state, names,
            progress=lambda message: report_rebuild_progress(state_dir, message),
        )
    except BaseException as exc:
        save_json(done_path, {"status": "failed", "message": f"Submod preparation stopped: {exc}"})
        time.sleep(0.5)
        raise
    save_json(done_path, {"status": "success", "message": "Submod combination is ready."})
    time.sleep(0.5)
    return profile


def prepare_launch_state(args: argparse.Namespace, state_dir: Path) -> dict:
    """Perform visible first-run setup after a fresh install or uninstall."""
    state_file = state_dir / "state.json"
    state = load_state(state_dir) if state_file.is_file() else None
    recovering = False
    if state is not None and state.get("status") not in ("uninstalled", "rolled_back"):
        recovering = state.get("status") == "prepared" and cache_is_missing_and_inactive(state_dir, state)
        if not recovering:
            return state

    message = "Rebuilding a missing compatibility cache" if recovering else "Starting first-time launcher setup"
    report_rebuild_progress(state_dir, message)
    done_path = start_rebuild_progress_window(
        state_dir,
        "Preparing MK1212 for first use",
        "The launcher is building its compatibility cache. This can take a few minutes.",
    )
    try:
        install_command(argparse.Namespace(
            state_dir=str(state_dir), game_root=state["game_root"] if recovering else args.game_root,
            profile=state["profile"] if recovering else "mk1212",
            load_order_file=(state.get("load_order_file") or {}).get("path") if recovering else None,
        ))
        prepared = load_state(state_dir)
        if recovering:
            prepared["optional_load_order"] = state.get("optional_load_order", optional_load_order(state))
            prepared["optional_load_order"] = optional_load_order(prepared)
            previous_selection = state.get("selected_optional_packs", optional_pack_names(state))
            enabled = {name.casefold() for name in previous_selection}
            prepared["selected_optional_packs"] = [
                name for name in prepared["optional_load_order"] if name.casefold() in enabled
            ]
            save_json(state_file, prepared)
    except BaseException as exc:
        save_json(done_path, {"status": "failed", "message": f"First-time setup stopped: {exc}"})
        time.sleep(0.5)
        raise
    save_json(done_path, {"status": "success", "message": "First-time setup complete."})
    time.sleep(0.5)
    return prepared


def preflight_launch_executable(args: argparse.Namespace, state_dir: Path) -> tuple[Path, str]:
    """Recover stale activation, then reject missing or unknown game binaries early."""
    state_file = state_dir / "state.json"
    state = load_state(state_dir) if state_file.is_file() else None
    if state is not None and (state_dir / "activation.json").is_file():
        recover_stale_activation(state_dir, state)
    recorded_root = state.get("game_root") if state is not None else None
    game_root = (Path(recorded_root).expanduser().resolve()
                 if isinstance(recorded_root, str) and recorded_root
                 else discover_game_root(args.game_root))
    return validate_supported_game_executable(game_root)


def rebuild_changed_workshop_sources_for_launch(state_dir: Path, state: dict) -> bool:
    """Keep Workshop refresh behavior separate from executable compatibility."""
    changed = changed_source_records(state)
    if not changed and all("ctime_ns" in r for r in state["source_packs"]):
        return True
    if game_running() or (state_dir / "activation.json").exists():
        raise ToolError("Workshop refresh requires an inactive game and launcher session")
    done = start_rebuild_progress_window(
        state_dir, "Updating compatibility cache",
        "Checking Workshop files and preparing the selected mods.",
    )
    try:
        rebuild_profiles_for_current_sources(state_dir, state)
    except BaseException:
        save_json(done, {"status": "failed", "message": "Workshop refresh stopped. ATTILA was not started."})
        raise
    save_json(done, {"status": "success", "message": "Workshop cache updated."})
    return True


def launch_command(args: argparse.Namespace) -> None:
    if game_running():
        raise ToolError("ATTILA is already running; launch is refused")
    state_dir = Path(args.state_dir).expanduser().resolve()
    try:
        preflight_launch_executable(args, state_dir)
    except (MissingGameExecutableError, UnsupportedGameExecutableError) as exc:
        show_executable_compatibility_error(exc)
    # Detect a missing or blocked bundled converter before hashing Workshop
    # sources or changing the cache. Source checkouts build the helper on demand.
    if Path(__file__).resolve().parent.name == "Resources":
        load_dds_codec()
    state = prepare_launch_state(args, state_dir)
    if state.get("status") != "prepared":
        raise ToolError(f"state is {state.get('status')!r}, not prepared")
    recover_stale_activation(state_dir, state)
    game_root = Path(state["game_root"])
    try:
        original_executable, executable_sha256 = validate_supported_game_executable(game_root)
    except (MissingGameExecutableError, UnsupportedGameExecutableError) as exc:
        show_executable_compatibility_error(exc)
    refresh_optional_sources(state)
    if args.core_only:
        picked = []
    elif args.no_picker:
        picked = state.get("selected_optional_packs", optional_pack_names(state))
    else:
        report_rebuild_progress(state_dir, "Opening the optional submod selector", notify=True)
        choice = choose_with_cache_actions(state_dir, state)
        if choice is None:
            report_rebuild_progress(
                state_dir, "Submod selection cancelled; ATTILA was not launched", notify=True,
            )
            print("Launch cancelled.")
            return
        state["optional_load_order"] = choice["order"]
        picked = choice["selected"]
        report_rebuild_progress(state_dir, "Submod selection confirmed; preparing ATTILA launch",
                                notify=True)
    state["selected_optional_packs"] = picked
    repair_incomplete_cache(state_dir, state)
    if not rebuild_changed_workshop_sources_for_launch(state_dir, state):
        return
    verify_command(argparse.Namespace(state_dir=str(state_dir), quick=True, json=False))
    names = selected_names(state, picked)
    profile = ensure_profile_with_progress(state_dir, state, names)
    save_json(state_dir / "state.json", state)
    try:
        executable, executable_sha256 = validate_supported_game_executable(game_root)
    except (MissingGameExecutableError, UnsupportedGameExecutableError) as exc:
        show_executable_compatibility_error(exc)
    original_executable = executable
    runtime_library = Path(__file__).resolve().with_name("libmk1212-slot-runtime-patch.dylib")
    if not runtime_library.is_file():
        # Source-tree commands use the reproducible build output; packaged apps
        # carry the same signed library beside this Python module.
        development_library = Path(__file__).resolve().parents[1] / "build/libmk1212-slot-runtime-patch.dylib"
        if development_library.is_file():
            runtime_library = development_library
    if not runtime_library.is_file():
        raise ToolError(f"heap-only ten-slot patch library is missing: {runtime_library}")
    signature = subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", str(runtime_library)],
        capture_output=True, text=True,
    )
    if signature.returncode != 0:
        raise ToolError("heap-only ten-slot patch library signature is invalid: " + signature.stderr.strip())
    home = prepare_isolated_home(state_dir)
    activation = activate_profile(state_dir, state, profile)
    log_dir = state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    launch_stamp = datetime.now().strftime('%Y%m%dT%H%M%S')
    log = log_dir / f"launch-{launch_stamp}.json"
    patch_log = log_dir / f"heap-slot-patch-{launch_stamp}.log"
    payload = {"tool_version": TOOL_VERSION, "launched_at": utc_now(), "executable": str(executable),
               "executable_sha256": executable_sha256, "cwd": str(game_root / "TotalWarAttilaData"),
               "original_executable": str(original_executable),
               "original_executable_sha256": sha256_path(original_executable),
               "argv": [str(executable)], "isolated_home": str(home),
               "feral_app_unchanged": True,
               "runtime_mode": "heap-field-6-to-10",
               "heap_slot_patch_library": str(runtime_library),
               "heap_slot_patch_log": str(patch_log),
               "executable_page_writes": False,
               "profile_key": profile["key"], "pack_names": profile["pack_names"],
               "optional_packs": picked, "dds_repairs": profile["dds_repairs"],
               "lua_repairs": profile.get("lua_repairs", []),
               "activation_id": activation["id"]}
    save_json(log, payload)
    environment = os.environ.copy()
    environment["CFFIXED_USER_HOME"] = str(home)
    environment["MK1212_MAC_SLOT_LOG"] = str(log_dir / "slot-diagnostic.log")
    environment["MK1212_MAC_SLOT_PATCH_LOG"] = str(patch_log)
    environment["DYLD_INSERT_LIBRARIES"] = str(runtime_library)
    environment.setdefault("SteamAppId", APP_ID)
    environment.setdefault("SteamGameId", APP_ID)
    child = None
    old_handlers = {}
    try:
        child = subprocess.Popen([str(executable)], cwd=game_root / "TotalWarAttilaData", env=environment)
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, lambda received, frame: child.send_signal(received) if child.poll() is None else None)
        old_handlers[signal.SIGHUP] = signal.getsignal(signal.SIGHUP)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        return_code = child.wait()
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
        if child is not None and child.poll() is None:
            child.wait()
        deactivate_profile(state_dir, state, activation)
    if return_code != 0:
        patch_result = patch_log.read_text(errors="replace").strip() if patch_log.is_file() else "no patch log"
        raise ToolError(
            f"ATTILA exited with status {return_code}; transient compatibility files were removed. "
            f"Heap-only ten-slot patch report: {patch_result}"
        )
    patch_result = patch_log.read_text(errors="replace").strip() if patch_log.is_file() else ""
    if "status=observer-ready" not in patch_result:
        raise ToolError(
            "ATTILA exited, but the heap-only ten-slot patch did not report a valid session; "
            f"inspect {patch_log}"
        )


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE))
    parser.add_argument("--game-root")
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect"); inspect.add_argument("--profile", choices=("mk1212", "feral"), default="mk1212"); inspect.add_argument("--load-order-file"); inspect.set_defaults(func=inspect_command)
    install = sub.add_parser("install"); install.add_argument("--profile", choices=("mk1212", "feral"), default="mk1212"); install.add_argument("--load-order-file"); install.set_defaults(func=install_command)
    verify = sub.add_parser("verify"); verify.add_argument("--quick", action="store_true"); verify.add_argument("--json", action="store_true"); verify.set_defaults(func=verify_command)
    uninstall = sub.add_parser("uninstall"); uninstall.set_defaults(func=uninstall_command)
    configure = sub.add_parser("configure"); configure.set_defaults(func=configure_command)
    launch = sub.add_parser("launch")
    launch.add_argument("--no-picker", action="store_true", help="reuse the last optional-submod selection")
    launch.add_argument("--core-only", action="store_true", help="disable every optional submod for this launch")
    launch.set_defaults(func=launch_command)
    return parser


def main() -> int:
    args = make_parser().parse_args()
    try:
        if args.command in ("install", "configure", "launch", "uninstall"):
            state_dir = Path(args.state_dir).expanduser().resolve()
            state_dir.mkdir(parents=True, exist_ok=True)
            with (state_dir / ".operation.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ToolError("another launcher operation is already in progress") from exc
                args.func(args)
        else:
            args.func(args)
    except NativeErrorDisplayed as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return NATIVE_ERROR_EXIT_CODE
    except (ToolError, OSError, ValueError, KeyError, ET.ParseError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

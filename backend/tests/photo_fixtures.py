"""
Generated photos for the image rule tests: noise images by Pillow, metadata by
ExifTool, hand-made minimal ICC profiles. No real product photo is used.
"""

import struct
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image

SRGB = "sRGB IEC61966-2.1"


def icc_profile(description: str, space: bytes = b"RGB ") -> bytes:
    """The smallest profile with a name; ExifTool reads it like a real one."""
    text = description.encode() + b"\0"
    desc = b"desc" + bytes(4) + struct.pack(">I", len(text)) + text + bytes(4 + 4 + 2 + 1 + 67)
    size = 128 + 4 + 12 + len(desc)
    header = (
        struct.pack(">I", size) + b"lcms" + struct.pack(">I", 0x02400000) + b"mntr" + space + b"XYZ "
        + struct.pack(">6H", 2026, 1, 1, 0, 0, 0) + b"acsp" + bytes(128 - 40)
    )
    return header + struct.pack(">I", 1) + b"desc" + struct.pack(">II", 144, len(desc)) + desc


@lru_cache(maxsize=8)
def _noise(mode: str, size: tuple) -> Image.Image:
    noise = Image.effect_noise(size, 40)
    return Image.merge(mode, [noise] * len(mode)) if len(mode) > 1 else noise


def make_photo(path, mode="RGB", size=(2000, 3000), dpi=72, icc=SRGB, tags=(), file_format=None, **save) -> Path:
    """
    Write one photo. ``tags`` are ExifTool arguments (``-XMP-crs:Saturation=-100``);
    ``file_format`` overrides the format the extension implies.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    options = dict(save)
    if dpi:
        options["dpi"] = (dpi, dpi)
    if icc:
        space = {"L": b"GRAY", "LA": b"GRAY", "CMYK": b"CMYK"}.get(mode, b"RGB ")
        options["icc_profile"] = icc_profile(icc, space)
    if file_format is None and path.suffix.lower() == ".png":
        options.setdefault("compress_level", 1)
    _noise(mode, size).save(path, format=file_format, **options)
    if tags:
        subprocess.run(["exiftool", "-q", "-n", "-overwrite_original", *tags, str(path)], check=True)
    return path


def valid_photo(path, **changes) -> Path:
    """Passes every default rule: 72 dpi in the container, although XMP says 300."""
    return make_photo(path, **{"tags": ["-XMP-tiff:XResolution=300", "-XMP-tiff:YResolution=300",
                                        "-XMP-tiff:ResolutionUnit=2"], **changes})

"""RAW decoding, embedded JPEG preview extraction, and EXIF metadata engine.

Decoding priority for RAW files (fast Photo-Mechanic style):
1. Extract largest embedded JPEG preview directly from RAW container (CR2/CR3/NEF/ARW/DNG/ORF/PEF/RW2).
2. Full-resolution demosaic via LibRaw (rawpy) when requested or when no embedded preview exists.
3. Standard images (JPEG, PNG, TIFF, WebP, BMP, PSD, HEIF) via Pillow (+ pillow-heif if installed).
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import ExifTags, Image, ImageOps

from backend.core.config import RAW_EXTENSIONS, STANDARD_EXTENSIONS
from backend.core.security import assert_not_symlink

# Guard against decompression bombs (100 MP ceiling for pro medium-format photos)
Image.MAX_IMAGE_PIXELS = 100_000_000
MAX_STANDARD_IMAGE_BYTES = 250 * 1024 * 1024
MAX_EMBEDDED_CANDIDATES = 12

try:
    import rawpy  # type: ignore
    HAS_RAWPY = True
except ImportError:
    rawpy = None
    HAS_RAWPY = False

try:
    import pillow_heif  # type: ignore
    pillow_heif.register_heif_opener()
    HAS_HEIF = True
except ImportError:
    HAS_HEIF = False

EXIFTOOL_BIN = shutil.which("exiftool") or shutil.which("exiftool.exe")
HAS_EXIFTOOL = EXIFTOOL_BIN is not None

_EXIF_TAG_MAP = {v: k for k, v in ExifTags.TAGS.items()}


@dataclass
class DecodedPreview:
    image: Image.Image | None
    preview_source: str  # 'embedded_jpeg' | 'libraw_demosaic' | 'direct_image' | 'unavailable'
    width: int | None = None
    height: int | None = None
    orientation: int = 1
    error: str | None = None


@dataclass
class ExtractedMetadata:
    camera_make: str | None = None
    camera_model: str | None = None
    lens_model: str | None = None
    aperture: float | None = None
    shutter_speed: str | None = None
    iso: int | None = None
    focal_length: float | None = None
    captured_at: str | None = None
    gps_lat: float | None = None
    gps_lon: float | None = None
    copyright: str | None = None
    photographer: str | None = None
    caption: str | None = None
    orientation: int = 1
    raw_exif: dict[str, Any] = field(default_factory=dict)


def get_engine_capabilities() -> dict[str, Any]:
    """Report real runtime decoding capabilities without faking support."""
    return {
        "libraw_rawpy": HAS_RAWPY,
        "exiftool": HAS_EXIFTOOL,
        "exiftool_path": EXIFTOOL_BIN,
        "heif_support": HAS_HEIF,
        "embedded_raw_preview_parser": True,
        "supported_raw_extensions": sorted(RAW_EXTENSIONS),
        "supported_standard_extensions": sorted(STANDARD_EXTENSIONS),
    }


def is_raw_file(path: Path) -> bool:
    return path.suffix.lower() in RAW_EXTENSIONS


def extract_embedded_jpeg_bytes(file_path: Path, max_scan_bytes: int = 32 * 1024 * 1024) -> bytes | None:
    """Scan a RAW container (TIFF/IFD or ISOBMFF) for the largest valid embedded JPEG stream.

    Camera RAW files (CR2, CR3, NEF, ARW, DNG, ORF, PEF, RW2) embed one or more
    standard JPEG previews (SOI 0xFFD8 ... EOI 0xFFD9). Extracting the largest valid
    embedded JPEG enables near-instant browsing without full RAW demosaicing.
    """
    try:
        assert_not_symlink(file_path)
        with open(file_path, "rb") as fh:
            data = fh.read(max_scan_bytes)
    except (OSError, ValueError):
        return None

    best_jpeg: bytes | None = None
    best_pixels = 0
    pos = 0
    soi = b"\xff\xd8\xff"
    eoi = b"\xff\xd9"

    valid_markers = {0xE0, 0xE1, 0xE2, 0xDB, 0xC0, 0xC2, 0xFE}
    total_decodes = 0
    max_total_decodes = 24
    attempts = 0
    while attempts < MAX_EMBEDDED_CANDIDATES and total_decodes < max_total_decodes:
        start = data.find(soi, pos)
        if start == -1 or start + 3 >= len(data):
            break
        # Reject invalid JPEG 4th marker byte immediately (blocks crafted SOI spam)
        if data[start + 3] not in valid_markers:
            pos = start + 3
            continue
        attempts += 1
        search_from = start + 4
        found_valid = False
        eoi_attempts = 0
        while eoi_attempts < 6 and total_decodes < max_total_decodes:
            end = data.find(eoi, search_from)
            if end == -1:
                break
            candidate = data[start : end + 2]
            if len(candidate) >= 2048:
                eoi_attempts += 1
                total_decodes += 1
                try:
                    with Image.open(io.BytesIO(candidate)) as img:
                        img.load()
                        pixels = img.width * img.height
                        if pixels > best_pixels:
                            best_pixels = pixels
                            best_jpeg = candidate
                        found_valid = True
                        pos = end + 2
                        break
                except Exception:
                    search_from = end + 2
                    if search_from - start > 16 * 1024 * 1024:
                        break
            else:
                search_from = end + 2
        if not found_valid:
            pos = start + 3

    return best_jpeg


def decode_image_preview(file_path: Path, full_raw: bool = False) -> DecodedPreview:
    """Decode a preview PIL Image for either RAW or standard image formats."""
    try:
        assert_not_symlink(file_path)
    except ValueError as exc:
        return DecodedPreview(image=None, preview_source="unavailable", error=str(exc))
    ext = file_path.suffix.lower()

    if ext in RAW_EXTENSIONS:
        # 1. Fast path: embedded JPEG preview unless full_raw explicitly requested
        if not full_raw:
            jpeg_bytes = extract_embedded_jpeg_bytes(file_path)
            if jpeg_bytes:
                try:
                    img = Image.open(io.BytesIO(jpeg_bytes))
                    exif = img.getexif()
                    orientation = int(exif.get(274, 1)) if exif else 1
                    img = ImageOps.exif_transpose(img).convert("RGB")
                    return DecodedPreview(
                        image=img,
                        preview_source="embedded_jpeg",
                        width=img.width,
                        height=img.height,
                        orientation=orientation,
                    )
                except Exception:
                    pass

        # 2. LibRaw full-resolution decode via rawpy (when installed)
        if HAS_RAWPY and rawpy is not None:
            try:
                with rawpy.imread(str(file_path)) as raw:
                    if not full_raw:
                        try:
                            thumb = raw.extract_thumb()
                            if thumb.format == rawpy.ThumbFormat.JPEG:
                                img = Image.open(io.BytesIO(thumb.data))
                                img = ImageOps.exif_transpose(img).convert("RGB")
                                return DecodedPreview(
                                    image=img,
                                    preview_source="embedded_jpeg",
                                    width=img.width,
                                    height=img.height,
                                )
                        except Exception:
                            pass
                    rgb = raw.postprocess(use_camera_wb=True, no_auto_bright=True, output_bps=8)
                    img = Image.fromarray(rgb, mode="RGB")
                    return DecodedPreview(
                        image=img,
                        preview_source="libraw_demosaic",
                        width=img.width,
                        height=img.height,
                    )
            except Exception as exc:
                return DecodedPreview(
                    image=None,
                    preview_source="unavailable",
                    error=f"LibRaw decode failed: {exc}",
                )

        return DecodedPreview(
            image=None,
            preview_source="unavailable",
            error="No embedded JPEG preview found and LibRaw (rawpy) is not installed in this environment.",
        )

    # Standard image formats
    try:
        if file_path.stat().st_size > MAX_STANDARD_IMAGE_BYTES:
            return DecodedPreview(image=None, preview_source="unavailable", error="Image exceeds maximum safe size limit")
        with Image.open(file_path) as src:
            exif = src.getexif()
            orientation = int(exif.get(274, 1)) if exif else 1
            img = ImageOps.exif_transpose(src).convert("RGB")
            return DecodedPreview(
                image=img,
                preview_source="direct_image",
                width=img.width,
                height=img.height,
                orientation=orientation,
            )
    except Exception as exc:
        return DecodedPreview(
            image=None,
            preview_source="unavailable",
            error=f"Image decode failed: {exc}",
        )


def _rational_to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        if hasattr(val, "numerator") and hasattr(val, "denominator"):
            return float(val.numerator) / float(val.denominator) if val.denominator else None
        if isinstance(val, tuple) and len(val) == 2 and val[1]:
            return float(val[0]) / float(val[1])
        return float(val)
    except Exception:
        return None


def _format_shutter(val: Any) -> str | None:
    fval = _rational_to_float(val)
    if fval is None or fval <= 0:
        return None
    if fval >= 1.0:
        return f"{fval:.1f}s"
    denom = round(1.0 / fval)
    return f"1/{denom}s"


def _extract_exif_via_exiftool(file_path: Path) -> ExtractedMetadata | None:
    if not EXIFTOOL_BIN:
        return None
    try:
        proc = subprocess.run(
            [EXIFTOOL_BIN, "-json", "-n", "--", str(file_path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        payload = json.loads(proc.stdout)[0]
        exp_time = payload.get("ExposureTime")
        return ExtractedMetadata(
            camera_make=payload.get("Make"),
            camera_model=payload.get("Model"),
            lens_model=payload.get("LensModel") or payload.get("LensID"),
            aperture=_rational_to_float(payload.get("FNumber")),
            shutter_speed=_format_shutter(exp_time),
            iso=int(payload["ISO"]) if payload.get("ISO") is not None else None,
            focal_length=_rational_to_float(payload.get("FocalLength")),
            captured_at=payload.get("DateTimeOriginal") or payload.get("CreateDate"),
            gps_lat=_rational_to_float(payload.get("GPSLatitude")),
            gps_lon=_rational_to_float(payload.get("GPSLongitude")),
            copyright=payload.get("Copyright"),
            photographer=payload.get("Artist") or payload.get("Creator"),
            caption=payload.get("ImageDescription") or payload.get("Caption-Abstract"),
            orientation=int(payload.get("Orientation", 1)),
            raw_exif={k: str(v) for k, v in list(payload.items())[:80]},
        )
    except Exception:
        return None


def _extract_exif_from_pil_image(img: Image.Image) -> ExtractedMetadata:
    exif = img.getexif()
    if not exif:
        return ExtractedMetadata()

    exif_ifd = {}
    try:
        exif_ifd = exif.get_ifd(0x8769) or {}
    except Exception:
        exif_ifd = {}

    combined: dict[str, Any] = {}
    for tag_id, value in exif.items():
        name = ExifTags.TAGS.get(tag_id, str(tag_id))
        combined[name] = value
    for tag_id, value in exif_ifd.items():
        name = ExifTags.TAGS.get(tag_id, str(tag_id))
        combined[name] = value

    iso_raw = combined.get("ISOSpeedRatings") or combined.get("PhotographicSensitivity")
    if isinstance(iso_raw, (list, tuple)) and iso_raw:
        iso_raw = iso_raw[0]
    iso_val = int(iso_raw) if iso_raw is not None and str(iso_raw).isdigit() else None

    captured = combined.get("DateTimeOriginal") or combined.get("DateTime")
    if isinstance(captured, str):
        captured = captured.strip().replace(":", "-", 2)

    safe_raw = {k: str(v)[:200] for k, v in combined.items() if not isinstance(v, bytes)}

    return ExtractedMetadata(
        camera_make=str(combined["Make"]).strip() if combined.get("Make") else None,
        camera_model=str(combined["Model"]).strip() if combined.get("Model") else None,
        lens_model=str(combined["LensModel"]).strip() if combined.get("LensModel") else None,
        aperture=_rational_to_float(combined.get("FNumber")),
        shutter_speed=_format_shutter(combined.get("ExposureTime")),
        iso=iso_val,
        focal_length=_rational_to_float(combined.get("FocalLength")),
        captured_at=captured,
        copyright=str(combined["Copyright"]).strip() if combined.get("Copyright") else None,
        photographer=str(combined["Artist"]).strip() if combined.get("Artist") else None,
        caption=str(combined["ImageDescription"]).strip() if combined.get("ImageDescription") else None,
        orientation=int(combined.get("Orientation", 1)) if str(combined.get("Orientation", 1)).isdigit() else 1,
        raw_exif=safe_raw,
    )


def extract_metadata(file_path: Path) -> ExtractedMetadata:
    """Extract EXIF/IPTC metadata using ExifTool if available, else Pillow/embedded JPEG EXIF."""
    exiftool_meta = _extract_exif_via_exiftool(file_path)
    if exiftool_meta is not None:
        return exiftool_meta

    ext = file_path.suffix.lower()
    if ext in RAW_EXTENSIONS:
        # Try Pillow directly (works for TIFF-based RAW headers like CR2/NEF/DNG)
        try:
            with Image.open(file_path) as img:
                meta = _extract_exif_from_pil_image(img)
                if meta.camera_model or meta.captured_at:
                    return meta
        except Exception:
            pass
        # Fallback: extract EXIF from embedded JPEG preview
        jpeg_bytes = extract_embedded_jpeg_bytes(file_path)
        if jpeg_bytes:
            try:
                with Image.open(io.BytesIO(jpeg_bytes)) as img:
                    return _extract_exif_from_pil_image(img)
            except Exception:
                pass
        return ExtractedMetadata()

    try:
        with Image.open(file_path) as img:
            return _extract_exif_from_pil_image(img)
    except Exception:
        return ExtractedMetadata()

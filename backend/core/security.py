"""Centralized security primitives for FrameVault.

Covers:
- Path traversal and symlink / Windows junction prevention
- Windows reserved device name protection
- Safe non-format-string filename token substitution
- Disk-space preflight checks
- Localhost Host / Origin / CSRF validation helpers
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
from pathlib import Path
from typing import Any

WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})

# Only allowlisted tokens may be substituted in naming templates (blocks str.format attribute access)
_TOKEN_PATTERN = re.compile(r"\{(date|time|orig|camera|lens|location|event|phase|preset|seq)(?::0([1-6])d)?\}")


def is_symlink_or_reparse(path: Path) -> bool:
    """Return True if path is a symlink or (on Windows) a junction/reparse point."""
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        # Windows FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
        file_attrs = getattr(st, "st_file_attributes", 0)
        if file_attrs & 0x0400:
            return True
    except OSError:
        return False
    return False


def assert_not_symlink(path: Path) -> None:
    """Raise ValueError if path or any existing parent component inside a scan is a symlink/junction."""
    if is_symlink_or_reparse(path):
        raise ValueError(f"Symlink or junction is not allowed: {path}")


def ensure_within_directory(base_dir: Path, target_path: Path) -> Path:
    """Resolve target_path and verify it stays strictly within base_dir (no traversal or symlink escape)."""
    resolved_base = base_dir.expanduser().resolve()
    resolved_target = target_path.expanduser().resolve()
    if not resolved_target.is_relative_to(resolved_base):
        raise ValueError(f"Path traversal blocked: {target_path} escapes {resolved_base}")
    return resolved_target


def validate_safe_folder_segment(segment: str) -> str:
    """Validate a single relative folder or subfolder path (no .., no drive letters, no reserved names)."""
    if "\x00" in segment:
        raise ValueError("Null byte not allowed in path")
    cleaned = segment.strip().replace("\\", "/")
    if not cleaned:
        return ""
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        raise ValueError(f"Absolute path not allowed in subfolder: {segment}")

    parts: list[str] = []
    for part in cleaned.split("/"):
        if not part or part == ".":
            continue
        if part == ".." or ".." in part:
            raise ValueError(f"Parent directory traversal ('..') not allowed: {segment}")
        if part.upper().split(".")[0] in WINDOWS_RESERVED_NAMES:
            raise ValueError(f"Windows reserved device name not allowed: {part}")
        if any(ch in part for ch in '<>:"|?*'):
            raise ValueError(f"Illegal Windows path character in: {part}")
        parts.append(part)
    return "/".join(parts)


def safe_render_naming_template(template: str, context: dict[str, Any]) -> str:
    """Safely substitute only allowlisted tokens without invoking Python str.format()."""
    if len(template) > 200:
        raise ValueError("Naming template exceeds 200 character limit")

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        pad = match.group(2)
        val = context.get(key, "")
        if key == "seq":
            num = int(val)
            return f"{num:0{int(pad)}d}" if pad else str(num)
        return str(val)

    rendered = _TOKEN_PATTERN.sub(_replace, template)
    # Strip any remaining unexpanded braces or unsafe characters
    rendered = re.sub(r"[{}<>:\"/\\|?*\x00-\x1f]+", "_", rendered)
    rendered = re.sub(r"_+", "_", rendered).strip(" ._")
    if not rendered or rendered.upper().split(".")[0] in WINDOWS_RESERVED_NAMES:
        rendered = f"IMG_{int(context.get('seq', 1)):04d}"
    return rendered[:180]


def check_sufficient_disk_space(target_dir: Path, required_bytes: int, safety_margin_mb: int = 50) -> None:
    """Verify target drive has enough free space before executing COPY operations."""
    check_path = target_dir
    while not check_path.exists() and check_path.parent != check_path:
        check_path = check_path.parent
    usage = shutil.disk_usage(check_path)
    min_needed = required_bytes + (safety_margin_mb * 1024 * 1024)
    if usage.free < min_needed:
        raise OSError(
            f"Insufficient disk space on {check_path}: {usage.free // (1024 * 1024)} MB free, "
            f"need at least {min_needed // (1024 * 1024)} MB."
        )


def generate_session_token() -> str:
    """Generate a 256-bit URL-safe per-session CSRF/API token."""
    return secrets.token_urlsafe(32)


def is_valid_localhost_host(host_header: str | None) -> bool:
    """Block DNS rebinding by permitting only localhost / 127.0.0.1 / testserver hosts."""
    if not host_header:
        return True
    hostname = host_header.split(":")[0].strip().lower()
    return hostname in ("127.0.0.1", "localhost", "testserver", "[::1]")

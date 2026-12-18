"""Vision input: image attachments on user turns (Stage 37).

Canonical user content stays a plain string when no image is
attached. With images it becomes a list of parts::

    [{"type": "text", "text": "..."},
     {"type": "image", "media_type": "image/png",
      "data": "<base64>", "name": "shot.png"}]

Providers translate that one shape: Anthropic gets base64 image
source blocks, OpenAI-compatible routes get ``image_url`` data
URLs. Image bytes are validated by magic number (never by file
extension alone), capped per image and per turn, and stripped
before persistence: the session record and event log keep only
the name/media type with ``data_omitted``, so a resumed session
shows an honest placeholder instead of silently resending (or
silently dropping) the picture. The live in-memory conversation
keeps the data for the current process.
"""
from __future__ import annotations

import base64
import os

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGES_PER_TURN = 8
# Rough per-image token estimate for context/compaction accounting;
# providers bill by dimensions, this only keeps budgets honest
# instead of counting base64 characters as text.
IMAGE_TOKEN_ESTIMATE = 1600

_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def sniff_media_type(data: bytes) -> str:
    """Media type from magic bytes, or "" when not a supported image."""
    for signature, media_type in _SIGNATURES:
        if data.startswith(signature):
            return media_type
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _safe_name(name) -> str:
    """Basename with control characters removed and length capped.

    The name is persisted and interpolated into the model-facing
    placeholder on resume, so it must never carry newlines or
    other prompt-shaped text.
    """
    base = os.path.basename(str(name or "image"))
    cleaned = "".join(ch for ch in base
                      if ch.isprintable() and ch not in "\r\n\t")
    return cleaned.strip()[:80] or "image"


def image_part_from_bytes(data: bytes, name: str = "") -> dict:
    """Validate raw bytes and build one canonical image part."""
    if not data:
        raise ValueError("image is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(
            "image is %d bytes; the limit is %d bytes per image"
            % (len(data), MAX_IMAGE_BYTES))
    media_type = sniff_media_type(data)
    if not media_type:
        raise ValueError(
            "unsupported image type (PNG, JPEG, GIF, or WebP only)")
    return {
        "type": "image",
        "media_type": media_type,
        "data": base64.b64encode(data).decode("ascii"),
        "name": _safe_name(name),
    }


def image_part_from_base64(encoded: str, media_type: str = "",
                           name: str = "") -> dict:
    """Validate a base64 payload (ACP/desktop clients) as an image part.

    The declared media type must match the magic bytes when given;
    a mismatch is refused rather than relabelled.
    """
    encoded = str(encoded or "")
    # Reject by encoded length before decoding: base64 expands
    # 3 bytes to 4 chars, so anything longer cannot fit the cap.
    if len(encoded) > (MAX_IMAGE_BYTES + 2) // 3 * 4 + 4:
        raise ValueError(
            "image exceeds the %d byte limit" % MAX_IMAGE_BYTES)
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        raise ValueError("image data is not valid base64")
    part = image_part_from_bytes(data, name)
    declared = str(media_type or "").strip().lower()
    if declared and declared != part["media_type"]:
        raise ValueError(
            "declared media type %s does not match image bytes (%s)"
            % (declared, part["media_type"]))
    return part


def load_image_part(path: str) -> dict:
    """Read one image file from disk into a canonical part."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_IMAGE_BYTES + 1)
    except OSError as exc:
        raise ValueError("cannot read image %s: %s" % (path, exc))
    return image_part_from_bytes(data, os.path.basename(str(path)))


def load_image_parts(paths) -> list:
    paths = [str(p) for p in (paths or []) if str(p).strip()]
    if len(paths) > MAX_IMAGES_PER_TURN:
        raise ValueError(
            "at most %d images per turn" % MAX_IMAGES_PER_TURN)
    return [load_image_part(path) for path in paths]


def validate_image_parts(parts) -> list:
    """Re-validate parts handed to the runtime (never trust callers)."""
    parts = list(parts or [])
    if len(parts) > MAX_IMAGES_PER_TURN:
        raise ValueError(
            "at most %d images per turn" % MAX_IMAGES_PER_TURN)
    checked = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "image":
            raise ValueError("image attachment must be an image part")
        checked.append(image_part_from_base64(
            part.get("data", ""), part.get("media_type", ""),
            part.get("name", "")))
    return checked


def user_content(text: str, image_parts=None):
    """Canonical user-message content: string, or text+image parts."""
    parts = list(image_parts or [])
    if not parts:
        return text
    content = []
    if text:
        content.append({"type": "text", "text": text})
    content.extend(parts)
    return content


def image_placeholder(part: dict) -> str:
    name = str(part.get("name") or "image")
    media_type = str(part.get("media_type") or "image")
    return "[image attached: %s (%s)]" % (name, media_type)


def strip_image_data(value):
    """Deep-copy messages/parts with image data removed for storage."""
    if isinstance(value, dict):
        if value.get("type") == "image" and "data" in value:
            stripped = {k: v for k, v in value.items() if k != "data"}
            stripped["data_omitted"] = True
            return stripped
        return {k: strip_image_data(v) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_image_data(item) for item in value]
    return value


def count_images(content) -> int:
    if isinstance(content, list):
        return sum(1 for part in content
                   if isinstance(part, dict)
                   and part.get("type") == "image")
    return 0

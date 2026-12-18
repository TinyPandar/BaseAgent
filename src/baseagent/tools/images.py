"""view_image: let the agent look at workspace images (opt-in --vision, docs/vision.md).

The tool reads an image through the workspace backend (same path rules as read_file), identifies it from its
header, stores the bytes content-addressed in the session image directory and returns metadata only. The
image itself is attached to model requests as a native image block by agent/vision.py; it never enters a
tool result, a message, the session database, an event or a recording as text.

Standard library only: formats are recognized from the file header and the dimensions read from it, pixels are
never decoded, nothing is resized or converted.
"""

import os
import shutil
import struct
import tempfile
import threading
import weakref
from hashlib import sha256
from pathlib import Path

from .result import ErrorCode, ToolFailure

# 3.75 MB: base64 of the largest file stays within 5 MB. 8000 px: below DeepSeek's 8192 px per side.
MAX_IMAGE_BYTES = 3_932_160
MAX_IMAGE_SIDE = 8000
DEFAULT_MAX_IMAGES = 4
MEDIA_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
RESULT_KEYS = ("path", "sha256", "media_type", "width", "height", "bytes")


def description(max_images=DEFAULT_MAX_IMAGES):
    return (f"View a workspace image (PNG, JPEG, GIF or WebP; at most {MAX_IMAGE_BYTES // 1024} KB and "
            f"{MAX_IMAGE_SIDE} pixels per side). The result is metadata; the image itself is attached to your next "
            f"request. Only the {max_images} most recently viewed images are attached: to look at an earlier one "
            "again, call view_image again")


# --- format identification -----------------------------------------------------------------------------

def _invalid(message):
    return ToolFailure(ErrorCode.INVALID_ARGUMENTS, message)


def _png(data):
    if len(data) < 45 or data[12:16] != b"IHDR":
        raise _invalid("PNG header is incomplete")
    if not data.endswith(b"IEND\xaeB`\x82"):
        raise _invalid("PNG file is truncated (no IEND chunk)")
    return struct.unpack(">II", data[16:24])


SOF_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _jpeg(data):
    if not data.rstrip(b"\x00").endswith(b"\xff\xd9"):
        raise _invalid("JPEG file is truncated (no end-of-image marker)")
    index = 2
    while index + 4 <= len(data):
        if data[index] != 0xFF:
            raise _invalid("JPEG segment structure is invalid")
        marker = data[index + 1]
        if marker == 0xFF:          # fill byte
            index += 1
            continue
        if marker in (0x01, *range(0xD0, 0xD8)):   # standalone markers
            index += 2
            continue
        length = struct.unpack(">H", data[index + 2:index + 4])[0]
        if length < 2:
            raise _invalid("JPEG segment structure is invalid")
        if marker in SOF_MARKERS:
            if index + 9 > len(data):
                break
            height, width = struct.unpack(">HH", data[index + 5:index + 9])
            return width, height
        if marker == 0xDA:          # start of scan before any frame header
            break
        index += 2 + length
    raise _invalid("JPEG has no frame header")


def _gif(data):
    if len(data) < 14:
        raise _invalid("GIF header is incomplete")
    if not data.endswith(b"\x3b"):
        raise _invalid("GIF file is truncated (no trailer)")
    return struct.unpack("<HH", data[6:10])


def _webp(data):
    if len(data) < 30:
        raise _invalid("WebP header is incomplete")
    if struct.unpack("<I", data[4:8])[0] + 8 != len(data):
        raise _invalid("WebP file is truncated (RIFF size mismatch)")
    kind = data[12:16]
    if kind == b"VP8X":
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    if kind == b"VP8L":
        if data[20] != 0x2F:
            raise _invalid("WebP lossless signature is invalid")
        bits = int.from_bytes(data[21:25], "little")
        return 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
    if kind == b"VP8 ":
        if data[23:26] != b"\x9d\x01\x2a":
            raise _invalid("WebP lossy start code is invalid")
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    raise _invalid("WebP has no image chunk")


def identify(data: bytes) -> tuple[str, int, int]:
    """-> (media type, width, height) from the header; the file extension is never consulted.

    Raises ToolFailure: invalid_arguments for other formats or broken files, limit_exceeded above the limits.
    """
    if len(data) > MAX_IMAGE_BYTES:
        raise ToolFailure(ErrorCode.LIMIT_EXCEEDED, f"image exceeds {MAX_IMAGE_BYTES} bytes")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        media_type, (width, height) = "image/png", _png(data)
    elif data.startswith(b"\xff\xd8\xff"):
        media_type, (width, height) = "image/jpeg", _jpeg(data)
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        media_type, (width, height) = "image/gif", _gif(data)
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        media_type, (width, height) = "image/webp", _webp(data)
    else:
        raise _invalid("not a PNG, JPEG, GIF or WebP image (SVG, BMP, PDF and other formats are not supported)")
    if width < 1 or height < 1:
        raise _invalid("image has no pixels")
    if width > MAX_IMAGE_SIDE or height > MAX_IMAGE_SIDE:
        raise ToolFailure(ErrorCode.LIMIT_EXCEEDED,
                          f"image is {width}x{height}; at most {MAX_IMAGE_SIDE} pixels per side (resize it first)")
    return media_type, width, height


# --- session image directory ---------------------------------------------------------------------------

_memory_root = None
_memory_lock = threading.Lock()


def _process_root():
    """One temporary directory per process for sessions without a database (removed at exit)."""
    global _memory_root
    with _memory_lock:
        if _memory_root is None:
            _memory_root = Path(tempfile.mkdtemp(prefix="baseagent-images-"))
            weakref.finalize(_process_root, shutil.rmtree, str(_memory_root), ignore_errors=True)
        return _memory_root


def _session_component(session_id):
    if session_id is None:
        return "memory"
    if (not isinstance(session_id, str) or not session_id or session_id in {".", ".."}
            or "/" in session_id or "\\" in session_id or "\x00" in session_id):
        raise ValueError("session_id must be a safe path component")
    return session_id


class ImageStore:
    """Content-addressed image files of one session: ``images/<session id>/<sha256>`` beside the database
    (next to ``spill/``), or a per-process temporary directory without one."""

    def __init__(self, store):
        self.store = store

    def directory(self, session_id) -> Path:
        component = _session_component(session_id)
        if self.store is not None and getattr(self.store, "durable", False):
            return Path(self.store.path).parent / "images" / component
        return _process_root() / component

    def put(self, session_id, data: bytes) -> str:
        digest = sha256(data).hexdigest()
        folder = self.directory(session_id)
        target = folder / digest
        if self.get(session_id, digest) is not None:
            return digest
        folder.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=folder, prefix=".tmp-")
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
            os.replace(temporary, target)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        return digest

    def get(self, session_id, digest: str) -> bytes | None:
        """The stored bytes, or None when missing or changed (the hash no longer matches)."""
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            return None
        try:
            data = (self.directory(session_id) / digest).read_bytes()
        except OSError:
            return None
        if len(data) > MAX_IMAGE_BYTES or sha256(data).hexdigest() != digest:
            return None
        return data


# --- the tool ------------------------------------------------------------------------------------------

def disabled_reason(state) -> str | None:
    vision = (getattr(state, "metadata", None) or {}).get("vision") or {}
    return vision.get("disabled")


def view_image(workspace, path: str, *, context=None) -> dict:
    if not isinstance(path, str) or not path:
        raise _invalid("path must be a nonempty string")
    if context is None:
        raise ToolFailure(ErrorCode.EXECUTION_FAILED, "view_image needs a session context")
    reason = disabled_reason(context.state)
    if reason:
        raise ToolFailure(ErrorCode.PERMISSION_DENIED, f"image viewing is turned off for this session: {reason}")
    target = workspace._read_path(path)
    spilled = workspace._under_read_root(target)
    data = workspace.backend.read_bytes(str(target) if spilled else path, MAX_IMAGE_BYTES)
    media_type, width, height = identify(data)
    digest = ImageStore(context.store).put(context.state.session_id, data)
    display = str(target) if spilled else target.relative_to(workspace.root).as_posix()
    return {"path": display, "sha256": digest, "media_type": media_type, "width": width, "height": height,
            "bytes": len(data)}


def register_image_tool(registry, workspace):
    from functools import partial

    from .annotations import READ
    registry.register("view_image", description(workspace.vision_max_images),
                      {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
                       "additionalProperties": False},
                      partial(view_image, workspace), retry_safe=True, contextual=True, annotations=READ)

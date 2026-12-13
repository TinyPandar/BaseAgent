"""Shared helpers for the view_image tests (README plan/vision). Offline only, standard library only.

* ``png``: a deterministic noise PNG of any size (noise does not compress, so size follows width x height).
* ``image_parts`` / ``without_images``: find or drop the native image blocks of an OpenAI-compatible request
  (``{"type": "image_url", "image_url": {"url": "data:..."}}`` parts of a message's content list).
* ``text_leaks``: everything in the text part of a request that looks like image data.
* ``VisionModel``: a thread-safe scripted model that records each request per caller and answers the
  first-use probe (any image block that is not one of the test's own images) by itself with ``OK``.
"""

import base64
import binascii
import json
import random
import re
import struct
import threading
import zlib
from hashlib import sha256
from pathlib import Path

from baseagent.llm.response import ModelResponse, TokenUsage

BASE64_RUN = re.compile(r"[A-Za-z0-9+/]{4096,}={0,2}")   # the plan's ">= 4 KB contiguous base64" threshold
DATA_IMAGE = "data:image/"


def png(width, height, seed=0):
    """8-bit RGB noise PNG, written with zlib/struct only."""
    rng = random.Random(seed)
    raw = b"".join(b"\x00" + rng.randbytes(width * 3) for _ in range(height))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def jpeg(width, height, *, progressive=False):
    """Header-correct baseline (or progressive) JPEG: APP0, a frame header, a scan and EOI. Not decodable
    pixels -- identification only reads the header."""
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    frame = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    sof = (b"\xff\xc2" if progressive else b"\xff\xc0") + struct.pack(">H", 2 + len(frame)) + frame
    scan = b"\xff\xda" + struct.pack(">H", 12) + b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00" + b"\x12\x34" * 32
    return b"\xff\xd8" + app0 + sof + scan + b"\xff\xd9"


def gif(width, height):
    return (b"GIF89a" + struct.pack("<HHBBB", width, height, 0, 0, 0)
            + b"\x2c" + struct.pack("<HHHHB", 0, 0, width, height, 0) + b"\x02\x02\x44\x01\x00" + b"\x3b")


def webp(width, height, kind="VP8X"):
    if kind == "VP8X":
        body = b"\x00\x00\x00\x00" + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    elif kind == "VP8L":
        bits = (width - 1) | ((height - 1) << 14)
        body = b"\x2f" + bits.to_bytes(4, "little") + b"\x00" * 5
    else:
        body = b"\x00\x00\x00" + b"\x9d\x01\x2a" + struct.pack("<HH", width, height) + b"\x00" * 4
    chunk = kind.encode("ascii") + struct.pack("<I", len(body)) + body
    payload = b"WEBP" + chunk
    return b"RIFF" + struct.pack("<I", len(payload)) + payload


def call(identifier, name, arguments):
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def decode_data_url(url):
    """'data:<media type>;base64,<data>' -> (media type, bytes)."""
    header, _, data = url.partition(",")
    if not header.startswith("data:") or not header.endswith(";base64"):
        raise ValueError(f"not a base64 data URL: {url[:60]}")
    return header[len("data:"):-len(";base64")], base64.b64decode(data, validate=True)


def image_parts(messages):
    """-> [(message index, role, media type, bytes)] for every image_url part with a data URL."""
    found = []
    for index, message in enumerate(messages):
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                media_type, data = decode_data_url(part["image_url"]["url"])
                found.append((index, message.get("role"), media_type, data))
    return found


def without_images(messages):
    """A copy of the messages without their image_url parts (text parts are kept as they are)."""
    result = []
    for message in json.loads(json.dumps(messages)):
        if isinstance(message.get("content"), list):
            message["content"] = [part for part in message["content"]
                                  if not (isinstance(part, dict) and part.get("type") == "image_url")]
        result.append(message)
    return result


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def text_leaks(value, fragments=()):
    """Descriptions of image data found in plain text: data URLs, long base64 runs, known fragments."""
    leaks = []
    for text in strings(value):
        if DATA_IMAGE in text:
            leaks.append(f"data URL in text: {text[max(0, text.index(DATA_IMAGE) - 40):][:120]!r}")
        match = BASE64_RUN.search(text)
        if match:
            leaks.append(f"{len(match.group(0))}-character base64 run in text: {match.group(0)[:60]!r}...")
        for fragment in fragments:
            if fragment in text:
                leaks.append(f"image base64 fragment in text: {fragment[:24]!r}...")
    return leaks


def base64_fragments(data, count=5, size=64):
    """Fragments of the image's base64 encoding at 4-character boundaries (any re-encoding contains them)."""
    encoded = base64.b64encode(data).decode("ascii")
    offsets = [(len(encoded) * (index + 1) // (count + 1)) // 4 * 4 for index in range(count)]
    return [encoded[offset:offset + size] for offset in offsets]


def files_containing(root, needles, *, name_filter=None):
    """-> sorted relative paths of files under root that contain any of the byte strings."""
    hits = []
    for path in Path(root).rglob("*"):
        if not path.is_file() or (name_filter is not None and not name_filter(path)):
            continue
        content = path.read_bytes()
        if any(needle in content for needle in needles):
            hits.append(path.relative_to(root).as_posix())
    return sorted(hits)


def digest(data):
    return sha256(data).hexdigest()


class VisionModel:
    """Scripted fake model. ``main`` serves requests offering delegate_task, ``agent`` all others (the single
    agent or a worker). Steps are response dicts or callables(messages). A request carrying an image block
    that is not one of ``images`` is the first-use probe: it is answered with ``OK`` and ``probe_usage``,
    recorded in ``probes`` and does not consume a script step. Every response reports ``usage``.
    """

    def __init__(self, *, main=(), agent=(), images=(), usage=(300, 10), probe_usage=(300, 2), probe_error=None):
        self.scripts = {"main": list(main), "agent": list(agent)}
        self.images = {digest(data) for data in images}
        self.usage, self.probe_usage, self.probe_error = usage, probe_usage, probe_error
        self.lock = threading.Lock()
        self.requests = {"main": [], "agent": []}
        self.probes = []

    def all_requests(self):
        return [*self.requests["main"], *self.requests["agent"], *self.probes]

    def _respond(self, messages, tools):
        copy = {"messages": json.loads(json.dumps(messages)), "tools": json.loads(json.dumps(tools or []))}
        names = {tool["function"]["name"] for tool in tools or []}
        try:
            shown = {digest(data) for _, _, _, data in image_parts(messages)}
        except (ValueError, KeyError, TypeError, binascii.Error):
            shown = set()
        with self.lock:
            if shown - self.images:
                self.probes.append(copy)
                if self.probe_error is not None:
                    raise self.probe_error
                return self._response({"content": "OK"}, self.probe_usage)
            role = "main" if "delegate_task" in names else "agent"
            self.requests[role].append(copy)
            step = self.scripts[role].pop(0)
        if callable(step):
            step = step(messages)
        if isinstance(step, BaseException):
            raise step
        return self._response(step, step.get("usage", self.usage))

    @staticmethod
    def _response(step, usage):
        """``usage`` is (prompt, completion), or None for a response without usage."""
        message = {"role": "assistant", "content": step.get("content")}
        if step.get("tool_calls"):
            message["tool_calls"] = step["tool_calls"]
        return ModelResponse(message, TokenUsage(usage[0], usage[1], usage[0] + usage[1]) if usage else None)

    def complete(self, messages, tools):
        return self._respond(messages, tools)

    def complete_with_control(self, messages, tools, *, cancellation=None, timeout=None):
        return self._respond(messages, tools)

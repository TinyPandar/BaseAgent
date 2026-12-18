"""Images in model requests (opt-in --vision, docs/vision.md).

Hard rule: image data only ever travels as a native image block (OpenAI-compatible ``image_url`` with a data
URL; the Anthropic adapter converts it). It never appears in message text, a tool result, the session database,
an event, a checkpoint or a recording.

Per model request (agent/agent.py, after ContextPolicy.build):

1. ``attach``: in a copy of the request, a user message with a short label per image plus the image blocks is
   inserted after each batch of successful view_image results. Only view_image results count, only by sha256
   from the session image directory, and only the most recent ``max_images``. ``state.messages`` is untouched.
2. ``scrub``: image data pasted into text (data URLs, >= 4 KB base64 runs) is replaced by a placeholder.
3. ``check``: refuses to send unless image data is only in image blocks (of user messages) and the text part
   fits the byte budget. A refusal fails the turn without a request.
4. ``probe``: before the first real image of a session, one small generated image checks that the provider
   bills images as images. 5. ``reconcile``: every request with images checks ``prompt_tokens`` afterwards.
   A failed probe or reconciliation turns image sending off for the session.
"""

import base64
import json
import random
import re
import struct
import threading
import zlib
from dataclasses import dataclass
from urllib.parse import urlparse

from baseagent.kernel.context import input_bytes

DETAILS = ("auto", "low")
DEEPSEEK_IMAGE_TOKENS = 1024     # documented upper bound per image (api-docs.deepseek.com/guides/vision)
DEFAULT_IMAGE_TOKENS = 4096      # elsewhere: generous, the check looks for tenfold anomalies
PROBE_MARGIN_TOKENS = 2048
MESSAGE_MARGIN_TOKENS = 32
LABEL_PATH_CHARS = 200
# Text bytes reserved per attachable image for its label (ContextPolicy runs with this much less), plus one
# message envelope per image, so the text part still fits the budget after attaching.
LABEL_RESERVE_BYTES = 400
DATA_URL = re.compile(r"data:image/[A-Za-z0-9.+-]*;base64,[A-Za-z0-9+/=]*")
BASE64_RUN = re.compile(r"[A-Za-z0-9+/]{4096,}={0,2}")
PROBE_PROMPT = "回复 OK"


class VisionRequestRejected(Exception):
    """The pre-send check failed: the request is not sent."""


class VisionBillingError(Exception):
    """The provider billed images as text (or did not report usage for a request with images)."""


@dataclass(frozen=True)
class VisionSettings:
    max_images: int = 4
    detail: str = "auto"
    image_token_cap: int = DEFAULT_IMAGE_TOKENS
    provider: str | None = None
    endpoint: str | None = None
    model: str | None = None

    @property
    def probe_key(self) -> str:
        return json.dumps([self.provider, self.endpoint, self.model, self.detail], ensure_ascii=False)

    def contract(self) -> dict:
        return {"max_images": self.max_images, "detail": self.detail, "image_token_cap": self.image_token_cap}


def default_image_token_cap(endpoint):
    host = urlparse(endpoint).hostname if isinstance(endpoint, str) else None
    return DEEPSEEK_IMAGE_TOKENS if host == "api.deepseek.com" else DEFAULT_IMAGE_TOKENS


def settings_from(runtime_config) -> VisionSettings | None:
    """The run's vision settings from ``runtime_config["vision"]``, or None when vision is off."""
    if not isinstance(runtime_config, dict) or runtime_config.get("vision") is None:
        return None
    value = runtime_config["vision"]
    if not isinstance(value, dict) or set(value) - {"max_images", "detail", "image_token_cap"}:
        raise ValueError("vision settings must be {max_images, detail, image_token_cap}")
    max_images = value.get("max_images", 4)
    detail = value.get("detail", "auto")
    cap = value.get("image_token_cap") or default_image_token_cap(runtime_config.get("endpoint"))
    if type(max_images) is not int or not 1 <= max_images <= 20:
        raise ValueError("vision max_images must be an integer 1-20")
    if detail not in DETAILS:
        raise ValueError("vision detail must be auto or low")
    if type(cap) is not int or not 1 <= cap <= 1_000_000:
        raise ValueError("vision image_token_cap must be a positive integer")
    return VisionSettings(max_images, detail, cap, runtime_config.get("provider"), runtime_config.get("endpoint"),
                          runtime_config.get("model"))


# --- notices ---------------------------------------------------------------------------------------------

_notice = None


def set_notice(callback):
    """Where a one-line "image sending turned off" notice goes (the CLI prints it on stderr)."""
    global _notice
    _notice = callback


def _announce(text):
    if _notice is not None:
        try:
            _notice(text)
        except Exception:  # noqa: BLE001 -- a display problem must not change the run
            pass


# --- request projection ----------------------------------------------------------------------------------

def image_part(media_type, data, detail):
    image = {"url": f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"}
    if detail == "low":
        image["detail"] = "low"
    return {"type": "image_url", "image_url": image}


def is_image_part(part):
    return isinstance(part, dict) and part.get("type") == "image_url"


def _view_results(messages):
    """[(index of the batch's last tool message, call_id, data)] of successful view_image results, in order."""
    names = {}
    found = []
    batch_end = {}
    current = None
    for index, message in enumerate(messages):
        role = message.get("role")
        if role == "assistant":
            current = index
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("id") and isinstance(call.get("function"), dict):
                    names[call["id"]] = call["function"].get("name")
        elif role == "tool" and current is not None:
            batch_end[current] = index
            call_id = message.get("tool_call_id")
            if names.get(call_id) != "view_image" or not isinstance(message.get("content"), str):
                continue
            try:
                result = json.loads(message["content"])
            except (ValueError, RecursionError):
                continue
            data = result.get("data") if isinstance(result, dict) else None
            if (isinstance(result, dict) and result.get("ok") is True and result.get("error") is None
                    and isinstance(data, dict) and isinstance(data.get("sha256"), str)):
                found.append((current, call_id, data))
        else:
            current = None if role != "tool" else current
    return [(batch_end[batch], call_id, data) for batch, call_id, data in found]


def _label(call_id, data):
    path = str(data.get("path", ""))
    if len(path) > LABEL_PATH_CHARS:
        path = "..." + path[-LABEL_PATH_CHARS:]
    return f"[view_image {str(call_id)[:64]}: {path}]"


def attach(messages, state, images, settings, *, enabled=True, off_reason=None):
    """-> (messages to send, number of images attached, [(label, sha256)]).

    ``images`` is the session ImageStore. With ``enabled`` False the batches get a text note instead of images.
    """
    results = _view_results(messages)
    if not results:
        return messages, 0, []
    chosen = results[-settings.max_images:]
    inserts = {}
    attached = []
    from baseagent.tools.images import identify
    for after, call_id, data in chosen:
        label = _label(call_id, data)
        parts = inserts.setdefault(after, [])
        if not enabled:
            parts.append({"type": "text", "text": f"{label} not attached: image sending is turned off for this "
                                                  f"session ({off_reason})"})
            continue
        content = images.get(state.session_id, data["sha256"])
        try:
            media_type = identify(content)[0] if content is not None else None
        except Exception:  # noqa: BLE001 -- a stored file that is no image is treated as missing
            media_type = None
        if media_type is None:
            parts.append({"type": "text", "text": f"{label} not attached: the stored image is missing or changed; "
                                                  "call view_image again"})
            continue
        parts.append({"type": "text", "text": label})
        parts.append(image_part(media_type, content, settings.detail))
        attached.append((label, data["sha256"]))
    projected = []
    for index, message in enumerate(messages):
        projected.append(message)
        if index in inserts:
            projected.append({"role": "user", "content": inserts[index]})
    return projected, len(attached), attached


LABEL = re.compile(r"^\[view_image [^:\]]*: (.*)\]$")


def without_image_blocks(messages):
    """A copy for the side chat (agent/side.py): every image block becomes the text "[图片：<path>，侧聊不附图]"."""
    result = []
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list) or not any(is_image_part(part) for part in content):
            result.append(message)
            continue
        parts, path = [], None
        for part in content:
            if is_image_part(part):
                parts.append({"type": "text", "text": f"[图片：{path or '未知路径'}，侧聊不附图]"})
                path = None
                continue
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                label = LABEL.match(part["text"])
                path = label.group(1) if label else path
            parts.append(part)
        result.append({**message, "content": parts})
    return result


def _placeholder(match):
    size = len(match.group(0).encode("utf-8"))
    return f"[已省略 {max(1, -(-size // 1024))} KB base64 数据]"


def scrub_text(text):
    return BASE64_RUN.sub(_placeholder, DATA_URL.sub(_placeholder, text))


def scrub(messages):
    """Replace image data pasted into any text (contents, text parts, tool results, tool call arguments)."""
    changed = 0

    def clean(text):
        nonlocal changed
        value = scrub_text(text)
        changed += value != text
        return value

    result = []
    for message in messages:
        message = dict(message)
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = clean(content)
        elif isinstance(content, list):
            message["content"] = [part if is_image_part(part) or not isinstance(part, dict)
                                  else {**part, "text": clean(part["text"])} if isinstance(part.get("text"), str)
                                  else part for part in content]
        if message.get("tool_calls"):
            calls = []
            for call in message["tool_calls"]:
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict) and isinstance(function.get("arguments"), str):
                    call = {**call, "function": {**function, "arguments": clean(function["arguments"])}}
                calls.append(call)
            message["tool_calls"] = calls
        result.append(message)
    return result, changed


def text_only(messages):
    return [{**message, "content": [part for part in message["content"] if not is_image_part(part)]}
            if isinstance(message.get("content"), list) else message for message in messages]


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def check(messages, tools, max_bytes):
    """Raise VisionRequestRejected unless image data is only in user-message image blocks and the text fits."""
    for message in messages:
        content = message.get("content")
        if isinstance(content, list) and any(is_image_part(part) for part in content) and message.get("role") != "user":
            raise VisionRequestRejected(f"image block in a {message.get('role')} message")
        if isinstance(content, list):
            for part in content:
                if is_image_part(part):
                    url = (part.get("image_url") or {}).get("url") if isinstance(part.get("image_url"), dict) else None
                    if not isinstance(url, str) or not url.startswith("data:image/"):
                        raise VisionRequestRejected("image block without an image data URL")
    text = text_only(messages)
    for value in _strings({"messages": text, "tools": tools}):
        if "data:image/" in value or BASE64_RUN.search(value):
            raise VisionRequestRejected("image data in the text part of the request")
    size = input_bytes(text, tools)
    if size > max_bytes:
        raise VisionRequestRejected(f"text part needs {size} bytes; limit is {max_bytes}")
    return size


# --- probe and reconciliation ----------------------------------------------------------------------------

_probe_image = None
_probe_lock = threading.Lock()
_process_probes = {}          # probe key -> {"result": ..., ...}; shared by workers of this process
_key_locks = {}


def probe_image():
    """A 96x96 RGB noise PNG (about 27 KB), generated with zlib; the same bytes every time."""
    global _probe_image
    with _probe_lock:
        if _probe_image is None:
            rng = random.Random(96)
            raw = b"".join(b"\x00" + rng.randbytes(96 * 3) for _ in range(96))

            def chunk(tag, data):
                return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

            _probe_image = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 96, 96, 8, 2, 0, 0, 0))
                            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
        return _probe_image


def probe_messages(settings):
    return [{"role": "user", "content": [{"type": "text", "text": PROBE_PROMPT},
                                         image_part("image/png", probe_image(), settings.detail)]}]


def judge_probe(usage, text_bytes):
    """-> (result, prompt_tokens, limit); result is passed / billed_as_text / no_usage."""
    limit = text_bytes + PROBE_MARGIN_TOKENS
    if usage is None:
        return "no_usage", None, limit
    if usage.prompt_tokens > limit:
        return "billed_as_text", usage.prompt_tokens, limit
    return "passed", usage.prompt_tokens, limit


REASONS = {
    "billed_as_text": "the provider billed the probe image as text",
    "unsupported": "the provider rejected images (400)",
    "no_usage": "the provider reported no usage for the probe, so image billing cannot be checked",
    "reconcile_billed_as_text": "the provider billed a request's images as text",
    "reconcile_no_usage": "the provider reported no usage for a request with images",
}


def key_lock(key):
    with _probe_lock:
        return _key_locks.setdefault(key, threading.Lock())


def known_probe(state, key):
    recorded = ((state.metadata.get("vision") or {}).get("probes") or {}).get(key)
    if recorded is not None:
        return recorded
    with _probe_lock:
        return _process_probes.get(key)


def record_probe(state, key, outcome):
    state.metadata.setdefault("vision", {}).setdefault("probes", {})[key] = outcome
    with _probe_lock:
        _process_probes[key] = outcome


def disable(state, reason_code, checkpoint, **fields):
    vision = state.metadata.setdefault("vision", {})
    if vision.get("disabled"):
        return
    vision["disabled"] = REASONS.get(reason_code, reason_code)
    checkpoint("vision_disabled", reason=reason_code, **fields)
    _announce(f"Note: image sending is turned off for session {state.session_id}: {vision['disabled']}. "
              "view_image now returns an error; see docs/vision.md.")


def reconcile_limit(text_bytes, images, messages, settings):
    return text_bytes + images * settings.image_token_cap + PROBE_MARGIN_TOKENS + MESSAGE_MARGIN_TOKENS * len(messages)


def unwrap(model):
    """The probe must not reach a chat display: call the model under the live-reply wrapper."""
    try:
        from baseagent.chat.live import LiveReplyModel
    except ImportError:  # pragma: no cover
        return model
    while isinstance(model, LiveReplyModel):
        model = model.inner
    return model


def dispatch(model, messages, *, cancellation, remaining):
    model = unwrap(model)
    if hasattr(model, "complete_with_control"):
        return model.complete_with_control(messages, [], cancellation=cancellation, timeout=remaining)
    if remaining is not None and hasattr(model, "complete_with_timeout"):
        return model.complete_with_timeout(messages, [], timeout=max(0.001, remaining))
    return model.complete(messages, [])

"""read_file on a binary file: a clear refusal the model can act on, never the bytes as text."""
import config_isolation  # noqa: F401 -- no real .env or trust store, also under unittest
from vision_helpers import png

from baseagent.agent.state import State
from baseagent.tools.context import ToolContext
from baseagent.tools.result import ErrorCode
from baseagent.tools.workspace import Workspace, binary_kind, coding_tools


def context():
    return ToolContext(State(session_id="binary-test", turn_id="t1"), lambda *args, **kwargs: None)


def read(root, path, **options):
    return coding_tools(Workspace(root, **options)).execute("read_file", {"path": path}, context=context())


def test_image_points_to_view_image_only_with_vision(tmp_path):
    data = png(40, 40)
    (tmp_path / "shot.png").write_bytes(data)
    plain = read(tmp_path, "shot.png")
    assert not plain.ok and plain.error.code == ErrorCode.INVALID_ARGUMENTS
    assert plain.error.message == (f"shot.png is a binary file (image/png, {len(data)} bytes) and cannot be read "
                                   "as text; refer to it by its path, or inspect it with a command if one is available")
    assert "view_image" not in plain.error.message
    seen = read(tmp_path, "shot.png", vision=True)
    assert not seen.ok and seen.error.message.endswith("use view_image to look at it")


def test_valid_utf8_with_nul_bytes_is_binary(tmp_path):
    (tmp_path / "data.bin").write_bytes(b"abc\x00\x00def\n" * 50)
    result = read(tmp_path, "data.bin")
    assert not result.ok and result.error.code == ErrorCode.INVALID_ARGUMENTS
    assert "binary file (binary data, 450 bytes)" in result.error.message


def test_nul_after_the_sniffed_prefix_is_still_text(tmp_path):
    (tmp_path / "late.txt").write_bytes(b"x" * 9000 + b"\x00\n")
    assert read(tmp_path, "late.txt").ok


def test_text_is_unchanged(tmp_path):
    (tmp_path / "notes.md").write_bytes("héllo\nworld\n".encode("utf-8"))
    result = read(tmp_path, "notes.md")
    assert result.ok and result.data["content"] == "héllo\nworld\n"


def test_kinds():
    assert binary_kind(b"%PDF-1.7") == "application/pdf"
    assert binary_kind(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert binary_kind(b"PK\x03\x04rest") == "application/zip"
    assert binary_kind(b"\x00\x01") == "binary data"

"""view_image: format identification, the session image store and the tool itself (README plan/vision).

V3 | The four formats are identified with correct width/height from their headers, whatever the file is
     called; SVG / BMP / PDF / text / truncated files are rejected (invalid_arguments); files above 3.75 MB
     or 8000 pixels per side are refused with limit_exceeded.
V4 | Paths: escaping the workspace, "..", symlinks out of it and protected paths fail exactly as with
     read_file; a Docker backend (fake runner) is read through the backend.
"""

import os
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path

import config_isolation  # noqa: F401 -- no real .env or trust store, also under unittest
from vision_helpers import gif, jpeg, png, webp

from baseagent.agent.state import State
from baseagent.tools.context import ToolContext
from baseagent.tools.images import MAX_IMAGE_BYTES, ImageStore, identify
from baseagent.tools.result import ErrorCode, ToolFailure
from baseagent.tools.workspace import Workspace, coding_tools


def context(session_id="images-test", store=None):
    return ToolContext(State(session_id=session_id, turn_id="t1"), lambda *args, **kwargs: None, store=store)


class IdentifyTests(unittest.TestCase):
    """V3."""

    def test_four_formats_and_their_dimensions(self):
        cases = [(png(37, 21), "image/png", 37, 21), (jpeg(640, 480), "image/jpeg", 640, 480),
                 (jpeg(33, 7, progressive=True), "image/jpeg", 33, 7), (gif(300, 200), "image/gif", 300, 200),
                 (webp(1920, 1080), "image/webp", 1920, 1080), (webp(17, 9, "VP8L"), "image/webp", 17, 9),
                 (webp(800, 600, "VP8 "), "image/webp", 800, 600)]
        for data, media_type, width, height in cases:
            with self.subTest(media_type=media_type, size=(width, height)):
                self.assertEqual(identify(data), (media_type, width, height))

    def test_rejected_formats_and_broken_files(self):
        bad = {
            "svg": b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>',
            "bmp": b"BM" + b"\x00" * 60,
            "pdf": b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n",
            "text": "hello, 世界\n".encode("utf-8"),
            "empty": b"",
            "truncated png": png(40, 40)[:-20],
            "truncated jpeg": jpeg(40, 40)[:-2],
            "truncated gif": gif(40, 40)[:-1],
            "truncated webp": webp(40, 40)[:-3],
            "zero-sized png": png(1, 1).replace(b"\x00\x00\x00\x01\x00\x00\x00\x01", b"\x00" * 8, 1),
        }
        for name, data in bad.items():
            with self.subTest(name):
                with self.assertRaises(ToolFailure) as raised:
                    identify(data)
                self.assertEqual(raised.exception.code, ErrorCode.INVALID_ARGUMENTS)

    def test_limits(self):
        for data in (webp(8001, 10), webp(10, 8001), gif(9000, 9000)):
            with self.assertRaises(ToolFailure) as raised:
                identify(data)
            self.assertEqual(raised.exception.code, ErrorCode.LIMIT_EXCEEDED)
        self.assertEqual(identify(webp(8000, 8000)), ("image/webp", 8000, 8000))
        with self.assertRaises(ToolFailure) as raised:
            identify(png(10, 10) + b"\x00" * MAX_IMAGE_BYTES)
        self.assertEqual(raised.exception.code, ErrorCode.LIMIT_EXCEEDED)


class ViewImageToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = Workspace(self.root, vision=True)
        self.tools = coding_tools(self.workspace)

    def view(self, path, ctx=None):
        return self.tools.execute("view_image", {"path": path}, context=ctx or context())

    def test_registration_contract_and_metadata_result(self):
        spec = next(spec for spec in self.tools.specs() if spec["function"]["name"] == "view_image")
        self.assertEqual(spec["function"]["parameters"]["required"], ["path"])
        self.assertIn("4 most recently viewed", spec["function"]["description"])
        self.assertTrue(self.tools.retry_safe("view_image"))
        self.assertTrue(self.tools.capability_contract["vision"])
        data = gif(12, 34)
        (self.root / "pics").mkdir()
        (self.root / "pics" / "a.gif").write_bytes(data)
        result = self.view("pics/a.gif")
        self.assertTrue(result.ok, result)
        self.assertEqual(result.data, {"path": "pics/a.gif", "sha256": sha256(data).hexdigest(), "media_type": "image/gif",
                                       "width": 12, "height": 34, "bytes": len(data)})
        self.assertEqual(ImageStore(None).get("images-test", sha256(data).hexdigest()), data)

    def test_max_images_reaches_the_description(self):
        tools = coding_tools(Workspace(self.root, vision=True, vision_max_images=2))
        spec = next(spec for spec in tools.specs() if spec["function"]["name"] == "view_image")
        self.assertIn("2 most recently viewed", spec["function"]["description"])
        for value in (0, 21, True, "4"):
            with self.assertRaises(ValueError):
                Workspace(self.root, vision=True, vision_max_images=value)

    def test_extension_is_ignored(self):
        (self.root / "photo.txt").write_bytes(jpeg(20, 10))
        (self.root / "fake.png").write_bytes(b"just text pretending to be a png")
        self.assertEqual(self.view("photo.txt").data["media_type"], "image/jpeg")
        self.assertEqual(self.view("fake.png").error.code, ErrorCode.INVALID_ARGUMENTS)

    def test_tool_limits_and_missing_file(self):
        (self.root / "huge.png").write_bytes(png(10, 10) + b"\x00" * MAX_IMAGE_BYTES)
        (self.root / "wide.webp").write_bytes(webp(8001, 2))
        self.assertEqual(self.view("huge.png").error.code, ErrorCode.LIMIT_EXCEEDED)
        self.assertEqual(self.view("wide.webp").error.code, ErrorCode.LIMIT_EXCEEDED)
        self.assertEqual(self.view("absent.png").error.code, self.tools.execute(
            "read_file", {"path": "absent.png"}, context=context()).error.code)

    def test_disabled_session_refuses_with_its_reason(self):
        (self.root / "a.png").write_bytes(png(4, 4))
        ctx = context()
        ctx.state.metadata["vision"] = {"disabled": "the provider billed the probe image as text"}
        result = self.view("a.png", ctx)
        self.assertEqual(result.error.code, ErrorCode.PERMISSION_DENIED)
        self.assertIn("billed the probe image as text", result.error.message)

    def test_durable_store_lives_beside_the_database(self):
        from baseagent.session import SessionStore
        store = SessionStore(self.root / ".state" / "sessions.sqlite3")
        data = png(5, 6)
        (self.root / "a.png").write_bytes(data)
        self.assertTrue(self.view("a.png", context("s1", store)).ok)
        stored = self.root / ".state" / "images" / "s1" / sha256(data).hexdigest()
        self.assertEqual(stored.read_bytes(), data)
        images = ImageStore(store)
        self.assertEqual(images.get("s1", sha256(data).hexdigest()), data)
        stored.write_bytes(b"changed")                                    # tampered: the hash no longer matches
        self.assertIsNone(images.get("s1", sha256(data).hexdigest()))
        self.assertIsNone(images.get("s1", "../" + "0" * 61))
        with self.assertRaises(ValueError):
            images.directory("../escape")


class PathSafetyTests(unittest.TestCase):
    """V4: the same refusals as read_file, through the same backend."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "work"
        self.root.mkdir()
        (self.base / "outside.png").write_bytes(png(3, 3))
        db = self.root / ".state" / "sessions.sqlite3"
        db.parent.mkdir()
        db.write_bytes(png(3, 3))
        for folder in (".git", ".baseagent", ".venv"):
            (self.root / folder).mkdir()
            (self.root / folder / "x.png").write_bytes(png(3, 3))
        (self.root / ".env").write_bytes(png(3, 3))
        self.tools = coding_tools(Workspace(self.root, vision=True, protected_paths=[db]))

    def assertSameAsReadFile(self, path):
        image = self.tools.execute("view_image", {"path": path}, context=context())
        text = self.tools.execute("read_file", {"path": path}, context=context())
        self.assertFalse(image.ok, path)
        self.assertEqual((image.error.code, image.error.message), (text.error.code, text.error.message), path)

    def test_escapes_and_protected_paths(self):
        for path in ("../outside.png", "sub/../../outside.png", str(self.base / "outside.png"), ".git/x.png",
                     ".baseagent/x.png", ".venv/x.png", ".env", ".state/sessions.sqlite3"):
            with self.subTest(path):
                self.assertSameAsReadFile(path)

    def test_symlink_out_of_the_workspace(self):
        try:
            os.symlink(self.base / "outside.png", self.root / "link.png")
            os.symlink(self.base, self.root / "linkdir", target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable here: {exc}")
        self.assertSameAsReadFile("link.png")
        self.assertSameAsReadFile("linkdir/outside.png")

    def test_docker_backend_reads_through_the_backend(self):
        from baseagent.backends import DockerBackend
        from baseagent.testing.docker import FakeDocker
        runner = FakeDocker()
        data = jpeg(64, 48)
        (self.root / "shot.jpg").write_bytes(data)
        backend = DockerBackend(self.root, runner=runner, owner=False)
        self.addCleanup(backend.close)
        tools = coding_tools(Workspace(backend=backend, vision=True))
        (self.root / "probe.txt").write_bytes(b"x\n")
        plain = tools.execute("read_file", {"path": "probe.txt"}, context=context())
        if not plain.ok:
            # Some hosts cannot run the fake runner's file helper at all (the repository's own Docker CLI tests
            # fail there as well); the in-memory backend test below still covers reading through a backend.
            self.skipTest(f"fake Docker runner cannot read files on this host: {plain.error.message}")
        before = len(runner.calls)
        result = tools.execute("view_image", {"path": "shot.jpg"}, context=context())
        self.assertTrue(result.ok, result)
        self.assertEqual((result.data["media_type"], result.data["width"], result.data["height"]), ("image/jpeg", 64, 48))
        self.assertTrue(any(argv[1] == "exec" for argv in runner.calls[before:]), "the read must go through docker exec")
        self.assertEqual(tools.execute("view_image", {"path": "../outside.png"}, context=context()).error.code,
                         ErrorCode.PERMISSION_DENIED)

    def test_non_host_backend_is_read_through_read_bytes_with_the_image_limit(self):
        data = webp(30, 20, "VP8L")
        backend = MemoryBackend(self.base / "absent-environment", {"pics/a.webp": data})
        tools = coding_tools(Workspace(backend=backend, vision=True))
        result = tools.execute("view_image", {"path": "pics/a.webp"}, context=context())
        self.assertTrue(result.ok, result)
        self.assertEqual(result.data["sha256"], sha256(data).hexdigest())
        self.assertEqual(backend.calls, [("pics/a.webp", MAX_IMAGE_BYTES)])
        self.assertFalse(backend.root.exists())
        for path in ("../x.png", ".env"):
            self.assertEqual(tools.execute("view_image", {"path": path}, context=context()).error.code,
                             ErrorCode.PERMISSION_DENIED)
        self.assertEqual(len(backend.calls), 1)               # refused before any backend read


class MemoryBackend:
    """A workspace backend without a host directory (like tests/test_backends.py)."""

    def __init__(self, root, files):
        self.root, self.files, self.calls, self.protected_paths = root, files, [], ()

    def contract(self):
        return {"kind": "test-memory"}

    def resolve_path(self, path):
        return Path(os.path.abspath(self.root / path))

    def read_bytes(self, path, limit=200_000):
        self.calls.append((path, limit))
        value = self.files[path]
        if len(value) > limit:
            raise ToolFailure(ErrorCode.LIMIT_EXCEEDED, "too large")
        return value

    def file_hash(self, path):
        return sha256(self.files[path]).hexdigest() if path in self.files else "missing"

    def get_instructions(self, path="."):
        return {"scope": ".", "instructions": [], "digest": "0" * 64}

    def search_files(self, query, glob="**/*"):
        return []

    def write_file(self, *args):
        raise ToolFailure(ErrorCode.PERMISSION_DENIED, "read-only")

    def delete_file(self, *args):
        raise ToolFailure(ErrorCode.PERMISSION_DENIED, "read-only")

    def execute(self, argv, *, timeout, output_limit=20_000, cancellation=None):
        raise ToolFailure(ErrorCode.PERMISSION_DENIED, "no commands")


if __name__ == "__main__":
    unittest.main()

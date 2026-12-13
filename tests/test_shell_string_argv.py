"""Opt-in run_command string form (Terminal-Bench runner): a string runs as bash -lc; off by default."""

import tempfile
import unittest
from unittest import mock

from baseagent.tools.result import ToolResult
from baseagent.tools.workspace import Workspace, coding_tools


class ShellStringArgvTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def tools(self, **options):
        workspace = Workspace(self.temp.name, allow_write=True, allow_command=True, **options)
        return workspace, coding_tools(workspace)

    def test_default_keeps_argv_a_list_without_a_shell(self):
        workspace, tools = self.tools()
        self.assertEqual(workspace.command_argv("echo hi"), "echo hi")
        result = tools.execute("run_command", {"argv": "echo hi"})
        self.assertFalse(result.ok)
        self.assertIn("expected array, got string", result.error.message)
        spec = next(s for s in tools.specs() if s["function"]["name"] == "run_command")
        self.assertEqual(spec["function"]["parameters"]["properties"]["argv"]["type"], "array")

    def test_opt_in_runs_a_string_through_bash_lc(self):
        workspace, tools = self.tools(shell_string_argv=True)
        self.assertEqual(workspace.command_argv("ls | wc -l"), ["bash", "-lc", "ls | wc -l"])
        self.assertEqual(workspace.command_argv(["ls", "-la"]), ["ls", "-la"])
        self.assertEqual(workspace.command_argv("   "), "   ")    # blank stays invalid
        seen = []

        def fake_run(argv, timeout, **kwargs):
            seen.append(argv)
            return ToolResult(data={"exit_code": 0, "stdout": "", "stderr": ""})

        with mock.patch.object(workspace, "_run_bounded_command", side_effect=fake_run):
            self.assertTrue(tools.execute("run_command", {"argv": "echo a && echo b"}).ok)
            self.assertTrue(tools.execute("run_command", {"argv": ["echo", "c"]}).ok)
        self.assertEqual(seen, [["bash", "-lc", "echo a && echo b"], ["echo", "c"]])
        self.assertFalse(tools.execute("run_command", {"argv": ""}).ok)
        self.assertFalse(tools.execute("run_command", {"argv": 5}).ok)


if __name__ == "__main__":
    unittest.main()

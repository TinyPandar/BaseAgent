"""Invalid-argument errors tell the model what the schema wanted, without echoing argument values."""

import unittest

from baseagent.kernel.tools import ToolRegistry

SECRET = "sk-should-never-appear-0123456789"


def registry():
    tools = ToolRegistry()
    tools.register("run", "run argv",
                   {"type": "object", "additionalProperties": False, "required": ["argv"],
                    "properties": {"argv": {"type": "array", "items": {"type": "string"}},
                                   "sha": {"type": "string", "pattern": "^[0-9a-f]{64}$",
                                           "description": "sha256 of the file"},
                                   "mode": {"type": "string", "enum": ["fast", "safe"]}}},
                   lambda **kwargs: {"ok": True})
    return tools


class SchemaHintTests(unittest.TestCase):
    def message(self, arguments):
        result = registry().execute("run", arguments)
        self.assertFalse(result.ok)
        self.assertEqual(result.error.code.value, "invalid_arguments")
        self.assertNotIn(SECRET, result.error.message)
        return result.error.message

    def test_type_names_expected_and_received_type(self):
        self.assertEqual(self.message({"argv": "echo " + SECRET}),
                         "argv: schema rule 'type' failed: expected array, got string "
                         "(a JSON array of string values, not one string)")
        self.assertIn("argv.0: schema rule 'type' failed: expected string, got array",
                      self.message({"argv": [["echo", SECRET]]}))

    def test_required_additional_pattern_and_enum(self):
        self.assertEqual(self.message({}), "$: schema rule 'required' failed: missing argv")
        self.assertEqual(self.message({"argv": ["x"], "timeout_s": 1}),
                         "$: schema rule 'additionalProperties' failed: unexpected timeout_s; allowed: argv, mode, sha")
        # A value-like field name is counted, never shown.
        self.assertEqual(self.message({"argv": ["x"], SECRET: 1}),
                         "$: schema rule 'additionalProperties' failed: unexpected 1 field(s); allowed: argv, mode, sha")
        self.assertIn("must match ^[0-9a-f]{64}$ (sha256 of the file)", self.message({"argv": ["x"], "sha": SECRET}))
        self.assertIn('allowed values "fast", "safe"', self.message({"argv": ["x"], "mode": SECRET}))


if __name__ == "__main__":
    unittest.main()

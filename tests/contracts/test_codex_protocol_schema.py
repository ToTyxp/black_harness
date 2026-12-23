"""Check the runner's wire traffic against both local Codex schema exports."""

import unittest

from tests.contracts._codex_protocol import verify_codex_protocol_schemas


class CodexProtocolSchemaTest(unittest.TestCase):
    def test_protocol(self):
        verify_codex_protocol_schemas(self)

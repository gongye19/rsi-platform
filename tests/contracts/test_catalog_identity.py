"""Published native bundle catalog revisions must stay readable by later builds."""
import unittest

from rsi_platform.integrations.harnesses.runtimes import catalog_revision

_OPENCODE_V1 = "6b40213ec49b7a21b7e9c8b0adb7a72bae10a2448bf6b6504048a779d3c78d0d"

# Captured from the catalog shipped before the layout refactor.
_PUBLISHED = {
    ("opencode", "1.18.31"): _OPENCODE_V1,
    ("opencode", "1.18.32"): _OPENCODE_V1,
    ("opencode", "2.5.1"): "a8d82bb2ec5dbae7225c7a4fd7de8bb241ae94a9b933cf25df46a594261d5a09",
}


class CatalogIdentityTest(unittest.TestCase):
    def test_native_coordinates_preserve_published_catalog_revisions(self):
        for (family, version), revision in _PUBLISHED.items():
            with self.subTest(family=family, version=version):
                self.assertEqual(catalog_revision(family, version), revision)

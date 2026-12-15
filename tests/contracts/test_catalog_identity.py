"""Published native bundle catalog revisions must stay readable by later builds."""
import unittest

from rsi_platform.integrations.harnesses.runtimes import catalog_revision
from rsi_platform.integrations.harnesses.registry import catalog_records
from rsi_platform.protocols.model import digest

_OPENCODE_V1 = "6b40213ec49b7a21b7e9c8b0adb7a72bae10a2448bf6b6504048a779d3c78d0d"

# Captured from the catalog shipped before the layout refactor.
_PUBLISHED = {
    ("opencode", "1.18.31"): _OPENCODE_V1,
    ("opencode", "1.18.32"): _OPENCODE_V1,
    ("opencode", "1.18.33"): _OPENCODE_V1,
    ("opencode", "2.4.0"): "74e26cf09f528d2af852537b71e289e7919885d6b6a571da21fd1a91830b07b9",
    ("opencode", "2.4.6"): "a32c1ed73006e322413661ce9ac969a96052f8aea864389c0a01f06612b7da2a",
    ("dsh", "0.2.2-rc.5"): "61bbb8de8d192933b046d661999efc866722f90bd3e18f0a72c69421eed2061c",
    ("dsh", "0.2.3-alpha.3"): "6e423b6988fc8fe7626d0e875bc8f26aa34d0f1367fdcf7e0bf67c01695ec480",
    ("dsh", "0.2.3-alpha.4"): "05a251e1f7605cd31f557b3023622f2bdcb4ed8cfe9aeb49f7f5e01e0426e80b",
    ("claude-code", "2.1.334"): "d02ed1d1bf353a2319d57a5555bfad7761748dff6a5dd4d38df8269120504415",
}


class CatalogIdentityTest(unittest.TestCase):
    def test_native_coordinates_preserve_published_catalog_revisions(self):
        for (family, version), revision in _PUBLISHED.items():
            with self.subTest(family=family, version=version):
                self.assertEqual(catalog_revision(family, version), revision)

    def test_legacy_bindings_keep_their_original_identity(self):
        legacy = {f"{item['family']}/{item['version']}": {"catalog_revision": item["catalog_revision"],
                                                      "components": item["components"]}
                  for item in catalog_records()}
        self.assertEqual(digest(legacy), "88ea849d0fcd6a9dc66e83632166ddf4fe7c6dbd72dcb167495abf0dd9fc6c3e")

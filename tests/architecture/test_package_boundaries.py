"""Keep the runtime, optimizer, Benchmark, and business interfaces independent."""
from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from importlib.util import resolve_name
from pathlib import Path

import rsi_platform

_ALLOWED = {
    "application": set(),
    "application.bootstrap": {"protocols", "integrations", "infrastructure", "application.experiments", "application.releases"},
    "application.experiments": {"protocols", "integrations", "application.releases"},
    "application.releases": {"protocols", "integrations.harnesses", "infrastructure.files"},
    "integrations": set(),
    "integrations.harnesses": {"protocols"},
    "integrations.businesses": {"protocols", "integrations.harnesses", "infrastructure.http"},
    "integrations.benchmarks": {"protocols", "infrastructure.http"},
    "integrations.optimizers": {"protocols", "integrations.harnesses"},
    "infrastructure": {"protocols", "integrations.harnesses", "integrations.optimizers", "application.experiments.ports"},
    "receiver": {"protocols", "integrations.harnesses", "infrastructure.files", "infrastructure.git"},
    "protocols": set(),
}


class PackageBoundariesTest(unittest.TestCase):
    def test_dependencies_follow_package_ownership(self):
        package_dir = Path(rsi_platform.__file__).parent
        paths = tuple(package_dir.rglob("*.py"))
        modules = set()
        for path in paths:
            relative = path.relative_to(package_dir)
            parts = relative.parent.parts if path.stem == "__init__" else relative.with_suffix("").parts
            modules.add(".".join(("rsi_platform", *parts)))
        for path in paths:
            relative = path.relative_to(package_dir)
            if len(relative.parts) == 1:
                self.assertIn(path.name, {"__init__.py", "__main__.py", "cli.py"}, relative)
                continue
            layer = relative.parts[0]
            owner = ".".join(relative.parts[:2]) if layer in {"application", "integrations"} and len(relative.parts) > 2 else layer
            self.assertIn(owner, _ALLOWED, relative)
            parents = ".".join(("rsi_platform", *relative.parts[:-1]))
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(relative))):
                if isinstance(node, ast.ImportFrom):
                    name = resolve_name("." * node.level + (node.module or ""), parents) if node.level else node.module
                    names = [name]
                elif isinstance(node, ast.Import):
                    names = [item.name for item in node.names]
                else:
                    continue
                for name in (name for name in names if name and name.startswith("rsi_platform.")):
                    self.assertIn(name, modules, f"{relative}:{node.lineno} imports a missing module")
                    target = name.removeprefix("rsi_platform.")
                    self.assertTrue(any(target == group or target.startswith(f"{group}.")
                                        for group in _ALLOWED[owner] | {owner}), f"{relative}:{node.lineno} -> {name}")

    def test_receiver_imports_without_optimizer_or_benchmark_dependencies(self):
        code = """
import sys
for name in ("rsi_platform.application", "rsi_platform.integrations.benchmarks", "rsi_platform.integrations.businesses",
             "rsi_platform.integrations.optimizers", "jsonschema", "rfc8785"):
    sys.modules[name] = None
from rsi_platform.receiver import catalog_revision, restore_execution_upload, validate_trace
assert len(catalog_revision("opencode", "1.18.31")) == 64
"""
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_business_reference_receivers_do_not_import_platform_services(self):
        examples = Path(__file__).resolve().parents[2] / "tests/e2e"
        allowed = {
            "external_benchmarks/business_service.py": {"rsi_platform.receiver", "rsi_platform.infrastructure.files"},
            "invoice/receiver.py": {"rsi_platform.receiver", "rsi_platform.infrastructure.files", "rsi_platform.integrations.harnesses.legacy.runtime"},
        }
        for name, allowed_imports in allowed.items():
            tree = ast.parse((examples / name).read_text(encoding="utf-8"), name)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("rsi_platform."):
                    self.assertIn(node.module, allowed_imports, name)

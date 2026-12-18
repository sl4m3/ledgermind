from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check-versionless-names.py"


def _load_gate():
    specification = importlib.util.spec_from_file_location(
        "local_versionless_gate", SCRIPT
    )
    if specification is None or specification.loader is None:
        raise RuntimeError("cannot load versionless-name gate")
    module = importlib.util.module_from_spec(specification)
    sys.modules[specification.name] = module
    specification.loader.exec_module(module)
    return module


class LocalVersionlessNamesTests(unittest.TestCase):
    def test_internal_contract_allowance_is_exact_and_does_not_allow_product_names(self) -> None:
        gate = _load_gate()
        path = "src/ledgermind_local/core_gateway/sandbox.py"
        literal = 'selected = "semantic_units_v2"'
        match = next(gate._TOKEN_RE.finditer(literal))
        self.assertTrue(gate._allowed(path, literal, match.start(), match.group(), "content", ""))
        for forbidden in ['selected = "product-v2"', 'selected = "semantic_units_v99"']:
            match = next(gate._TOKEN_RE.finditer(forbidden))
            self.assertFalse(gate._allowed(path, forbidden, match.start(), match.group(), "content", ""))

    def test_external_model_literal_allowance_is_exact(self) -> None:
        gate = _load_gate()
        path = "tests/unit/installer/test_model_defaults.py"
        self.assertEqual(gate._EXTERNAL_MODEL_LITERALS[path], {"meta/muse-ember-1.1"})
        # The retained e2e fixture literal is allowed only at its own consumer,
        # and it still contains a version token that the gate must recognise.
        e2e_path = "tests/container/e2e/run-real-api-e2e.sh"
        allowed = 'value = "deepseek/deepseek-v4-flash-0731"'
        match = next(gate._TOKEN_RE.finditer(allowed))
        self.assertTrue(
            gate._allowed(
                e2e_path, allowed, match.start(), match.group(), "content", ""
            )
        )
        for forbidden in (
            'assert defaults.generation_openrouter == "deepseek/deepseek-v4-flash-9999"',
            'payload = {"product": "product-v4"}',
        ):
            match = next(gate._TOKEN_RE.finditer(forbidden))
            self.assertFalse(
                gate._allowed(
                    path, forbidden, match.start(), match.group(), "content", ""
                )
            )

    def test_current_checkout_passes_without_versioned_surface(self) -> None:
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "versionless-name gate: clean")

    def test_scan_uses_tracked_paths_and_narrow_allowlists(self) -> None:
        gate = _load_gate()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            files = {
                "pyproject.toml": ('[project]\nversion = "v1"\nname = "product-v2"\n'),
                "src/contracts.py": (
                    'payload = { "schema_version": "v1", "protocol_version": "v2", '
                    '"not_schema_version": "v3" }\n'
                    'provider = "https://provider.example/v1"\n'
                    'local = "http://127.0.0.1:8765/v1"\n'
                    "uuid.uuid4();\n"
                    'model = "provider/model-v4-fast"\n'
                ),
                "migrations/0001_historical-v2.sql": "SELECT 1;\n",
                "src/ledgermind_local/persistence/contract_migration.py": (
                    'legacy = "ledgermind_context_v1"\n'
                    'operation = "retrieve_context_v2"\n'
                ),
                "scripts/release-local.py": 'status = "--porcelain=v1"\n',
            }
            for relative, contents in files.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents, encoding="utf-8")
            (root / "untracked_v9.py").write_text('value = "v9"\n', encoding="utf-8")
            subprocess.run(["git", "init", "--quiet"], cwd=root, check=True)
            subprocess.run(["git", "add", "--", *files], cwd=root, check=True)

            violations = gate.scan(root)
            rendered = "\n".join(gate.format_violation(item) for item in violations)

        self.assertIn("pyproject.toml:3:", rendered)
        self.assertIn("src/contracts.py:1:", rendered)
        self.assertIn("src/contracts.py:3:", rendered)
        self.assertIn("contract_migration.py:2:", rendered)
        self.assertNotIn("untracked_v9.py", rendered)
        self.assertNotIn("provider.example/v1", rendered)
        self.assertNotIn("new_v4", rendered)
        self.assertNotIn("model-v4-fast", rendered)
        self.assertNotIn("porcelain=v1", rendered)
        self.assertNotIn("0001_historical-v2.sql:0:", rendered)
        self.assertNotIn("contract_migration.py:1:", rendered)
        self.assertNotIn("ledgermind_context_v1", rendered)


if __name__ == "__main__":
    unittest.main()

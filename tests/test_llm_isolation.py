"""Deterministic packages must never import an LLM client (CLAUDE.md: no LLM calls in pricing, ever)."""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DETERMINISTIC_PACKAGES = ("pricing", "rate_management", "sourcing")
FORBIDDEN_ROOTS = {"openai", "anthropic", "langchain", "langchain_openai", "litellm", "google", "mistralai", "cohere",
                   "ollama"}
# LLM parsers live in app/; deterministic code must not reach them indirectly either.
FORBIDDEN_MODULES = {"app.spot_parser", "app.tender_parser", "app.carrier_reply_parser", "app.carrier_reply_cli",
                     "app.tariff_column_mapper", "app.image_transcriber", "app.document_model",
                     "app.haulage_column_mapper"}


def imported_modules(path: Path) -> set[str]:
    modules = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def package_files(package: str) -> list[Path]:
    return sorted(path for path in (ROOT / package).rglob("*.py") if "__pycache__" not in path.parts)


@pytest.mark.parametrize("package", DETERMINISTIC_PACKAGES)
def test_package_exists_and_has_sources(package):
    assert package_files(package), f"{package}/ has no Python sources; update DETERMINISTIC_PACKAGES"


@pytest.mark.parametrize("path", [p for pkg in DETERMINISTIC_PACKAGES for p in package_files(pkg)],
                         ids=lambda p: p.relative_to(ROOT).as_posix())
def test_deterministic_module_imports_no_llm_client(path):
    offending = sorted(module for module in imported_modules(path)
                       if module.split(".")[0] in FORBIDDEN_ROOTS
                       or any(module == f or module.startswith(f + ".") for f in FORBIDDEN_MODULES))
    assert not offending, f"{path.relative_to(ROOT).as_posix()} imports LLM code: {offending}"

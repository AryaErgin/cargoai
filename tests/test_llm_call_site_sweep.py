"""Q1: every LLM call site is registered and gated by the tenant's LLM consent.

Static: the set of modules that import an LLM client or LLM module is fixed. Routes: every route that builds a
provider, and the two parse routes, depend on the route gate. Runtime: with the tenant OFF nothing reaches a
provider; with the tenant ON (fakes) each provider call is charged exactly once.
"""
import ast
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api import internal_sourcing, llm_access, main, operator_inland, operator_offers
from test_auth_operator_access import _api_routes, _depends_on
from test_document_extraction import attached  # noqa: F401 -- fixture
from test_inland_tariffs_b1 import xlsx
from test_inland_tariffs_b2 import MAPPING, MESSY, FakeMapper, upload
from test_llm_gate import REFERENCE, budget_events, set_llm
from test_llm_isolation import FORBIDDEN_MODULES, imported_modules

ROOT = Path(__file__).resolve().parents[1]
SKIPPED_DIRS = {"tests", "evaluation", "migrations", "frontend", "node_modules", "__pycache__"}
# The LLM modules themselves; app/*_cli.py entry points are call sites and are scanned.
LLM_MODULES = {name for name in FORBIDDEN_MODULES if not name.endswith("_cli")}
REGISTRY = {"api/main.py", "api/internal_sourcing.py", "api/operator_offers.py", "api/operator_inland.py",
            "app/carrier_reply_cli.py"}
FACTORIES = {internal_sourcing.get_extractor, operator_offers.get_mapper, operator_offers.get_transcriber,
             operator_inland.get_haulage_mapper}
GATES = {llm_access.llm_allowed, llm_access.require_llm, llm_access.require_parse_llm}
GATED_ROUTES = {("POST", "/internal/sourcing/quotes/{quote_id}/extract"),
                ("POST", "/internal/sourcing/documents/{document_id}/parse"),
                ("POST", "/internal/inland-tariffs/versions/{version_id}/map-columns"),
                ("POST", "/parse/spot"), ("POST", "/parse/tender")}


def _is_llm(module):
    return module.split(".")[0] == "openai" or any(module == f or module.startswith(f + ".") for f in FORBIDDEN_MODULES)


def _module_name(path):
    return ".".join(path.relative_to(ROOT).with_suffix("").parts)


def _scanned_files():
    for path in sorted(ROOT.rglob("*.py")):
        parts = path.relative_to(ROOT).parts
        # Hidden directories (.venv, .git, .claude worktrees) are not part of this checkout's code.
        if SKIPPED_DIRS & set(parts) or any(part.startswith(".") for part in parts[:-1]):
            continue
        if _module_name(path) in LLM_MODULES:
            continue
        yield path


# --- static ---------------------------------------------------------------------------------------------------

def test_llm_importers_equal_the_registry():
    found = {path.relative_to(ROOT).as_posix() for path in _scanned_files()
             if any(_is_llm(module) for module in imported_modules(path))}
    assert found - REGISTRY == set(), f"register and gate this LLM call site: {sorted(found - REGISTRY)}"
    assert REGISTRY - found == set(), f"stale registry entry: {sorted(REGISTRY - found)}"


def test_every_api_function_with_a_lazy_llm_import_is_a_gated_factory():
    lazy = set()
    for name in ("internal_sourcing", "operator_offers", "operator_inland", "main"):
        tree = ast.parse((ROOT / "api" / f"{name}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and any(
                    isinstance(inner, ast.ImportFrom) and inner.module and _is_llm(inner.module)
                    for inner in ast.walk(node)):
                lazy.add(f"{name}.{node.name}")
    assert lazy == {f"{f.__module__.rsplit('.', 1)[-1]}.{f.__name__}" for f in FACTORIES}
    for factory in FACTORIES:
        import inspect
        default = inspect.signature(factory).parameters["allowed"].default
        assert default.dependency is llm_access.llm_allowed, factory.__name__


# --- routes ---------------------------------------------------------------------------------------------------

def test_provider_routes_and_parse_routes_depend_on_the_gate():
    routes = list(_api_routes(main.app.routes))
    uses_llm = {(method, route.path) for route in routes for method in route.methods
                if any(_depends_on(route.dependant, factory) for factory in FACTORIES)
                or route.endpoint in {main.parse_spot, main.parse_tender}}
    assert uses_llm == GATED_ROUTES
    ungated = [route.path for route in routes if any((m, route.path) in GATED_ROUTES for m in route.methods)
               and not any(_depends_on(route.dependant, gate) for gate in GATES)]
    assert ungated == []


# --- runtime --------------------------------------------------------------------------------------------------

@pytest.fixture
def tripwires(monkeypatch):
    import openai
    import app.document_model
    import app.spot_parser
    import app.tender_parser
    hits = []

    def wire(name):
        def hit(*args, **kwargs):
            hits.append(name)
            raise AssertionError(f"{name} must not be reached")
        return hit

    monkeypatch.setattr(openai.OpenAI, "__init__", wire("openai.OpenAI"))
    monkeypatch.setattr(app.spot_parser.client.responses, "create", wire("spot_parser"))
    monkeypatch.setattr(app.tender_parser.client.responses, "create", wire("tender_parser"))
    monkeypatch.setattr(app.document_model, "request_structure", wire("request_structure"))
    for module in ("app.image_transcriber", "app.tariff_column_mapper", "app.haulage_column_mapper"):
        imported = __import__(module, fromlist=["request_structure"])
        monkeypatch.setattr(imported, "request_structure", wire("request_structure"))
    return hits


@pytest.fixture
def world(attached, sourcing_world, sourcing_engine, monkeypatch):
    a = attached
    version = upload(sourcing_world, xlsx(MESSY, ("Gebze", "Ambarlı", "1.000,00", "x")))
    sourcing_world.session.commit()
    for flag in ("CARGOAI_LOCAL_INTERNAL_OPERATOR", "CARGOAI_LOCAL_DEMO"):
        monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("CARGOAI_DEMO_TENANT_ID", str(a.tenant))
    monkeypatch.setattr(internal_sourcing, "get_engine", lambda: sourcing_engine)
    yield SimpleNamespace(a=a, engine=sourcing_engine, version=version["version_id"],
                          client=TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 32100)))
    main.app.dependency_overrides.clear()


SITES = ["extract", "document_parse", "map_columns", "parse_spot", "parse_tender", "cli_extract"]


def _call(w, site):
    if site == "cli_extract":
        from sourcing.cli import main as cli_main
        out, err = StringIO(), StringIO()
        code = cli_main(["--tenant-id", str(w.a.tenant), "extract", str(w.a.quote)], engine=w.engine,
                        stdout=out, stderr=err, extractor=w.extractor)
        return SimpleNamespace(code=code, err=err.getvalue())
    paths = {"extract": f"/internal/sourcing/quotes/{w.a.quote}/extract",
             "document_parse": f"/internal/sourcing/documents/{w.a.docs['paper-offer.pdf']}/parse",
             "map_columns": f"/internal/inland-tariffs/versions/{w.version}/map-columns",
             "parse_spot": "/parse/spot", "parse_tender": "/parse/tender"}
    body = {"text": "2x40HC Shanghai to Mersin"} if site.startswith("parse_") else {}
    return w.client.post(paths[site], json=body)


@pytest.mark.parametrize("site", SITES)
def test_off_tenant_reaches_no_provider(world, tripwires, site):
    w = world
    set_llm(w.a.session, w.a.tenant, False)
    fake_calls = []
    w.extractor = SimpleNamespace(model="fake", extract=lambda item: fake_calls.append(item) or pytest.fail("called"))
    result = _call(w, site)  # real factories, no overrides (the CLI gets an injected fake)
    if site == "cli_extract":
        assert result.code != 0 and "LLM_DISABLED" in result.err
    else:
        assert result.status_code == 409, result.text
        assert result.json()["detail"]["status"] == "LLM_DISABLED"
    assert tripwires == [] and fake_calls == []
    assert budget_events(w.a.session, w.a.tenant) == []


@pytest.mark.parametrize("site", SITES)
def test_on_tenant_charges_each_provider_call_once(world, tripwires, site, monkeypatch):
    w = world
    calls = []
    extraction = REFERENCE["paper-offer"]["extraction"]
    w.extractor = SimpleNamespace(model="fake", extract=lambda item: calls.append("extract") or extraction)
    mapper = FakeMapper(MAPPING)
    main.app.dependency_overrides.update({internal_sourcing.get_extractor: lambda: w.extractor,
                                          operator_inland.get_haulage_mapper: lambda: mapper})
    monkeypatch.setattr(main, "parse_spot_rfq", lambda text: calls.append("spot") or {"origin": "Shanghai"})
    monkeypatch.setattr(main, "parse_freight_tender", lambda text: calls.append("tender") or {"lots": []})
    result = _call(w, site)
    if site == "cli_extract":
        assert result.code == 0, result.err
    else:
        assert result.status_code == 200, result.text
    provider_calls = len(calls) + len(mapper.calls)
    assert provider_calls == 1 and tripwires == []
    assert len(budget_events(w.a.session, w.a.tenant)) == provider_calls

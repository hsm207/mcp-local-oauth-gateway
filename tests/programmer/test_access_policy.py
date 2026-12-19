"""Pure domain core tests (Clean Architecture + TDD Red-Green-Refactor).

Verifies framework-independent policies and enforces the dependency rule.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from local_mcp_gateway.core import DcrPolicy, OwnerPolicy, RedirectUriRule

FORBIDDEN_FRAMEWORK_IMPORTS = {"fastmcp", "starlette", "mcp", "httpx", "uvicorn", "PIL", "cryptography"}


def _top_level_imports(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    return found


@pytest.mark.parametrize("filename", ["core.py", "supervisor.py"])
def test_core_modules_have_no_framework_dependencies(filename: str) -> None:
    """Given core domain modules, when inspecting imports, then zero framework packages are imported."""
    pkg_dir = Path(__file__).resolve().parents[2] / "local_mcp_gateway"

    imports = _top_level_imports(pkg_dir / filename)

    assert imports.isdisjoint(FORBIDDEN_FRAMEWORK_IMPORTS), (
        f"{filename} violated Clean Architecture dependency rule: {imports & FORBIDDEN_FRAMEWORK_IMPORTS}"
    )


@pytest.mark.parametrize(
    "claims,expected",
    [
        ({"login": "octocat"}, True),
        ({"sub": "42"}, True),
        ({"login": "intruder", "sub": "999"}, False),
        ({}, False),
    ],
)
def test_owner_policy_enforces_case_insensitive_allowlist(claims: dict[str, str], expected: bool) -> None:
    """Given an allowlist of OctoCat and 42, when evaluating claims, then allowlist matches case-insensitively."""
    policy = OwnerPolicy(allowed_owners=("OctoCat", "42"))

    assert policy.is_allowed(claims) is expected


def test_owner_policy_empty_allowlist_denies_by_default() -> None:
    """Given an empty allowlist, when checking any identity, then access is denied."""
    policy = OwnerPolicy(allowed_owners=())

    assert policy.is_allowed({"login": "anyone"}) is False
    assert policy.is_allowed({"sub": "1"}) is False


@pytest.mark.parametrize(
    "uri,allowed",
    [
        ("http://localhost:8080/callback", True),
        ("http://127.0.0.1:3000/cb", True),
        ("https://gemini.google.com/oauth/cb", True),
        ("http://localhost:8080@evil.com/callback", False),
        ("http://localhost:8080.evil.com/callback", False),
        ("https://localhost:8080/callback", False),
        ("https://evil.gemini.google.com/oauth/cb", False),
        ("https://evil.attacker.example/cb", False),
        ("http://localhost/callback", False),
        ("", False),
    ],
)
def test_dcr_policy_exact_scheme_host_and_port_range(uri: str, allowed: bool) -> None:
    """Given exact scheme/host/port rules, when checking a redirect URI, then bypass vectors are rejected."""
    policy = DcrPolicy(
        allowed_rules=(
            RedirectUriRule(scheme="http", host="localhost", min_port=1, max_port=65535),
            RedirectUriRule(scheme="http", host="127.0.0.1", min_port=1, max_port=65535),
            RedirectUriRule(scheme="https", host="gemini.google.com"),
        ),
        max_clients=2,
    )

    assert policy.is_redirect_uri_allowed(uri) is allowed


def test_dcr_policy_lru_eviction_order() -> None:
    """Given max_clients=2, when recording c3 after touching c1, then c2 is evicted."""
    policy = DcrPolicy(
        allowed_rules=(RedirectUriRule(scheme="http", host="localhost", min_port=1, max_port=65535),),
        max_clients=2,
    )
    order: list[str] = []
    order, evicted = policy.record_client(order, "c1")
    assert evicted == []
    order, evicted = policy.record_client(order, "c2")
    assert evicted == []
    order = policy.touch_client(order, "c1")
    order, evicted = policy.record_client(order, "c3")
    assert evicted == ["c2"]
    assert order == ["c1", "c3"]


def test_dcr_policy_rejects_invalid_port_range() -> None:
    """Given an inverted port range, when constructing RedirectUriRule, then ValueError is raised."""
    with pytest.raises(ValueError):
        RedirectUriRule(scheme="http", host="localhost", min_port=9000, max_port=8000)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"scheme": "", "host": "localhost"},
        {"scheme": "https", "host": ""},
        {"scheme": "http", "host": "localhost", "min_port": 8080},
        {"scheme": "http", "host": "localhost", "max_port": 8080},
    ],
)
def test_redirect_uri_rule_rejects_empty_fields_and_partial_ports(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        RedirectUriRule(**kwargs)  # type: ignore[arg-type]


def test_dcr_touch_client_unknown_id_returns_copy() -> None:
    """Given an unknown client ID, when touch_client runs, then order is unchanged."""
    policy = DcrPolicy(allowed_rules=(RedirectUriRule("http", "localhost", 1, 65535),))
    assert policy.touch_client(["a", "b"], "missing") == ["a", "b"]

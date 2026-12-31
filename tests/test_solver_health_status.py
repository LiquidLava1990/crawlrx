"""Regression: solver service /health must report the real state of enabled solvers."""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

pytest.importorskip("fastapi")

from crawlrx.solver_service import main as solver_main


class _FakeRouter:
    """Router stand-in with fixed solver states."""

    def __init__(self, enabled: Dict[str, bool], healthy: Dict[str, bool]) -> None:
        self._enabled = enabled
        self._healthy = healthy

    async def health_check(self) -> Dict[str, Any]:
        return {name: {"healthy": value} for name, value in self._healthy.items()}

    def list_solvers(self) -> List[Dict[str, Any]]:
        return [{"type": name, "enabled": value} for name, value in self._enabled.items()]


@pytest.mark.parametrize(
    ("enabled", "healthy", "expected"),
    [
        ({"a": True, "b": True}, {"a": True, "b": True}, "healthy"),
        ({"a": True, "b": True}, {"a": True, "b": False}, "degraded"),
        ({"a": True, "b": True}, {"a": True}, "degraded"),
        ({"a": True, "b": False}, {"a": True, "b": False}, "healthy"),
        ({"a": True, "b": False}, {"a": False, "b": True}, "unavailable"),
        ({}, {}, "unavailable"),
    ],
)
def test_health_status_reflects_enabled_solvers(
    monkeypatch: pytest.MonkeyPatch,
    enabled: Dict[str, bool],
    healthy: Dict[str, bool],
    expected: str,
) -> None:
    """Only enabled solvers count, and a missing health entry is not healthy."""
    monkeypatch.setattr(solver_main, "get_router", lambda: _FakeRouter(enabled, healthy))
    response = asyncio.run(solver_main.health_check())
    assert response.status == expected

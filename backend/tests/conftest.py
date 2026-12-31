"""Tests never inherit enabled deployment authentication or real data paths."""
import pytest


@pytest.fixture(autouse=True)
def isolate_auth_environment(monkeypatch):
    monkeypatch.setenv("PROCUREMENT_AUTH_REQUIRED", "0")
    monkeypatch.setenv("PROCUREMENT_AI_PROVIDER", "off")
    monkeypatch.delenv("PROCUREMENT_ALLOW_LOCAL_AUTH", raising=False)
    monkeypatch.delenv("PROCUREMENT_ACCESS_URL", raising=False)

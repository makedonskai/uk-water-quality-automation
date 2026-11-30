"""
Shared test setup for agent/tests/ (pytest loads this file automatically).

Every test runs on FAKE data with the network blocked, even if .env says
DATA_SOURCE=live. A test that wants live mode sets it itself and replaces
httpx.get with a fake (see test_live.py), so no test ever calls the EA API.
"""

import pathlib
import socket
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import config


def _no_network(*args, **kwargs):
    raise RuntimeError("network blocked in tests (see tests/conftest.py)")


@pytest.fixture(autouse=True)
def fake_data_no_network(monkeypatch):
    monkeypatch.setattr(config, "DATA_SOURCE", "fake")
    # Every library (httpx, anthropic, urllib) opens connections through these.
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)

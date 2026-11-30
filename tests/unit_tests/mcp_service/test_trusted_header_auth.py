# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Tests for the Octelium trusted-header identity bridge (auth.py)."""

from unittest.mock import MagicMock, patch

import pytest
from flask import g

from superset.mcp_service.auth import (
    _setup_user_context,
    resolve_trusted_header_user,
)


HEADERS_PATCH_TARGET = "fastmcp.server.dependencies.get_http_headers"


def _mock_headers(headers: dict[str, str]) -> MagicMock:
    mock = MagicMock(return_value=headers)
    return mock


def _mock_user_query(found_user) -> MagicMock:
    """Build a mock for db.session.query(User)... .first() chain."""
    mock_query = MagicMock()
    mock_query.options.return_value.filter.return_value.first.return_value = (
        found_user
    )
    return mock_query


@pytest.fixture
def app_context(app):
    with app.app_context():
        yield


@pytest.fixture(autouse=True)
def reset_trusted_header_config(app):
    app.config.pop("MCP_TRUSTED_HEADER_AUTH_ENABLED", None)
    app.config.pop("MCP_TRUSTED_PROXY_SECRET", None)
    yield
    app.config.pop("MCP_TRUSTED_HEADER_AUTH_ENABLED", None)
    app.config.pop("MCP_TRUSTED_PROXY_SECRET", None)


def test_disabled_by_default_returns_none(app_context) -> None:
    """With the flag unset/False, nothing is trusted — fall through."""
    assert resolve_trusted_header_user() is None


def test_enabled_without_secret_configured_returns_none(app, app_context) -> None:
    """Misconfiguration (flag on, no secret) must not trust anyone."""
    app.config["MCP_TRUSTED_HEADER_AUTH_ENABLED"] = True
    assert resolve_trusted_header_user() is None


def test_missing_secret_header_returns_none(app, app_context) -> None:
    app.config["MCP_TRUSTED_HEADER_AUTH_ENABLED"] = True
    app.config["MCP_TRUSTED_PROXY_SECRET"] = "s3cr3t"

    with patch(HEADERS_PATCH_TARGET, _mock_headers({})):
        assert resolve_trusted_header_user() is None


def test_wrong_secret_header_returns_none(app, app_context) -> None:
    app.config["MCP_TRUSTED_HEADER_AUTH_ENABLED"] = True
    app.config["MCP_TRUSTED_PROXY_SECRET"] = "s3cr3t"

    headers = _mock_headers(
        {"x-mcp-gateway-secret": "wrong", "x-user-email": "alice@example.com"}
    )
    with patch(HEADERS_PATCH_TARGET, headers):
        assert resolve_trusted_header_user() is None


def test_correct_secret_missing_email_raises(app, app_context) -> None:
    """Once the secret matches, a missing email must deny, not fall through."""
    app.config["MCP_TRUSTED_HEADER_AUTH_ENABLED"] = True
    app.config["MCP_TRUSTED_PROXY_SECRET"] = "s3cr3t"

    headers = _mock_headers({"x-mcp-gateway-secret": "s3cr3t"})
    with patch(HEADERS_PATCH_TARGET, headers):
        with pytest.raises(ValueError, match="no X-User-Email header"):
            resolve_trusted_header_user()


def test_correct_secret_unknown_email_raises(app, app_context) -> None:
    app.config["MCP_TRUSTED_HEADER_AUTH_ENABLED"] = True
    app.config["MCP_TRUSTED_PROXY_SECRET"] = "s3cr3t"

    headers = _mock_headers(
        {"x-mcp-gateway-secret": "s3cr3t", "x-user-email": "ghost@example.com"}
    )
    mock_query = _mock_user_query(None)
    with patch(HEADERS_PATCH_TARGET, headers):
        with patch(
            "superset.mcp_service.auth.db.session.query", return_value=mock_query
        ):
            with pytest.raises(ValueError, match="No Superset user found"):
                resolve_trusted_header_user()


def test_correct_secret_known_email_returns_user(app, app_context) -> None:
    app.config["MCP_TRUSTED_HEADER_AUTH_ENABLED"] = True
    app.config["MCP_TRUSTED_PROXY_SECRET"] = "s3cr3t"

    alice = MagicMock(username="alice", email="Alice@Example.com")
    headers = _mock_headers(
        {"x-mcp-gateway-secret": "s3cr3t", "x-user-email": "alice@example.com"}
    )
    mock_query = _mock_user_query(alice)
    with patch(HEADERS_PATCH_TARGET, headers):
        with patch(
            "superset.mcp_service.auth.db.session.query", return_value=mock_query
        ):
            result = resolve_trusted_header_user()

    assert result is alice


def test_setup_user_context_sets_g_user_from_trusted_header(app, app_context) -> None:
    """_setup_user_context() must prefer the trusted-header identity."""
    app.config["MCP_TRUSTED_HEADER_AUTH_ENABLED"] = True
    app.config["MCP_TRUSTED_PROXY_SECRET"] = "s3cr3t"

    alice = MagicMock(username="alice", email="alice@example.com")
    alice.roles = []
    alice.groups = []
    headers = _mock_headers(
        {"x-mcp-gateway-secret": "s3cr3t", "x-user-email": "alice@example.com"}
    )
    mock_query = _mock_user_query(alice)
    with patch(HEADERS_PATCH_TARGET, headers):
        with patch(
            "superset.mcp_service.auth.db.session.query", return_value=mock_query
        ):
            result = _setup_user_context()

    assert result is alice
    assert g.user is alice


def test_setup_user_context_denies_on_unknown_email(app, app_context) -> None:
    """A matched secret with an unresolvable email must deny, not fall back
    to MCP_DEV_USERNAME."""
    app.config["MCP_TRUSTED_HEADER_AUTH_ENABLED"] = True
    app.config["MCP_TRUSTED_PROXY_SECRET"] = "s3cr3t"
    app.config["MCP_DEV_USERNAME"] = "admin"

    headers = _mock_headers(
        {"x-mcp-gateway-secret": "s3cr3t", "x-user-email": "ghost@example.com"}
    )
    mock_query = _mock_user_query(None)
    with patch(HEADERS_PATCH_TARGET, headers):
        with patch(
            "superset.mcp_service.auth.db.session.query", return_value=mock_query
        ):
            with pytest.raises(ValueError, match="No Superset user found"):
                _setup_user_context()

    assert not hasattr(g, "user") or g.user is None

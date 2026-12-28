"""Tests for HTTP cache policy helper (#33)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from flask import Flask, make_response, request

from bragi.core.cache import apply_cache_policy, revalidate_by_content

# ============================================================
# Policy helper
# ============================================================


def test_apply_cache_policy_sets_header() -> None:
    app = Flask(__name__)
    with app.test_request_context("/"):
        resp = make_response("body")
        apply_cache_policy(resp, "default-html")
    assert resp.headers["Cache-Control"] == "public, max-age=60, s-maxage=300"


def test_apply_cache_policy_does_not_overwrite() -> None:
    """A view that already set a one-off policy keeps it."""
    app = Flask(__name__)
    with app.test_request_context("/"):
        resp = make_response("body")
        resp.headers["Cache-Control"] = "no-cache"
        apply_cache_policy(resp, "default-html")
    assert resp.headers["Cache-Control"] == "no-cache"


def test_apply_cache_policy_rejects_unknown_name() -> None:
    app = Flask(__name__)
    with app.test_request_context("/"):
        resp = make_response("body")
        with pytest.raises(KeyError):
            apply_cache_policy(resp, "nope")


def test_downloads_are_not_read_to_hash_them() -> None:
    """Only HTML is hashed; reading a large file for it would be waste."""

    def body() -> Iterator[bytes]:
        raise AssertionError("body was read")
        yield b""

    app = Flask(__name__)
    with app.test_request_context("/"):
        resp = app.response_class(body(), mimetype="image/png")
        assert "ETag" not in revalidate_by_content(resp, request).headers


@pytest.mark.parametrize(
    ("method", "status"), [("GET", 304), ("HEAD", 304), ("POST", 200), ("PUT", 200)]
)
def test_only_reads_get_a_304(method: str, status: int) -> None:
    app = Flask(__name__)
    with app.test_request_context("/", method=method, headers={"If-None-Match": "*"}):
        assert revalidate_by_content(make_response("body"), request).status_code == status

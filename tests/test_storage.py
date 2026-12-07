"""Tests for optional S3 report persistence (src/risk_agent/storage.py).

All tests run offline: ``boto3.client`` and ``put_object`` are mocked, no real
AWS credentials are used, and no network calls are made. Environment
configuration is manipulated exclusively through ``monkeypatch``; the actual
``.env`` file is never read or modified.
"""

import os
import types
from unittest.mock import Mock

import pytest
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError

from src.risk_agent.storage import persist_report_to_s3, _safe_repo_key

REPORT = "# Project Risk Report — example/repo\n"
BUCKET = "test-bucket"
REPO = "acme/backend"


class _FixedDateTime:
    """Deterministic stand-in for ``datetime`` used to predict object keys."""

    @classmethod
    def now(cls, tz=None):
        return _FixedTimestamp()


class _FixedTimestamp:
    def strftime(self, fmt):  # fmt ignored
        return "2026/06/15/123045-000000"


class _StubMissingBoto3:
    """Stand-in for the module-level stub used when boto3 is not installed."""

    def client(self, *_args, **_kwargs):
        raise RuntimeError("S3 persistence requires boto3.")


def _set_bucket(monkeypatch, value=BUCKET):
    if value is None:
        monkeypatch.delenv("S3_REPORT_BUCKET", raising=False)
    else:
        monkeypatch.setenv("S3_REPORT_BUCKET", value)


def _stub_boto3(monkeypatch):
    """Replace ``storage.boto3`` with a fake whose ``.client()`` returns a mock.

    Returns ``(client, captured_client_kwargs)`` so callers can assert on the
    mocked ``boto3.client`` invocation and the resulting ``put_object`` call.
    """
    client = Mock()
    captured = {}

    def factory(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return client

    monkeypatch.setattr(
        "src.risk_agent.storage.boto3", types.SimpleNamespace(client=factory)
    )
    return client, captured


# ---------------------------------------------------------------------------
# Configuration: bucket missing / empty
# ---------------------------------------------------------------------------


def test_persist_report_to_s3_returns_none_when_bucket_missing(monkeypatch):
    _set_bucket(monkeypatch, None)
    assert persist_report_to_s3(REPORT, REPO) is None


def test_persist_report_to_s3_returns_none_when_bucket_empty(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", "")
    assert persist_report_to_s3(REPORT, REPO) is None


# ---------------------------------------------------------------------------
# Configuration: explicit bucket parameter overrides environment
# ---------------------------------------------------------------------------


def test_persist_report_to_s3_explicit_bucket_overrides_env(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", "env-bucket")
    client, _ = _stub_boto3(monkeypatch)
    persist_report_to_s3(REPORT, REPO, bucket="explicit-bucket")
    assert client.put_object.call_args.kwargs["Bucket"] == "explicit-bucket"


# ---------------------------------------------------------------------------
# Successful upload: body, content type, encryption
# ---------------------------------------------------------------------------


def test_persist_report_to_s3_upload_sends_correct_body(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    client, _ = _stub_boto3(monkeypatch)
    persist_report_to_s3(REPORT, REPO)
    assert client.put_object.call_args.kwargs["Body"] == REPORT.encode("utf-8")


def test_persist_report_to_s3_upload_uses_markdown_content_type(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    client, _ = _stub_boto3(monkeypatch)
    persist_report_to_s3(REPORT, REPO)
    assert (
        client.put_object.call_args.kwargs["ContentType"]
        == "text/markdown; charset=utf-8"
    )


def test_persist_report_to_s3_upload_uses_aes256_encryption(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    client, _ = _stub_boto3(monkeypatch)
    persist_report_to_s3(REPORT, REPO)
    assert client.put_object.call_args.kwargs["ServerSideEncryption"] == "AES256"


# ---------------------------------------------------------------------------
# Key construction: default prefix, sanitized repo, configured prefix
# ---------------------------------------------------------------------------


def test_persist_report_to_s3_default_prefix_and_sanitized_key(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    monkeypatch.setattr("src.risk_agent.storage.datetime", _FixedDateTime)
    client, _ = _stub_boto3(monkeypatch)
    persist_report_to_s3(REPORT, "acme/backend")
    assert client.put_object.call_args.kwargs["Key"] == (
        "risk-reports/acme-backend/risk-report-2026/06/15/123045-000000.md"
    )


def test_persist_report_to_s3_configured_prefix_respected(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    monkeypatch.setenv("S3_REPORT_PREFIX", "incoming/reports/")
    monkeypatch.setattr("src.risk_agent.storage.datetime", _FixedDateTime)
    client, _ = _stub_boto3(monkeypatch)
    persist_report_to_s3(REPORT, "acme/backend")
    assert client.put_object.call_args.kwargs["Key"] == (
        "incoming/reports/acme-backend/risk-report-2026/06/15/"
        "123045-000000.md"
    )


# ---------------------------------------------------------------------------
# Region resolution
# ---------------------------------------------------------------------------


def test_persist_report_to_s3_passes_region_to_client(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    _, captured = _stub_boto3(monkeypatch)
    persist_report_to_s3(REPORT, REPO)
    assert captured["kwargs"]["region_name"] == "eu-west-1"


def test_persist_report_to_s3_missing_region_passes_none(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    monkeypatch.delenv("AWS_REGION", raising=False)
    _, captured = _stub_boto3(monkeypatch)
    persist_report_to_s3(REPORT, REPO)
    assert captured["kwargs"]["region_name"] is None


# ---------------------------------------------------------------------------
# Dependency: boto3 unavailable
# ---------------------------------------------------------------------------


def test_persist_report_to_s3_boto3_unavailable_raises_runtime_error(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    monkeypatch.setattr("src.risk_agent.storage.boto3", _StubMissingBoto3())
    with pytest.raises(RuntimeError, match="S3 persistence requires boto3"):
        persist_report_to_s3(REPORT, REPO)


# ---------------------------------------------------------------------------
# AWS error wrapping
# ---------------------------------------------------------------------------


def _client_error():
    return ClientError(
        {
            "Error": {
                "Code": "NoSuchBucket",
                "Message": "The named bucket does not exist.",
            }
        },
        "PutObject",
    )


def test_persist_report_to_s3_client_error_wrapped(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    client, _ = _stub_boto3(monkeypatch)
    client.put_object.side_effect = _client_error()
    with pytest.raises(RuntimeError, match="Failed to persist risk report to S3 bucket"):
        persist_report_to_s3(REPORT, REPO)


def test_persist_report_to_s3_botocore_error_wrapped(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    client, _ = _stub_boto3(monkeypatch)
    client.put_object.side_effect = BotoCoreError()
    with pytest.raises(RuntimeError, match="Failed to persist risk report to S3 bucket"):
        persist_report_to_s3(REPORT, REPO)


def test_persist_report_to_s3_no_credentials_error_wrapped(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    client, _ = _stub_boto3(monkeypatch)
    client.put_object.side_effect = NoCredentialsError()
    with pytest.raises(RuntimeError, match="Failed to persist risk report to S3 bucket"):
        persist_report_to_s3(REPORT, REPO)


def test_persist_report_to_s3_unexpected_exception_propagates(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    client, _ = _stub_boto3(monkeypatch)
    client.put_object.side_effect = ValueError("unexpected failure")
    with pytest.raises(ValueError, match="unexpected failure"):
        persist_report_to_s3(REPORT, REPO)



# ---------------------------------------------------------------------------
# Helper: _safe_repo_key
# ---------------------------------------------------------------------------


def test_safe_repo_key_sanitizes_repository_names():
    assert _safe_repo_key("acme/backend") == "acme-backend"
    assert _safe_repo_key("acme\\backend") == "acme-backend"
    assert _safe_repo_key("  acme/backend  ") == "acme-backend"
    assert _safe_repo_key("simple") == "simple"


# ---------------------------------------------------------------------------
# Return value: S3 URI
# ---------------------------------------------------------------------------


def test_persist_report_to_s3_returns_s3_uri(monkeypatch):
    monkeypatch.setenv("S3_REPORT_BUCKET", BUCKET)
    monkeypatch.setattr("src.risk_agent.storage.datetime", _FixedDateTime)
    client, _ = _stub_boto3(monkeypatch)
    uri = persist_report_to_s3(REPORT, "acme/backend")
    assert uri == (
        "s3://test-bucket/risk-reports/acme-backend/"
        "risk-report-2026/06/15/123045-000000.md"
    )

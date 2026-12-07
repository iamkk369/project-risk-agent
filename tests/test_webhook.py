"""Tests for the webhook and event handler."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import socket
from http.server import ThreadingHTTPServer
from io import BytesIO
from threading import Barrier, BoundedSemaphore, Event, Lock, Thread
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests

from src.risk_agent.event_handler import (
    _utc_now,
    append_event_log,
    event_should_trigger,
    handle_github_event,
    repository_matches,
)
from src.risk_agent.webhook import (
    _WebhookHandler,
    run_webhook_server,
    verify_signature,
)

# Constants for testing
SECRET = "test-secret"
CONFIGURED_REPO = "test-owner/test-repo"
TIMESTAMP = "2023-01-01T12:00:00Z"

# Payloads for testing
ISSUE_OPENED_PAYLOAD = {
    "action": "opened",
    "issue": {"number": 1},
    "repository": {"full_name": CONFIGURED_REPO},
}
PUSH_PAYLOAD = {"ref": "refs/heads/main", "repository": {"full_name": CONFIGURED_REPO}}
PULL_REQUEST_PAYLOAD = {
    "action": "opened",
    "pull_request": {"number": 1},
    "repository": {"full_name": CONFIGURED_REPO},
}
PING_PAYLOAD = {"zen": "GitHub zen", "repository": {"full_name": CONFIGURED_REPO}}


@pytest.fixture
def mock_run_pipeline(monkeypatch):
    """Mock the run_pipeline function."""
    mock = MagicMock(return_value="Analysis complete")
    monkeypatch.setattr("src.risk_agent.webhook.run_pipeline", mock)
    return mock


@pytest.fixture
def mock_thread(monkeypatch):
    """Mock the Thread class."""
    mock = MagicMock()
    monkeypatch.setattr("src.risk_agent.webhook.Thread", mock)
    return mock


@pytest.fixture
def webhook_server_port():
    """Find and reserve a free port for the test server."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return s.getsockname()[1]


@pytest.fixture
def webhook_server(webhook_server_port, monkeypatch):
    """Fixture to run the webhook server in a background thread."""
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("GITHUB_REPO", CONFIGURED_REPO)

    server = ThreadingHTTPServer(("127.0.0.1", webhook_server_port), _WebhookHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{webhook_server_port}"
    server.shutdown()
    server.server_close()


# --- event_handler.py tests ---

@pytest.mark.parametrize(
    ("event", "action", "expected"),
    [
        ("issues", "opened", True),
        ("issues", "edited", True),
        ("issues", "closed", True),
        ("issues", "reopened", True),
        ("issues", "labeled", True),
        ("issues", "unlabeled", True),
        ("issues", "milestoned", True),
        ("issues", "demilestoned", True),
        ("issues", "assigned", False),
        ("push", "any", True),
        ("pull_request", "opened", True),
        ("pull_request", "edited", True),
        ("pull_request", "closed", True),
        ("pull_request", "reopened", True),
        ("pull_request", "synchronize", True),
        ("pull_request", "assigned", False),
        ("star", "created", False),
    ],
)
def test_event_should_trigger(event, action, expected):
    """Test various event and action combinations for triggering."""
    payload = {"action": action} if event != "push" else {"ref": "refs/heads/main"}
    assert event_should_trigger(event, payload) is expected


def test_event_should_trigger_push_no_ref():
    """Test that a push event without a ref does not trigger."""
    assert not event_should_trigger("push", {})


def test_repository_matches():
    """Test repository name matching."""
    payload = {"repository": {"full_name": "test-owner/test-repo"}}
    assert repository_matches(payload, "test-owner/test-repo")
    assert repository_matches(payload, "TEST-OWNER/TEST-REPO")
    assert not repository_matches(payload, "other/repo")
    assert not repository_matches(payload, None)
    assert not repository_matches({}, "test-owner/test-repo")
    assert not repository_matches({"repository": {}}, "test-owner/test-repo")


def test_handle_github_event_ping():
    """Test that 'ping' events are accepted but do not trigger analysis."""
    result = handle_github_event("ping", {}, lambda: pytest.fail("Should not run"), CONFIGURED_REPO)
    assert result == {"status": "accepted", "triggered": False, "reason": "ping"}


def test_handle_github_event_unsupported():
    """Test that unsupported events are ignored."""
    result = handle_github_event("star", {}, lambda: pytest.fail("Should not run"), CONFIGURED_REPO)
    assert result == {"status": "ignored", "triggered": False, "reason": "unsupported_event"}


def test_handle_github_event_repo_mismatch():
    """Test that events for other repositories are rejected."""
    payload = {"repository": {"full_name": "another/repo"}}
    result = handle_github_event("issues", payload, lambda: pytest.fail("Should not run"), CONFIGURED_REPO)
    assert result == {"status": "rejected", "triggered": False, "reason": "repository_mismatch"}


def test_handle_github_event_action_ignored():
    """Test that events with non-triggering actions are ignored."""
    payload = {"action": "assigned", "repository": {"full_name": CONFIGURED_REPO}}
    result = handle_github_event("issues", payload, lambda: pytest.fail("Should not run"), CONFIGURED_REPO)
    assert result == {"status": "ignored", "triggered": False, "reason": "event_action_not_triggering"}


def test_handle_github_event_trigger():
    """Test that a valid event triggers the analysis callback."""
    run_analysis = MagicMock(return_value="done")
    result = handle_github_event("issues", ISSUE_OPENED_PAYLOAD, run_analysis, CONFIGURED_REPO)
    run_analysis.assert_called_once()
    assert result == {
        "status": "accepted",
        "triggered": True,
        "event": "issues",
        "delivery_action": "opened",
    }


@patch("src.risk_agent.event_handler._utc_now", return_value=TIMESTAMP)
def test_append_event_log(mock_utc_now, tmp_path):
    """Test that event logs are correctly written to a JSONL file."""
    log_file = tmp_path / "events.jsonl"
    event_data = {"delivery_id": "123", "event": "issues"}
    append_event_log(log_file, event_data)

    assert log_file.exists()
    content = log_file.read_text()
    expected_record = {"timestamp": TIMESTAMP, **event_data}
    assert json.loads(content) == expected_record

    # Test appending
    append_event_log(log_file, {"delivery_id": "456"})
    lines = log_file.read_text().strip().splitlines()
    assert len(lines) == 2


# --- webhook.py tests ---

@pytest.mark.parametrize(
    ("secret", "body", "signature", "expected"),
    [
        (SECRET, b'{"foo":"bar"}', f"sha256={hmac.new(SECRET.encode(), b'{\"foo\":\"bar\"}', hashlib.sha256).hexdigest()}", True),
        (SECRET, b'{"foo":"bar"}', "sha256=invalid", False),
        (SECRET, b'{"foo":"bar"}', None, False),
        (SECRET, b'{"foo":"bar"}', "sha1=whatever", False),
        ("", b'{"foo":"bar"}', "sha256=whatever", False),
    ],
)
def test_verify_signature(secret, body, signature, expected):
    """Test webhook signature verification logic."""
    assert verify_signature(secret, body, signature) is expected


def test_run_webhook_server_missing_config(monkeypatch):
    """Test that the server fails to start if config is missing."""
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("GITHUB_REPO", CONFIGURED_REPO)
    with pytest.raises(RuntimeError, match="Set GITHUB_WEBHOOK_SECRET"):
        run_webhook_server()

    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.delenv("GITHUB_REPO", raising=False)
    with pytest.raises(RuntimeError, match="Set GITHUB_REPO"):
        run_webhook_server()


# --- _WebhookHandler HTTP integration tests ---

def test_webhook_healthz(webhook_server):
    """Test the GET /healthz endpoint."""
    response = requests.get(f"{webhook_server}/healthz", timeout=5)
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "project-risk-agent"}


def test_webhook_not_found(webhook_server):
    """Test that unknown routes return 404."""
    response = requests.get(f"{webhook_server}/unknown", timeout=5)
    assert response.status_code == 404
    assert response.json() == {"error": "not_found"}

    response = requests.post(f"{webhook_server}/wrong-path", json={}, timeout=5)
    assert response.status_code == 404
    assert response.json() == {"error": "not_found"}


def _post_event(
    server_url: str,
    event: str,
    payload: Any,
    secret: str | None = SECRET,
    is_valid_json: bool = True,
    content_length: int | None = None,
    body_override: bytes | None = None,
) -> requests.Response:
    """Helper to send a POST request to the webhook endpoint."""
    if body_override is not None:
        body = body_override
    elif is_valid_json:
        body = json.dumps(payload).encode("utf-8")
    else:
        body = b"invalid-json"

    headers = {"X-GitHub-Event": event, "X-GitHub-Delivery": "test-delivery-id"}
    if secret:
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        headers["X-Hub-Signature-256"] = signature
    if content_length is not None:
        headers["Content-Length"] = str(content_length)

    return requests.post(
        f"{server_url}/webhook/github",
        data=body,
        headers=headers,
        timeout=5,
    )


def test_webhook_post_invalid_signature(webhook_server):
    """Test POST with an invalid signature."""
    response = _post_event(webhook_server, "issues", ISSUE_OPENED_PAYLOAD, secret="wrong-secret")
    assert response.status_code == 401
    assert response.json() == {"error": "invalid_signature"}


def test_webhook_post_missing_signature(webhook_server):
    """Test POST with a missing signature."""
    response = _post_event(webhook_server, "issues", ISSUE_OPENED_PAYLOAD, secret=None)
    assert response.status_code == 401
    assert response.json() == {"error": "invalid_signature"}


@pytest.mark.parametrize("length", [0, 1_000_001])
def test_webhook_post_invalid_payload_size(webhook_server, length):
    """Test POST with invalid Content-Length.

    Uses http.client directly so we can set a Content-Length header that
    differs from the actual body size. requests would override Content-Length
    with the real body length, making it impossible to test the oversized
    condition without actually transferring 1 MB (which causes a connection
    abort because the server returns 400 before reading the body).
    """
    port = int(webhook_server.split(":")[-1])
    body = b"x" * min(length, 100)  # Only send a small body
    signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest("POST", "/webhook/github")
    conn.putheader("X-GitHub-Event", "issues")
    conn.putheader("X-GitHub-Delivery", "test-delivery-id")
    conn.putheader("X-Hub-Signature-256", signature)
    conn.putheader("Content-Length", str(length))
    conn.endheaders()
    conn.send(body)

    response = conn.getresponse()
    body_text = response.read().decode("utf-8")
    conn.close()

    assert response.status == 400
    assert json.loads(body_text) == {"error": "invalid_payload_size"}


def test_webhook_post_invalid_json(webhook_server):
    """Test POST with malformed JSON."""
    response = _post_event(webhook_server, "issues", {}, is_valid_json=False)
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_json"}


def test_webhook_post_invalid_payload_type(webhook_server):
    """Test POST with a payload that is not a dictionary (e.g., a list)."""
    response = _post_event(webhook_server, "issues", [{"is_a": "list"}])
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_payload"}


def test_webhook_post_repo_mismatch(webhook_server, tmp_path, monkeypatch):
    """Test POST for a different repository."""
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(tmp_path / "events.jsonl"))
    payload = ISSUE_OPENED_PAYLOAD.copy()
    payload["repository"]["full_name"] = "another/repo"
    response = _post_event(webhook_server, "issues", payload)
    assert response.status_code == 403
    assert response.json() == {"status": "rejected", "triggered": False, "reason": "repository_mismatch"}


def test_webhook_post_unsupported_event(webhook_server, tmp_path, monkeypatch):
    """Test POST for an unsupported event like 'star'."""
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(tmp_path / "events.jsonl"))
    payload = {"action": "created", "repository": {"full_name": CONFIGURED_REPO}}
    response = _post_event(webhook_server, "star", payload)
    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "triggered": False, "reason": "unsupported_event"}


def test_webhook_post_ignored_action(webhook_server, tmp_path, monkeypatch):
    """Test POST for a supported event but an ignored action."""
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(tmp_path / "events.jsonl"))
    payload = {
        "action": "assigned",
        "issue": {"number": 1},
        "repository": {"full_name": CONFIGURED_REPO},
    }
    response = _post_event(webhook_server, "issues", payload)
    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "triggered": False, "reason": "event_action_not_triggering"}


def test_webhook_post_trigger_and_log(
    webhook_server, mock_run_pipeline, mock_thread, tmp_path, monkeypatch
):
    """Test a successful POST that triggers analysis and logs the event."""
    log_file = tmp_path / "events.jsonl"
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(log_file))

    payload = {
        "action": "opened",
        "issue": {"number": 1},
        "repository": {"full_name": CONFIGURED_REPO},
    }

    with patch("src.risk_agent.event_handler._utc_now", return_value=TIMESTAMP):
        response = _post_event(webhook_server, "issues", payload)

    assert response.status_code == 202
    assert response.json() == {"status": "accepted", "triggered": True, "event": "issues"}

    # Verify the background thread was started correctly
    mock_thread.assert_called_once()
    thread_args = mock_thread.call_args
    assert thread_args.kwargs["daemon"] is True
    target = thread_args.kwargs["target"]
    assert callable(target)
    # Calling the thread target should invoke the mocked run_pipeline
    target()
    mock_run_pipeline.assert_called_once()
    mock_thread.return_value.start.assert_called_once()

    # Verify the event was logged
    assert log_file.exists()
    log_content = json.loads(log_file.read_text())
    assert log_content == {
        "timestamp": TIMESTAMP,
        "delivery_id": "test-delivery-id",
        "event": "issues",
        "repository": CONFIGURED_REPO,
        "result": {"status": "accepted", "triggered": True, "event": "issues"},
    }


def test_webhook_dispatch_error_preserves_http_200(webhook_server, tmp_path, monkeypatch):
    """Unrelated dispatch errors retain the existing HTTP 200 response."""
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(tmp_path / "events.jsonl"))
    payload = {
        "action": "opened",
        "issue": {"number": 1},
        "repository": {"full_name": CONFIGURED_REPO},
    }

    with patch(
        "src.risk_agent.webhook.event_should_trigger",
        side_effect=RuntimeError("dispatch failed"),
    ):
        response = _post_event(webhook_server, "issues", payload)

    assert response.status_code == 200
    assert response.json() == {
        "status": "error",
        "triggered": False,
        "reason": "RuntimeError",
    }


def test_webhook_event_log_failure_does_not_suppress_response(
    webhook_server, mock_run_pipeline, mock_thread, tmp_path, monkeypatch
):
    """An event-log append failure must not suppress the webhook HTTP response."""
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(tmp_path / "events.jsonl"))

    payload = {
        "action": "opened",
        "issue": {"number": 1},
        "repository": {"full_name": CONFIGURED_REPO},
    }

    with patch("src.risk_agent.webhook.append_event_log", side_effect=OSError("disk full")):
        response = _post_event(webhook_server, "issues", payload)

    # The response is still sent with the status/body of the original request;
    # the logging exception is not propagated to the client.
    assert response.status_code == 202
    assert response.json() == {"status": "accepted", "triggered": True, "event": "issues"}


# --- webhook concurrency tests ---


def _make_signed_request(port, event, payload, delivery_id):
    """Build a signed POST request and return the ``requests.Response``."""
    body = json.dumps(payload).encode("utf-8")
    signature = "sha256=" + hmac.new(
        SECRET.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()
    return requests.post(
        f"http://127.0.0.1:{port}/webhook/github",
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": signature,
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery_id,
        },
        timeout=5,
    )


def test_webhook_concurrent_worker_limit(webhook_server_port, monkeypatch, tmp_path):
    """Peak concurrent analyses never exceed the semaphore capacity."""
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("GITHUB_REPO", CONFIGURED_REPO)
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(tmp_path / "events.jsonl"))

    semaphore = BoundedSemaphore(2)
    monkeypatch.setattr("src.risk_agent.webhook._ANALYSIS_SEMAPHORE", semaphore)

    worker_blocker = Event()
    active = 0
    peak = 0
    lock = Lock()

    def tracking_pipeline():
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        worker_blocker.wait()
        with lock:
            active -= 1
        return "done"

    monkeypatch.setattr("src.risk_agent.webhook.run_pipeline", tracking_pipeline)

    server = ThreadingHTTPServer(("127.0.0.1", webhook_server_port), _WebhookHandler)
    server_thread = Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        barrier = Barrier(6)
        results = []
        results_lock = Lock()

        def make_request(i):
            barrier.wait()
            payload = {
                "action": "opened",
                "issue": {"number": i},
                "repository": {"full_name": CONFIGURED_REPO},
            }
            response = _make_signed_request(
                webhook_server_port, "issues", payload, f"delivery-{i}"
            )
            with results_lock:
                results.append(response)

        threads = [Thread(target=make_request, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        accepted = [r for r in results if r.status_code == 202]
        busy = [r for r in results if r.status_code == 503]
        assert len(accepted) == 2
        assert len(busy) == 4
        assert peak <= 2

        worker_blocker.set()
    finally:
        server.shutdown()
        server.server_close()


def test_webhook_saturation_returns_503(webhook_server_port, monkeypatch, tmp_path):
    """When capacity is exhausted, additional requests receive HTTP 503."""
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("GITHUB_REPO", CONFIGURED_REPO)
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(tmp_path / "events.jsonl"))

    semaphore = BoundedSemaphore(1)
    monkeypatch.setattr("src.risk_agent.webhook._ANALYSIS_SEMAPHORE", semaphore)

    worker_blocker = Event()

    def blocking_pipeline():
        worker_blocker.wait()
        return "done"

    monkeypatch.setattr("src.risk_agent.webhook.run_pipeline", blocking_pipeline)

    server = ThreadingHTTPServer(("127.0.0.1", webhook_server_port), _WebhookHandler)
    server_thread = Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        payload = {
            "action": "opened",
            "issue": {"number": 1},
            "repository": {"full_name": CONFIGURED_REPO},
        }
        first = _make_signed_request(
            webhook_server_port, "issues", payload, "delivery-first"
        )
        assert first.status_code == 202

        payload2 = {
            "action": "opened",
            "issue": {"number": 2},
            "repository": {"full_name": CONFIGURED_REPO},
        }
        second = _make_signed_request(
            webhook_server_port, "issues", payload2, "delivery-second"
        )
        assert second.status_code == 503
        body = second.json()
        assert body == {
            "status": "busy",
            "triggered": False,
            "reason": "capacity_exhausted",
        }

        worker_blocker.set()
    finally:
        server.shutdown()
        server.server_close()


def _wait_for_permit(semaphore, timeout=5.0):
    """Poll until a semaphore permit is available, then release it."""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        if semaphore.acquire(blocking=False):
            semaphore.release()
            return True
        time.sleep(0.01)
    return False


def test_webhook_capacity_release_after_success(
    webhook_server_port, monkeypatch, tmp_path
):
    """A completed analysis releases its permit for reuse."""
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("GITHUB_REPO", CONFIGURED_REPO)
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(tmp_path / "events.jsonl"))

    semaphore = BoundedSemaphore(1)
    monkeypatch.setattr("src.risk_agent.webhook._ANALYSIS_SEMAPHORE", semaphore)

    worker_blocker = Event()

    def blocking_pipeline():
        worker_blocker.wait()
        return "done"

    monkeypatch.setattr("src.risk_agent.webhook.run_pipeline", blocking_pipeline)

    server = ThreadingHTTPServer(("127.0.0.1", webhook_server_port), _WebhookHandler)
    server_thread = Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        payload = {
            "action": "opened",
            "issue": {"number": 1},
            "repository": {"full_name": CONFIGURED_REPO},
        }
        first = _make_signed_request(
            webhook_server_port, "issues", payload, "delivery-first"
        )
        assert first.status_code == 202

        worker_blocker.set()
        assert _wait_for_permit(semaphore), "Permit was not released after success"

        payload2 = {
            "action": "opened",
            "issue": {"number": 2},
            "repository": {"full_name": CONFIGURED_REPO},
        }
        second = _make_signed_request(
            webhook_server_port, "issues", payload2, "delivery-second"
        )
        assert second.status_code == 202
    finally:
        server.shutdown()
        server.server_close()


def test_webhook_capacity_release_after_failure(
    webhook_server_port, monkeypatch, tmp_path
):
    """A failed analysis still releases its permit."""
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("GITHUB_REPO", CONFIGURED_REPO)
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(tmp_path / "events.jsonl"))

    semaphore = BoundedSemaphore(1)
    monkeypatch.setattr("src.risk_agent.webhook._ANALYSIS_SEMAPHORE", semaphore)

    worker_blocker = Event()

    def failing_pipeline():
        worker_blocker.wait()
        raise RuntimeError("analysis failed")

    monkeypatch.setattr("src.risk_agent.webhook.run_pipeline", failing_pipeline)

    server = ThreadingHTTPServer(("127.0.0.1", webhook_server_port), _WebhookHandler)
    server_thread = Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        payload = {
            "action": "opened",
            "issue": {"number": 1},
            "repository": {"full_name": CONFIGURED_REPO},
        }
        first = _make_signed_request(
            webhook_server_port, "issues", payload, "delivery-first"
        )
        assert first.status_code == 202

        worker_blocker.set()
        assert _wait_for_permit(semaphore), "Permit was not released after failure"

        payload2 = {
            "action": "opened",
            "issue": {"number": 2},
            "repository": {"full_name": CONFIGURED_REPO},
        }
        second = _make_signed_request(
            webhook_server_port, "issues", payload2, "delivery-second"
        )
        assert second.status_code == 202
    finally:
        server.shutdown()
        server.server_close()


def test_webhook_thread_start_failure_releases_permit(
    webhook_server_port, monkeypatch, tmp_path
):
    """If Thread.start() raises after semaphore acquisition, the permit is released."""
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("GITHUB_REPO", CONFIGURED_REPO)
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(tmp_path / "events.jsonl"))

    semaphore = BoundedSemaphore(1)
    monkeypatch.setattr("src.risk_agent.webhook._ANALYSIS_SEMAPHORE", semaphore)

    failing_thread = MagicMock()
    failing_thread.return_value.start.side_effect = [
        RuntimeError("start failed"),  # first call: Thread.start() raises
        None,  # second call: succeeds (permit was released)
    ]
    monkeypatch.setattr("src.risk_agent.webhook.Thread", failing_thread)

    server = ThreadingHTTPServer(("127.0.0.1", webhook_server_port), _WebhookHandler)
    server_thread = Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        payload = {
            "action": "opened",
            "issue": {"number": 1},
            "repository": {"full_name": CONFIGURED_REPO},
        }
        first = _make_signed_request(
            webhook_server_port, "issues", payload, "delivery-first"
        )
        assert first.status_code == 500
        assert first.json() == {
            "status": "error",
            "triggered": False,
            "reason": "worker_start_failed",
        }

        # Permit was released in the except handler; second request can acquire.
        second = _make_signed_request(
            webhook_server_port, "issues", payload, "delivery-second"
        )
        assert second.status_code == 202
    finally:
        server.shutdown()
        server.server_close()


def test_webhook_concurrent_jsonl_appends(webhook_server_port, monkeypatch, tmp_path):
    """Concurrent JSONL appends preserve every complete event record."""
    log_file = tmp_path / "events.jsonl"
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("GITHUB_REPO", CONFIGURED_REPO)
    monkeypatch.setenv("WEBHOOK_EVENT_LOG", str(log_file))

    monkeypatch.setattr("src.risk_agent.webhook.run_pipeline", lambda: "done")

    server = ThreadingHTTPServer(("127.0.0.1", webhook_server_port), _WebhookHandler)
    server_thread = Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        barrier = Barrier(10)
        results = []
        results_lock = Lock()

        def make_request(i):
            barrier.wait()
            payload = {
                "action": "opened",
                "issue": {"number": i},
                "repository": {"full_name": CONFIGURED_REPO},
            }
            response = _make_signed_request(
                webhook_server_port, "issues", payload, f"concurrent-delivery-{i}"
            )
            with results_lock:
                results.append(response)

        threads = [Thread(target=make_request, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert log_file.exists()
        content = log_file.read_text(encoding="utf-8").strip()
        lines = content.split("\n") if content else []
        assert len(lines) == 10

        delivery_ids = set()
        for line in lines:
            record = json.loads(line)
            delivery_ids.add(record["delivery_id"])

        expected_ids = {f"concurrent-delivery-{i}" for i in range(10)}
        assert delivery_ids == expected_ids
    finally:
        server.shutdown()
        server.server_close()
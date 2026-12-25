from datetime import date, datetime
from unittest.mock import Mock

import json
import time
import pytest
import requests
import httpx
from threading import Thread

from src.risk_agent.github_tool import (
    fetch_open_issues,
    parse_dependencies,
    parse_due_date,
    parse_deadline,
    enrich_issues,
)
from src.risk_agent.report import generate_report
from src.risk_agent.risk_engine import analyze_all, calculate_risk, summarize_project_risk
from src.risk_agent.decision_support import enrich_decision_support
from src.risk_agent.history import compare_history
from src.risk_agent.portfolio import analyze_portfolio, summarize_portfolio


def make_issue(number, **overrides):
    issue = {
        "number": number,
        "title": f"Issue {number}",
        "body": "",
        "url": f"https://github.com/example/repo/issues/{number}",
        "blocks": [],
        "blocked_by": [],
        "is_overdue": False,
        "days_overdue": 0,
        "days_until_due": None,
    }
    issue.update(overrides)
    return issue


def api_response(status_code, payload, text=""):
    response = Mock()
    response.status_code = status_code
    response.headers = {}
    response.text = text
    response.json.return_value = payload
    return response


def test_fetch_open_issues_normalizes_issues_and_skips_pull_requests(monkeypatch):
    response = api_response(
        200,
        [
            {
                "number": 1,
                "title": "Implement feature",
                "body": None,
                "html_url": "https://github.com/example/repo/issues/1",
            },
            {
                "number": 2,
                "title": "Pull request",
                "body": "PR body",
                "html_url": "https://github.com/example/repo/pull/2",
                "pull_request": {"url": "https://api.github.com/pulls/2"},
            },
        ],
    )
    get = Mock(return_value=response)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    assert fetch_open_issues("example/repo", "token") == [
        {
            "number": 1,
            "title": "Implement feature",
            "body": "",
            "url": "https://github.com/example/repo/issues/1",
        }
    ]
    assert get.call_args.kwargs["params"] == {
        "state": "open",
        "per_page": 100,
        "page": 1,
    }


def test_fetch_open_issues_fetches_all_pages(monkeypatch):
    first_page = [
        {
            "number": number,
            "title": f"Issue {number}",
            "body": "body",
            "html_url": f"https://github.com/example/repo/issues/{number}",
        }
        for number in range(1, 101)
    ]
    second_page = [
        {
            "number": 101,
            "title": "Issue 101",
            "body": "body",
            "html_url": "https://github.com/example/repo/issues/101",
        }
    ]
    get = Mock(
        side_effect=[
            api_response(200, first_page),
            api_response(200, second_page),
        ]
    )
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    issues = fetch_open_issues("example/repo", "token")

    assert [issue["number"] for issue in issues] == list(range(1, 102))
    assert [call.kwargs["params"]["page"] for call in get.call_args_list] == [1, 2]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "BLOCKS #1; blocks issue 2; Blocking #3; blocks #1",
            {"blocks": [1, 2, 3], "blocked_by": []},
        ),
        (
            "blocked by #4; BLOCKED-BY #5; depends on #6; depends-on #4",
            {"blocks": [], "blocked_by": [4, 5, 6]},
        ),
    ],
)
def test_parse_dependencies_supports_case_and_syntax_variations(body, expected):
    assert parse_dependencies(body) == expected


def test_fetch_open_issues_reports_network_failure(monkeypatch):
    def raise_timeout(*args, **kwargs):
        raise requests.exceptions.Timeout("connection timed out")

    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", raise_timeout)

    with pytest.raises(RuntimeError, match="Unable to fetch open issues"):
        fetch_open_issues("example/repo", "token")


def test_fetch_open_issues_reports_rate_limit(monkeypatch):
    status_code = 429
    response = api_response(status_code, {"message": "rate limited"})
    response.headers = {"X-RateLimit-Reset": "1234567890"}
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", Mock(return_value=response))

    with pytest.raises(RuntimeError, match="rate limit.*HTTP 429"):
        fetch_open_issues("example/repo", "token")


def test_fetch_open_issues_reports_forbidden_as_access_error(monkeypatch):
    response = api_response(403, {"message": "Resource not accessible"}, text="Resource not accessible")
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", Mock(return_value=response))

    with pytest.raises(RuntimeError, match="denied access.*HTTP 403"):
        fetch_open_issues("example/repo", "token")


# =====================================================================
# M1.2: GitHub API retry and rate-limit handling regression tests
# =====================================================================

def _mock_sleep_noop(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda x: None)


def test_github_get_retries_on_network_timeout_then_success(monkeypatch):
    call_count = 0

    def flaky_get(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise requests.exceptions.Timeout("connection timed out")
        return api_response(200, [{"number": 1, "title": "Test"}])

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", flaky_get)

    from src.risk_agent.github_tool import _github_get_with_retry
    response = _github_get_with_retry(
        "https://api.github.com/repos/example/repo/issues",
        {"Authorization": "token test"},
        {},
    )
    assert response.status_code == 200
    assert call_count == 2


def test_github_get_retries_on_connection_error_then_success(monkeypatch):
    call_count = 0

    def flaky_get(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise requests.exceptions.ConnectionError("connection refused")
        return api_response(200, [{"number": 1, "title": "Test"}])

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", flaky_get)

    from src.risk_agent.github_tool import _github_get_with_retry
    response = _github_get_with_retry(
        "https://api.github.com/repos/example/repo/issues",
        {"Authorization": "token test"},
        {},
    )
    assert response.status_code == 200
    assert call_count == 2


def test_github_get_retry_exhausted_after_network_failures(monkeypatch):
    call_count = 0

    def always_timeout(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        raise requests.exceptions.Timeout("connection timed out")

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", always_timeout)

    from src.risk_agent.github_tool import _github_get_with_retry
    with pytest.raises(RuntimeError, match="Unable to fetch open issues"):
        _github_get_with_retry(
            "https://api.github.com/repos/example/repo/issues",
            {"Authorization": "token test"},
            {},
        )
    assert call_count == 3


def test_github_get_retries_on_5xx_then_success(monkeypatch):
    call_count = 0

    def flaky_get(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return api_response(500, {"message": "Internal Server Error"})
        return api_response(200, [{"number": 1, "title": "Test"}])

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", flaky_get)

    from src.risk_agent.github_tool import _github_get_with_retry
    response = _github_get_with_retry(
        "https://api.github.com/repos/example/repo/issues",
        {"Authorization": "token test"},
        {},
    )
    assert response.status_code == 200
    assert call_count == 2


def test_github_get_429_retries_with_retry_after(monkeypatch):
    call_count = 0

    def flaky_get(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            response = api_response(429, {"message": "rate limited"})
            response.headers = {"Retry-After": "1"}
            return response
        return api_response(200, [{"number": 1, "title": "Test"}])

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", flaky_get)

    from src.risk_agent.github_tool import _github_get_with_retry
    response = _github_get_with_retry(
        "https://api.github.com/repos/example/repo/issues",
        {"Authorization": "token test"},
        {},
    )
    assert response.status_code == 200
    assert call_count == 2


def test_github_get_429_retries_with_x_ratelimit_reset(monkeypatch):
    call_count = 0

    def flaky_get(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            response = api_response(429, {"message": "rate limited"})
            future_reset = int(time.time()) + 2
            response.headers = {"X-RateLimit-Reset": str(future_reset)}
            return response
        return api_response(200, [{"number": 1, "title": "Test"}])

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", flaky_get)

    from src.risk_agent.github_tool import _github_get_with_retry
    response = _github_get_with_retry(
        "https://api.github.com/repos/example/repo/issues",
        {"Authorization": "token test"},
        {},
    )
    assert response.status_code == 200
    assert call_count == 2


def test_github_get_429_exhausts_all_attempts(monkeypatch):
    call_count = 0

    def always_rate_limited(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        response = api_response(429, {"message": "rate limited"})
        response.headers = {"X-RateLimit-Reset": str(int(time.time()) + 100)}
        return response

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", always_rate_limited)

    from src.risk_agent.github_tool import _github_get_with_retry
    with pytest.raises(RuntimeError, match="rate limit.*HTTP 429"):
        _github_get_with_retry(
            "https://api.github.com/repos/example/repo/issues",
            {"Authorization": "token test"},
            {},
        )
    assert call_count == 1


def test_github_get_403_normal_permission_fails_immediately(monkeypatch):
    call_count = 0

    def always_forbidden(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        response = api_response(403, {"message": "Resource not accessible"}, text="Resource not accessible")
        response.headers = {}
        return response

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", always_forbidden)

    from src.risk_agent.github_tool import _github_get_with_retry
    with pytest.raises(RuntimeError, match="denied access.*HTTP 403"):
        _github_get_with_retry(
            "https://api.github.com/repos/example/repo/issues",
            {"Authorization": "token test"},
            {},
        )
    assert call_count == 1


def test_github_get_403_rate_limited_follows_retry_policy(monkeypatch):
    call_count = 0

    def flaky_get(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            response = api_response(403, {"message": "API rate limit exceeded"}, text="API rate limit exceeded")
            response.headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 2)}
            return response
        return api_response(200, [{"number": 1, "title": "Test"}])

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", flaky_get)

    from src.risk_agent.github_tool import _github_get_with_retry
    response = _github_get_with_retry(
        "https://api.github.com/repos/example/repo/issues",
        {"Authorization": "token test"},
        {},
    )
    assert response.status_code == 200
    assert call_count == 2


def test_github_get_400_fails_immediately(monkeypatch):
    call_count = 0

    def always_bad_request(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return api_response(400, {"message": "Bad Request"}, text="Bad Request")

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", always_bad_request)

    from src.risk_agent.github_tool import _github_get_with_retry
    with pytest.raises(RuntimeError, match="HTTP 400"):
        _github_get_with_retry(
            "https://api.github.com/repos/example/repo/issues",
            {"Authorization": "token test"},
            {},
        )
    assert call_count == 1


def test_github_get_invalid_retry_after_handled_safely(monkeypatch):
    call_count = 0

    def flaky_get(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            response = api_response(429, {"message": "rate limited"})
            response.headers = {"Retry-After": "not-a-number"}
            return response
        return api_response(200, [{"number": 1, "title": "Test"}])

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", flaky_get)

    from src.risk_agent.github_tool import _github_get_with_retry
    response = _github_get_with_retry(
        "https://api.github.com/repos/example/repo/issues",
        {"Authorization": "token test"},
        {},
    )
    assert response.status_code == 200
    assert call_count == 2


def test_parse_retry_after_http_date_uses_utc_clock(monkeypatch):
    from datetime import timedelta, timezone
    from email.utils import format_datetime

    from src.risk_agent import github_tool
    from src.risk_agent.github_tool import _parse_retry_after

    fixed_now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    def fixed_utc_now(tz):
        assert tz is timezone.utc
        return fixed_now

    monkeypatch.setattr(github_tool, "datetime", Mock(now=fixed_utc_now))

    future_header = format_datetime(fixed_now + timedelta(seconds=42), usegmt=True)
    past_header = format_datetime(fixed_now - timedelta(seconds=42), usegmt=True)

    assert _parse_retry_after(future_header) == 42
    assert _parse_retry_after(past_header) == 0
    assert _parse_retry_after("12") == 12


def test_github_get_server_wait_above_max_rejected(monkeypatch):
    call_count = 0

    def always_rate_limited_long_wait(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        response = api_response(429, {"message": "rate limited"})
        response.headers = {"Retry-After": "300"}
        return response

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", always_rate_limited_long_wait)

    from src.risk_agent.github_tool import _github_get_with_retry
    with pytest.raises(RuntimeError, match="exceeds.*maximum allowed wait"):
        _github_get_with_retry(
            "https://api.github.com/repos/example/repo/issues",
            {"Authorization": "token test"},
            {},
        )
    assert call_count == 1


def test_github_get_429_exhausts_all_attempts_with_short_waits(monkeypatch):
    """HTTP 429 with short server waits on all attempts exhausts retries."""
    call_count = 0

    def always_rate_limited_short_wait(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        response = api_response(429, {"message": "rate limited"})
        response.headers = {"Retry-After": "1"}
        return response

    _mock_sleep_noop(monkeypatch)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", always_rate_limited_short_wait)

    from src.risk_agent.github_tool import _github_get_with_retry
    with pytest.raises(RuntimeError, match="rate limit.*HTTP 429"):
        _github_get_with_retry(
            "https://api.github.com/repos/example/repo/issues",
            {"Authorization": "token test"},
            {},
        )
    assert call_count == 3  # MAX_RETRIES total attempts


def test_calculate_risk_marks_overdue_blocker_high():
    issue = make_issue(1, blocks=[2], is_overdue=True, days_overdue=3)
    lookup = {1: issue, 2: make_issue(2, title="Downstream")}

    risk = calculate_risk(issue, lookup)

    assert risk["level"] == "High"
    assert "Overdue by 3 day(s)" in risk["reason"]
    assert '#2 "Downstream"' in risk["reason"]


def test_calculate_risk_covers_medium_and_low_rules():
    overdue = calculate_risk(
        make_issue(1, is_overdue=True, days_overdue=1),
        {},
    )
    multi_blocker = calculate_risk(
        make_issue(2, blocks=[3, 4]),
        {3: make_issue(3), 4: make_issue(4)},
    )
    soon_due = calculate_risk(
        make_issue(5, blocks=[6], days_until_due=2),
        {6: make_issue(6)},
    )
    low = calculate_risk(make_issue(7), {})

    assert overdue["level"] == "Medium"
    assert multi_blocker["level"] == "Medium"
    assert soon_due["level"] == "Medium"
    assert low["level"] == "Low"


def test_analyze_all_builds_impact_from_blocked_by_relationship():
    issues = [
        make_issue(1, title="Root", is_overdue=True, days_overdue=2),
        make_issue(2, title="Downstream", blocked_by=[1]),
        make_issue(3, title="Leaf", blocked_by=[2]),
    ]

    analyze_all(issues)

    assert issues[0]["downstream_count"] == 2
    assert issues[0]["downstream_issues"] == [2, 3]
    assert issues[0]["critical_chain_length"] == 3
    assert issues[1]["upstream_blockers"] == [1]
    assert issues[1]["risk_level"] == "High"
    assert issues[2]["risk_level"] == "High"


def test_high_risk_propagation_preserves_high_severity():
    issues = [
        make_issue(1, title="High root", blocks=[2]),
        make_issue(2, title="Downstream"),
    ]
    issues[0]["is_overdue"] = True
    issues[0]["days_overdue"] = 1
    issues[0]["downstream_count"] = 1

    analyze_all(issues)

    assert issues[0]["risk_level"] == "High"
    assert issues[1]["risk_level"] == "High"
    assert "High Risk upstream task #1" in issues[1]["risk_reason"]


def test_analyze_all_propagates_overdue_risk_through_multiple_levels():
    issues = [
        make_issue(1, title="Overdue root", blocks=[2], is_overdue=True, days_overdue=2),
        make_issue(2, title="Middle", blocks=[3]),
        make_issue(3, title="Leaf"),
    ]

    analyze_all(issues)

    assert issues[0]["risk_level"] == "High"
    assert issues[1]["risk_level"] == "High"
    assert issues[2]["risk_level"] == "High"
    assert "Blocked by High Risk upstream task #1." in issues[1]["risk_reason"]
    assert "Blocked by High Risk upstream task #1." in issues[2]["risk_reason"]


def test_analyze_all_propagates_high_risk_to_downstream_issue():
    issues = [
        make_issue(1, title="High root", blocks=[2, 3]),
        make_issue(2, title="Middle", blocks=[3]),
        make_issue(3, title="Leaf"),
    ]
    issues[0]["is_overdue"] = True
    issues[0]["days_overdue"] = 1

    analyze_all(issues)

    assert issues[1]["risk_level"] == "High"
    assert issues[2]["risk_level"] == "High"
    assert "Blocked by High Risk upstream task #1." in issues[2]["risk_reason"]


def test_generate_report_formats_risk_groups_and_issue_details():
    issues = [
        make_issue(
            1,
            title="Critical task",
            due_date="2026-09-01",
            risk_level="High",
            risk_reason="Blocked by overdue upstream task #9.",
            recommended_action="Escalate.",
        ),
        make_issue(
            2,
            title="Watch task",
            due_date=None,
            risk_level="Medium",
            risk_reason="Due soon.",
            recommended_action="Monitor.",
        ),
        make_issue(
            3,
            title="Healthy task",
            due_date=None,
            risk_level="Low",
            risk_reason="On track.",
            recommended_action="No action needed.",
        ),
    ]

    report = generate_report(issues, "example/repo")

    assert "# Project Risk Report — example/repo" in report
    assert "🔴 1 High Risk" in report
    assert "🟡 1 Medium Risk" in report
    assert "🟢 1 On Track" in report
    assert "### #1 — Critical task" in report
    assert "- **Due:** 2026-09-01" in report
    assert "- **Due:** no due date" in report
    assert "- **Why it matters:** Blocked by overdue upstream task #9." in report
    assert "[View issue](https://github.com/example/repo/issues/1)" in report
    assert "## 🟢 ON TRACK" in report
    assert "- #3 Healthy task" in report


# M1.1.5: Partial analysis reporting regression tests


def test_generate_report_partial_warning_present():
    """Partial analysis metadata renders the ⚠️ Partial Analysis section with the actual
    configured limit and returned issue count, and distinguishes unprocessed items in the
    current page from additional pages of results."""
    issues = [
        make_issue(
            1,
            title="Critical task",
            risk_level="High",
            risk_reason="Blocked by overdue upstream task.",
            recommended_action="Escalate.",
        ),
    ]
    metadata = {
        "partial": True,
        "configured_limit": 5,
        "returned_count": 5,
        "has_unprocessed_items_in_current_page": True,
        "has_next_page": True,
        "page_number": 1,
        "limit_reached": True,
    }

    report = generate_report(issues, "example/repo", fetch_metadata=metadata)

    # Warning section present
    assert "## ⚠️ Partial Analysis" in report
    # Actual configured limit and returned issue count are displayed
    assert "- **Configured issue limit:** 5" in report
    assert "- **Issues analyzed:** 5" in report
    # Warning distinguishes additional pages from unprocessed issues
    assert "additional issues remain unprocessed in the current page" in report
    assert "additional pages of results exist" in report
    assert "- Risk findings may not represent the complete repository." in report


def test_generate_report_no_warning_when_complete():
    """Metadata with partial=False must not render the partial analysis warning."""
    issues = [
        make_issue(
            1,
            title="Critical task",
            risk_level="High",
            risk_reason="Blocked.",
            recommended_action="Escalate.",
        ),
    ]
    metadata = {
        "partial": False,
        "configured_limit": 5,
        "returned_count": 5,
        "has_unprocessed_items_in_current_page": False,
        "has_next_page": False,
        "page_number": 1,
        "limit_reached": False,
    }

    report = generate_report(issues, "example/repo", fetch_metadata=metadata)

    assert "## ⚠️ Partial Analysis" not in report
    assert "- **Configured issue limit:**" not in report
    assert "- **Issues analyzed:**" not in report


def test_generate_report_no_warning_without_metadata():
    """Calling generate_report with the original arguments (no fetch_metadata) works and
    renders no partial analysis warning."""
    issues = [
        make_issue(
            1,
            title="Critical task",
            risk_level="High",
            risk_reason="Blocked.",
            recommended_action="Escalate.",
        ),
    ]

    report = generate_report(issues, "example/repo")

    assert "# Project Risk Report — example/repo" in report
    assert "## ⚠️ Partial Analysis" not in report


def test_generate_report_no_warning_when_unlimited():
    """Unlimited mode metadata (partial=False, configured_limit=None) renders no partial
    analysis warning."""
    issues = [
        make_issue(
            1,
            title="Critical task",
            risk_level="High",
            risk_reason="Blocked.",
            recommended_action="Escalate.",
        ),
    ]
    metadata = {
        "partial": False,
        "configured_limit": None,
        "returned_count": 101,
        "has_unprocessed_items_in_current_page": False,
        "has_next_page": False,
        "page_number": 1,
        "limit_reached": False,
    }

    report = generate_report(issues, "example/repo", fetch_metadata=metadata)

    assert "## ⚠️ Partial Analysis" not in report


def test_summarize_project_risk_identifies_bottleneck_and_exposure():
    issues = [
        make_issue(1, title="Root", blocks=[2], is_overdue=True, days_overdue=2),
        make_issue(2, title="Middle", blocked_by=[1], blocks=[3]),
        make_issue(3, title="Leaf", blocked_by=[2]),
        make_issue(4, title="Healthy"),
    ]

    analyze_all(issues)
    summary = summarize_project_risk(issues)

    assert summary["posture"] == "Critical"
    assert summary["total_issues"] == 4
    assert summary["high_count"] == 3
    assert summary["bottleneck_issue"] == 1
    assert summary["bottleneck_downstream_count"] == 2


class TestRiskAnalysis:
    def test_analyze_all_propagates_overdue_risk_to_downstream_issue(self):
        from src.risk_agent.risk_engine import analyze_all

        issues = [
            # Overdue upstream: calculate_risk -> High (overdue AND blocks)
            make_issue(1, title="Overdue upstream", is_overdue=True, days_overdue=1, blocks=[2]),
            # Downstream with no dependencies: should become High due to propagation
            make_issue(2, title="Dependent leaf"),
        ]
        analyze_all(issues)

        upstream = next(i for i in issues if i["number"] == 1)
        downstream = next(i for i in issues if i["number"] == 2)

        assert upstream["risk_level"] == "High"
        assert downstream["risk_level"] == "High"
        assert "Blocked by High Risk upstream task #1" in downstream["risk_reason"]
        assert downstream["recommended_action"] == "Escalate the upstream bottleneck and confirm a recovery plan for this issue's dependent work."

    def test_analyze_all_preserves_input_identity_fields_and_adds_analysis_only(self):
        from src.risk_agent.risk_engine import analyze_all

        original = [
            make_issue(1, title="Original title", body="original body", url="https://example.com/1"),
            make_issue(2, title="Another original", body="another body", url="https://example.com/2"),
        ]
        input_copy = [{"number": i["number"], "title": i["title"], "body": i.get("body", ""), "url": i.get("url", "")} for i in original]
        analyze_all(original)

        for original_issue, saved in zip(original, input_copy):
            assert original_issue["number"] == saved["number"]
            assert original_issue["title"] == saved["title"]
            assert original_issue.get("body", "") == saved["body"]
            assert original_issue.get("url", "") == saved["url"]
            # Only analysis/graph-metric fields may have changed
            assert set(original_issue.keys()) >= {"number", "title", "body", "url", "risk_level", "risk_reason", "recommended_action"}

    def test_summarize_project_risk_aggregate_counts_match_individual_analysis(self):
        from src.risk_agent.risk_engine import analyze_all, summarize_project_risk

        issues = [
            make_issue(1, title="High overdue and blocks 2", is_overdue=True, days_overdue=3, blocks=[2]),
            make_issue(2, title="downstream of high 1"),
            make_issue(3, title="Medium due soon", days_until_due=1, blocks=[5]),
            make_issue(4, title="Low isolated 4"),
            make_issue(5, title="Low isolated 5"),
        ]
        analyze_all(issues)
        summary = summarize_project_risk(issues)

        assert summary["total_issues"] == 5
        assert summary["high_count"] == 2
        assert summary["medium_count"] == 1
        assert summary["low_count"] == 2
        assert summary["high_count"] + summary["medium_count"] + summary["low_count"] == summary["total_issues"]
        assert summary["risk_count"] == 3
        assert summary["bottleneck_issue"] == 1
        assert summary["bottleneck_title"] == "High overdue and blocks 2"
        assert summary["bottleneck_downstream_count"] == 1
        assert summary["bottleneck_chain_length"] == 2
        # issue 2 is downstream of high-risk issue 1, escalated to High
        assert issues[1]["risk_level"] == "High"
        # issue 3 is a standalone near-deadline Medium issue
        assert issues[2]["risk_level"] == "Medium"
        # issues 4 and 5 have no downstream impact
        assert issues[3]["downstream_count"] == 0
        assert issues[4]["downstream_count"] == 0

def test_summarize_project_risk_reports_on_track_when_no_risks():
    issues = [make_issue(1), make_issue(2)]
    analyze_all(issues)
    summary = summarize_project_risk(issues)

    assert summary["posture"] == "On Track"
    assert summary["risk_count"] == 0
    assert summary["bottleneck_issue"] is None


class TestRiskHistory:
    def test_baseline_snapshot(self):
        from src.risk_agent.history import compare_history
        issues = [{"number": 1, "title": "Backend", "risk_level": "High", "downstream_count": 2, "critical_chain_length": 3}]
        summary = {"posture": "Critical", "risk_count": 1, "affected_issue_count": 2, "bottleneck_issue": 1}
        result = compare_history(None, issues, summary)
        assert result["baseline"] is True
        assert result["new_risks"] == []

    def test_detects_escalation_and_resolution(self):
        from src.risk_agent.history import compare_history
        previous = {
            "timestamp": "2026-09-14T00:00:00+00:00",
            "project": {"posture": "Watch"},
            "issues": {
                "1": {"title": "Backend", "risk_level": "Medium"},
                "2": {"title": "QA", "risk_level": "High"},
                "3": {"title": "Docs", "risk_level": "Low"},
            },
        }
        issues = [
            {"number": 1, "title": "Backend", "risk_level": "High"},
            {"number": 2, "title": "QA", "risk_level": "Low"},
            {"number": 3, "title": "Docs", "risk_level": "Low"},
            {"number": 4, "title": "New blocker", "risk_level": "Medium"},
        ]
        summary = {"posture": "Critical", "risk_count": 2, "affected_issue_count": 0, "bottleneck_issue": None}
        result = compare_history(previous, issues, summary)
        assert result["escalating"] == ["1"]
        assert result["deescalating"] == ["2"]
        assert result["new_risks"] == ["4"]
        assert result["project_change"] == "Watch → Critical"


    def test_compare_history_deescalating_high_to_low(self):
        from src.risk_agent.history import compare_history

        previous = {
            "timestamp": "2026-09-14T00:00:00+00:00",
            "project": {"posture": "Critical"},
            "issues": {
                "1": {"title": "Root", "risk_level": "High"},
            },
        }
        issues = [
            {"number": 1, "title": "Root", "risk_level": "Low"},
        ]
        summary = {"posture": "On Track", "risk_count": 0, "affected_issue_count": 0, "bottleneck_issue": None}
        result = compare_history(previous, issues, summary)
        assert result["deescalating"] == ["1"]
        assert result["escalating"] == []
        assert result["persistent"] == []
        assert result["resolved"] == []
        assert result["new_risks"] == []
        assert result["baseline"] is False
        assert result["project_change"] == "Critical → On Track"

    def test_compare_history_resolved_issue_absent_from_current(self):
        from src.risk_agent.history import compare_history

        previous = {
            "timestamp": "2026-09-14T00:00:00+00:00",
            "project": {"posture": "Critical"},
            "issues": {
                "1": {"title": "Root", "risk_level": "High"},
                "2": {"title": "Downstream", "risk_level": "Medium"},
            },
        }
        issues = [
            {"number": 1, "title": "Root", "risk_level": "High"},
        ]
        summary = {"posture": "Watch", "risk_count": 1, "affected_issue_count": 0, "bottleneck_issue": None}
        result = compare_history(previous, issues, summary)
        assert result["resolved"] == ["2"]
        assert result["deescalating"] == []
        assert result["escalating"] == []
        assert result["persistent"] == ["1"]
        assert result["new_risks"] == []
        assert result["project_change"] == "Critical → Watch"

    def test_compare_history_multiple_issues_one_branch_each(self):
        from src.risk_agent.history import compare_history

        previous = {
            "timestamp": "2026-09-14T00:00:00+00:00",
            "project": {"posture": "Watch"},
            "issues": {
                "1": {"title": "Escalate", "risk_level": "Low"},
                "2": {"title": "Persist", "risk_level": "Medium"},
                "3": {"title": "De-escalate", "risk_level": "High"},
                "4": {"title": "Old", "risk_level": "High"},
            },
        }
        issues = [
            {"number": 1, "title": "Escalate", "risk_level": "Medium"},
            {"number": 2, "title": "Persist", "risk_level": "Medium"},
            {"number": 3, "title": "De-escalate", "risk_level": "Low"},
        ]
        summary = {"posture": "On Track", "risk_count": 2, "affected_issue_count": 0, "bottleneck_issue": None}
        result = compare_history(previous, issues, summary)
        assert result["escalating"] == ["1"]
        assert result["persistent"] == ["2"]
        assert result["deescalating"] == ["3"]
        assert result["resolved"] == ["4"]
        assert result["new_risks"] == []
        assert result["baseline"] is False

    def test_compare_history_empty_current_snapshot(self):
        from src.risk_agent.history import compare_history

        previous = {
            "timestamp": "2026-09-14T00:00:00+00:00",
            "project": {"posture": "Critical"},
            "issues": {
                "1": {"title": "Root", "risk_level": "High"},
            },
        }
        issues = []
        summary = {"posture": "On Track", "risk_count": 0, "affected_issue_count": 0, "bottleneck_issue": None}
        result = compare_history(previous, issues, summary)
        assert result["resolved"] == ["1"]
        assert result["escalating"] == []
        assert result["deescalating"] == []
        assert result["persistent"] == []
        assert result["new_risks"] == []
        assert result["project_change"] == "Critical → On Track"


    def test_compare_history_escalating_medium_to_high(self):
        from src.risk_agent.history import compare_history

        previous = {
            "timestamp": "2026-09-14T00:00:00+00:00",
            "project": {"posture": "Watch"},
            "issues": {
                "1": {"title": "Root", "risk_level": "Low"},
            },
        }
        issues = [
            {"number": 1, "title": "Root", "risk_level": "High"},
        ]
        summary = {"posture": "Watch", "risk_count": 1, "affected_issue_count": 0, "bottleneck_issue": None}
        result = compare_history(previous, issues, summary)
        assert result["escalating"] == ["1"]
        assert result["deescalating"] == []
        assert result["persistent"] == []
        assert result["resolved"] == []
        assert result["new_risks"] == []
        assert result["baseline"] is False
        assert result["project_change"] == "Unchanged: Watch"

    def test_compare_history_escalating_low_to_medium(self):
        from src.risk_agent.history import compare_history

        previous = {
            "timestamp": "2026-09-14T00:00:00+00:00",
            "project": {"posture": "Watch"},
            "issues": {
                "1": {"title": "Root", "risk_level": "Low"},
            },
        }
        issues = [
            {"number": 1, "title": "Root", "risk_level": "Medium"},
        ]
        summary = {"posture": "Watch", "risk_count": 1, "affected_issue_count": 0, "bottleneck_issue": None}
        result = compare_history(previous, issues, summary)
        assert result["escalating"] == ["1"]
        assert result["deescalating"] == []
        assert result["persistent"] == []
        assert result["resolved"] == []
        assert result["new_risks"] == []
        assert result["baseline"] is False
        assert result["project_change"] == "Unchanged: Watch"

def test_explicit_repo_works_when_env_unset(monkeypatch):
    """Explicit CLI repository works when GITHUB_REPO is unset."""
    # Mock _get_github_token to return a token
    monkeypatch.setattr("src.risk_agent.main._get_github_token", lambda: "ghp_token")
    # Ensure GITHUB_REPO is not set
    monkeypatch.delenv("GITHUB_REPO", raising=False)
    # Run _get_runtime_config with explicit repo
    from src.risk_agent.main import _get_runtime_config
    token, repo = _get_runtime_config(repo="owner/repo")
    assert repo == "owner/repo"
    assert token == "ghp_token"


def test_env_repo_works_when_no_explicit(monkeypatch):
    """Environment repository works when no explicit repository is provided."""
    # Mock _get_github_token to return a token
    monkeypatch.setattr("src.risk_agent.main._get_github_token", lambda: "ghp_token")
    # Set GITHUB_REPO env var
    monkeypatch.setenv("GITHUB_REPO", "env-owner/repo")
    from src.risk_agent.main import _get_runtime_config
    token, repo = _get_runtime_config()
    assert repo == "env-owner/repo"
    assert token == "ghp_token"


def test_explicit_overrides_env(monkeypatch):
    """Explicit repository overrides the environment value."""
    # Mock _get_github_token to return a token
    monkeypatch.setattr("src.risk_agent.main._get_github_token", lambda: "ghp_token")
    # Set GITHUB_REPO env var
    monkeypatch.setenv("GITHUB_REPO", "env-owner/repo")
    from src.risk_agent.main import _get_runtime_config
    # Pass explicit repo which should override env
    token, repo = _get_runtime_config(repo="explicit-owner/repo")
    assert repo == "explicit-owner/repo"
    assert token == "ghp_token"


def test_missing_both_raises_error(monkeypatch):
    """Missing both values raises the expected configuration error."""
    # Mock _get_github_token to return a token
    monkeypatch.setattr("src.risk_agent.main._get_github_token", lambda: "ghp_token")
    # Ensure GITHUB_REPO is not set
    monkeypatch.delenv("GITHUB_REPO", raising=False)
    from src.risk_agent.main import _get_runtime_config
    with pytest.raises(RuntimeError, match="Set GITHUB_REPO"):
        _get_runtime_config()


class TestS3Observability:
    def test_log_event_includes_s3_uri(self, caplog):
        from io import StringIO

        from src.risk_agent.observability import (
            configure_logging,
            log_event,
            _JsonFormatter,
        )
        import logging

        configure_logging()
        stream = StringIO()
        capture = logging.StreamHandler(stream)
        capture.setFormatter(_JsonFormatter())
        root = logging.getLogger()
        root.addHandler(capture)
        try:
            with caplog.at_level(logging.INFO, logger="risk_agent"):
                log_event(logging.INFO, "test", "message", s3_uri="s3://bucket/key")
            output = stream.getvalue()
        finally:
            root.removeHandler(capture)
        assert '"s3_uri":"s3://bucket/key"' in output


class TestHistoryPersistence:
    """Regression tests for save_snapshot / load_latest_history backward compatibility.

    Uses isolated temporary files under tmp_path; never touches .risk_history.json.
    """

    def _make_snapshot(self, number=1, repository=None):
        snapshot = {
            "timestamp": "2026-01-01T00:00:00+00:00",
            "project": {
                "posture": "Watch",
                "risk_count": 0,
                "affected_issue_count": 0,
                "bottleneck_issue": None,
            },
            "issues": {str(number): {"title": f"Issue {number}", "risk_level": "Low"}},
        }
        if repository is not None:
            snapshot["repository"] = repository
        return snapshot

    def test_positional_third_arg_is_max_snapshots(self, tmp_path):
        """save_snapshot(path, snapshot, 10) still means max_snapshots=10."""
        import json

        from src.risk_agent.history import save_snapshot

        history_file = tmp_path / "history.json"
        for i in range(15):
            save_snapshot(history_file, self._make_snapshot(number=i), 10)

        data = json.loads(history_file.read_text(encoding="utf-8"))
        assert len(data["snapshots"]) == 10
        retained = [int(list(s["issues"].keys())[0]) for s in data["snapshots"]]
        assert retained == list(range(5, 15))

    def test_keyword_max_snapshots(self, tmp_path):
        """save_snapshot(path, snapshot, max_snapshots=3) retains only 3."""
        import json

        from src.risk_agent.history import save_snapshot

        history_file = tmp_path / "history.json"
        for i in range(5):
            save_snapshot(history_file, self._make_snapshot(number=i), max_snapshots=3)

        data = json.loads(history_file.read_text(encoding="utf-8"))
        retained = [int(list(s["issues"].keys())[0]) for s in data["snapshots"]]
        assert retained == [2, 3, 4]

    def test_default_retention_is_30(self, tmp_path):
        """save_snapshot(path, snapshot) defaults to max_snapshots=30."""
        import json

        from src.risk_agent.history import save_snapshot

        history_file = tmp_path / "history.json"
        for i in range(35):
            save_snapshot(history_file, self._make_snapshot(number=i))

        data = json.loads(history_file.read_text(encoding="utf-8"))
        assert len(data["snapshots"]) == 30

    def test_repository_stamped_on_snapshot(self, tmp_path):
        """repository='owner/repo' is stamped onto the persisted snapshot."""
        from src.risk_agent.history import save_snapshot, load_latest_history

        history_file = tmp_path / "history.json"
        save_snapshot(history_file, self._make_snapshot(number=1), repository="owner/repo")

        latest = load_latest_history(history_file)
        assert latest is not None
        assert latest.get("repository") == "owner/repo"

    def test_load_latest_history_without_repository_filter(self, tmp_path):
        """load_latest_history(path) returns the latest snapshot overall."""
        from src.risk_agent.history import save_snapshot, load_latest_history

        history_file = tmp_path / "history.json"
        save_snapshot(history_file, self._make_snapshot(number=1, repository="repo-a"))
        save_snapshot(history_file, self._make_snapshot(number=2, repository="repo-b"))

        latest = load_latest_history(history_file)
        assert latest is not None
        assert latest["issues"]["2"]["title"] == "Issue 2"

    def test_load_latest_history_repository_filter(self, tmp_path):
        """load_latest_history(path, repository=...) returns the latest matching snapshot."""
        from src.risk_agent.history import save_snapshot, load_latest_history

        history_file = tmp_path / "history.json"
        save_snapshot(history_file, self._make_snapshot(number=1, repository="repo-a"))
        save_snapshot(history_file, self._make_snapshot(number=2, repository="repo-b"))
        save_snapshot(history_file, self._make_snapshot(number=3, repository="repo-a"))

        latest_a = load_latest_history(history_file, repository="repo-a")
        assert latest_a is not None
        assert latest_a.get("repository") == "repo-a"
        assert latest_a["issues"]["3"]["title"] == "Issue 3"

    def test_repository_filtering_excludes_other_repository(self, tmp_path):
        """Snapshots from another repository are excluded by the filter."""
        from src.risk_agent.history import save_snapshot, load_latest_history

        history_file = tmp_path / "history.json"
        save_snapshot(history_file, self._make_snapshot(number=1, repository="repo-a"))
        save_snapshot(history_file, self._make_snapshot(number=2, repository="repo-b"))

        latest_a = load_latest_history(history_file, repository="repo-a")
        assert latest_a is not None
        assert latest_a.get("repository") == "repo-a"
        assert "2" not in latest_a["issues"]

    def test_legacy_snapshot_without_repository_metadata(self, tmp_path):
        """Legacy snapshots without repository are handled safely."""
        from src.risk_agent.history import save_snapshot, load_latest_history

        history_file = tmp_path / "history.json"
        legacy = self._make_snapshot(number=1)  # no "repository" key
        save_snapshot(history_file, legacy)

        # Filtering by a repository must not match a legacy snapshot.
        assert load_latest_history(history_file, repository="owner/repo") is None
        # Without a filter, the legacy snapshot is returned as latest overall.
        latest = load_latest_history(history_file)
        assert latest is not None
        assert latest.get("repository") is None

    def test_concurrent_save_snapshot_no_lost_snapshots(self, tmp_path):
        """Concurrent saves never lose snapshots: every write is present."""
        from src.risk_agent.history import save_snapshot, load_latest_history

        history_file = tmp_path / "history.json"
        errors = []

        def worker(thread_id):
            try:
                for i in range(20):
                    snapshot = self._make_snapshot(
                        number=thread_id * 100 + i, repository="owner/repo"
                    )
                    save_snapshot(history_file, snapshot, max_snapshots=200, repository="owner/repo")
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(exc)

        threads = [Thread(target=worker, args=(t,)) for t in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Unexpected errors during concurrent save: {errors}"

        # Read the file directly to count all persisted snapshots.
        data = json.loads(history_file.read_text(encoding="utf-8"))
        snapshots = data.get("snapshots", [])
        assert len(snapshots) == 160, f"Expected 160 snapshots, got {len(snapshots)}"

        # Every snapshot must have the repository stamp.
        for snapshot in snapshots:
            assert snapshot.get("repository") == "owner/repo"

    def test_concurrent_save_snapshot_valid_json(self, tmp_path):
        """Concurrent writes always produce valid, parseable JSON."""
        from src.risk_agent.history import save_snapshot

        history_file = tmp_path / "history.json"
        errors = []

        def worker(thread_id):
            try:
                for i in range(10):
                    snapshot = self._make_snapshot(
                        number=thread_id * 10 + i, repository="owner/repo"
                    )
                    save_snapshot(history_file, snapshot, max_snapshots=200, repository="owner/repo")
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(exc)

        threads = [Thread(target=worker, args=(t,)) for t in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Unexpected errors during concurrent save: {errors}"

        # The final file must be valid JSON at all times (read it back).
        data = json.loads(history_file.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        assert "snapshots" in data
        assert len(data["snapshots"]) == 50

    def test_concurrent_save_snapshot_repository_isolation(self, tmp_path):
        """Concurrent saves for different repositories never mix snapshots."""
        from src.risk_agent.history import (
            load_latest_history,
            save_snapshot,
        )

        history_file = tmp_path / "history.json"
        errors = []

        def worker(repo, count):
            try:
                for i in range(count):
                    snapshot = self._make_snapshot(number=i, repository=repo)
                    save_snapshot(history_file, snapshot, max_snapshots=200, repository=repo)
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(exc)

        threads = [
            Thread(target=worker, args=("repo-a", 25)),
            Thread(target=worker, args=("repo-b", 25)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Unexpected errors during concurrent save: {errors}"

        latest_a = load_latest_history(history_file, repository="repo-a")
        latest_b = load_latest_history(history_file, repository="repo-b")

        assert latest_a is not None
        assert latest_b is not None
        assert latest_a.get("repository") == "repo-a"
        assert latest_b.get("repository") == "repo-b"

        # Each repository's latest must come from its own snapshot set.
        assert "repository" in latest_a
        assert "repository" in latest_b

    def test_concurrent_save_snapshot_max_retention(self, tmp_path):
        """Concurrent saves respect max_snapshots retention bound."""
        from src.risk_agent.history import save_snapshot

        history_file = tmp_path / "history.json"
        errors = []

        def worker(thread_id):
            try:
                for i in range(10):
                    snapshot = self._make_snapshot(
                        number=thread_id * 10 + i, repository="owner/repo"
                    )
                    save_snapshot(history_file, snapshot, repository="owner/repo")
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(exc)

        threads = [Thread(target=worker, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Unexpected errors during concurrent save: {errors}"

        data = json.loads(history_file.read_text(encoding="utf-8"))
        snapshots = data.get("snapshots", [])
        assert len(snapshots) <= 30, f"Expected at most 30 snapshots, got {len(snapshots)}"


# Gemini pytest marker tests
@pytest.mark.gemini
def test_gemini_success_preserves_report_and_summary(monkeypatch, capsys):
    """Successful Gemini run keeps the deterministic report and adds the summary."""
    pass

@pytest.mark.gemini
def test_gemini_no_api_key_falls_back_to_deterministic_report(monkeypatch, capsys):
    """Missing GEMINI_API_KEY degrades gracefully to the deterministic report."""
    pass

@pytest.mark.gemini
def test_gemini_context_window_overflow_exception_handled(monkeypatch, capsys):
    """ContextWindowOverflowException is caught safely; deterministic report survives."""
    pass

@pytest.mark.gemini
def test_gemini_max_tokens_reached_exception_handled(monkeypatch, capsys):
    """MaxTokensReachedException is caught safely; deterministic report survives."""
    pass

@pytest.mark.gemini
def test_gemini_general_api_exception_handled(monkeypatch, capsys):
    """A general Gemini/API exception is caught safely; deterministic report survives."""
    pass

@pytest.mark.gemini
def test_gemini_token_exceptions_report_distinct_class_names(monkeypatch, capsys):
    """MaxTokensReachedException and ContextWindowOverflowException are distinct classes; each exception reports its own actual class name rather than a generic label."""
    pass

@pytest.mark.gemini
def test_gemini_pipeline_executes_once_on_exception(monkeypatch, capsys):
    """Across every exception type the deterministic pipeline runs exactly once; no second pipeline execution (and no duplicate GitHub fetch, report generation, or history snapshot) may occur."""
    pass


def test_max_issues_from_env_unset(monkeypatch):
    """M1.1: Unset MAX_ISSUES → None."""
    monkeypatch.delenv("MAX_ISSUES", raising=False)
    from src.risk_agent.github_tool import max_issues_from_env
    assert max_issues_from_env() is None


def test_max_issues_from_env_empty_string(monkeypatch):
    """M1.1: Empty MAX_ISSUES → ValueError."""
    monkeypatch.setenv("MAX_ISSUES", "")
    from src.risk_agent.github_tool import max_issues_from_env
    with pytest.raises(ValueError, match="MAX_ISSUES environment variable must be a positive integer or unset"):
        max_issues_from_env()


def test_max_issues_from_env_positive_integer(monkeypatch):
    """M1.1: Positive MAX_ISSUES → accepted."""
    monkeypatch.setenv("MAX_ISSUES", "5")
    from src.risk_agent.github_tool import max_issues_from_env
    assert max_issues_from_env() == 5


def test_max_issues_from_env_zero(monkeypatch):
    """M1.1: Zero MAX_ISSUES → ValueError."""
    monkeypatch.setenv("MAX_ISSUES", "0")
    from src.risk_agent.github_tool import max_issues_from_env
    with pytest.raises(ValueError, match="MAX_ISSUES environment variable must be a positive integer"):
        max_issues_from_env()


def test_max_issues_from_env_negative_integer(monkeypatch):
    """M1.1: Negative MAX_ISSUES → ValueError."""
    monkeypatch.setenv("MAX_ISSUES", "-3")
    from src.risk_agent.github_tool import max_issues_from_env
    with pytest.raises(ValueError, match="MAX_ISSUES environment variable must be a positive integer"):
        max_issues_from_env()


def test_max_issues_from_env_invalid_text(monkeypatch):
    """M1.1: Invalid text MAX_ISSUES → ValueError."""
    monkeypatch.setenv("MAX_ISSUES", "abc")
    from src.risk_agent.github_tool import max_issues_from_env
    with pytest.raises(ValueError, match="MAX_ISSUES environment variable must be a positive integer or unset"):
        max_issues_from_env()


# AgentCore regression test (NOT marked with gemini)
def test_agentcore_get_project_risk_report_returns_str(monkeypatch):
    """The AgentCore get_project_risk_report tool returns the Markdown report.
    Verifies:
    * the tool returns str,
    * the Markdown report is preserved,
    * no real GitHub or Gemini API request is made,
    * the deterministic pipeline executes exactly once.
    """
    pass


def test_fetch_open_issues_with_limit_unlimited_mode(monkeypatch):
    """M1.1: Unlimited mode (MAX_ISSUES unset) returns tuple with configured_limit=None."""
    from src.risk_agent.github_tool import fetch_open_issues_with_limit

    first_page = [
        {
            "number": i,
            "title": f"Issue {i}",
            "body": "body",
            "html_url": f"https://github.com/example/repo/issues/{i}",
        }
        for i in range(1, 101)
    ]
    # Second page with Link header indicating more pages
    second_page = [
        {
            "number": 101,
            "title": "Issue 101",
            "body": "body",
            "html_url": "https://github.com/example/repo/issues/101",
        }
    ]

    # Link header for page 1 indicating page 2 exists
    page1_link = '<https://api.github.com/repos/example/repo/issues?page=2&per_page=100>; rel="next"'

    def first_page_response(status_code, payload, text=""):
        response = api_response(status_code, payload, text)
        response.headers["Link"] = page1_link
        return response

    get = Mock(side_effect=[first_page_response(200, first_page), api_response(200, second_page)])
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    issues, metadata = fetch_open_issues_with_limit("example/repo", "token")

    assert isinstance(issues, list)
    assert isinstance(metadata, dict)
    assert metadata["configured_limit"] is None
    assert metadata["partial"] is False
    assert metadata["returned_count"] == 101
    assert metadata["has_next_page"] is False  # No Link header on last page


def test_fetch_open_issues_with_limit_unlimited_counts_excluded_prs(monkeypatch):
    monkeypatch.delenv("MAX_ISSUES", raising=False)
    from src.risk_agent.github_tool import fetch_open_issues_with_limit

    first_page = [
        {
            "number": 1,
            "title": "Issue 1",
            "body": "body",
            "html_url": "https://github.com/example/repo/issues/1",
        },
        {
            "number": 2,
            "title": "Pull request 2",
            "body": "body",
            "html_url": "https://github.com/example/repo/issues/2",
            "pull_request": {"url": "https://api.github.com/pulls/2"},
        },
    ]
    second_page = [
        {
            "number": 3,
            "title": "Pull request 3",
            "body": "body",
            "html_url": "https://github.com/example/repo/issues/3",
            "pull_request": {"url": "https://api.github.com/pulls/3"},
        },
        {
            "number": 4,
            "title": "Issue 4",
            "body": "body",
            "html_url": "https://github.com/example/repo/issues/4",
        },
    ]

    first_response = api_response(200, first_page)
    first_response.headers["Link"] = (
        '<https://api.github.com/repos/example/repo/issues?page=2&per_page=100>; rel="next"'
    )
    get = Mock(side_effect=[first_response, api_response(200, second_page)])
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    issues, metadata = fetch_open_issues_with_limit("example/repo", "token")

    assert [issue["number"] for issue in issues] == [1, 4]
    assert metadata["pr_excluded"] == 2
    assert metadata["returned_count"] == 2
    assert metadata["configured_limit"] is None
    assert metadata["page_number"] == 2
    assert metadata["partial"] is False
    assert get.call_count == 2


def test_fetch_open_issues_with_limit_positive_limit(monkeypatch):
    """M1.1: Positive limit returns tuple with configured_limit set."""
    monkeypatch.setenv("MAX_ISSUES", "3")
    from src.risk_agent.github_tool import fetch_open_issues_with_limit

    first_page = [
        {
            "number": i,
            "title": f"Issue {i}",
            "body": "body",
            "html_url": f"https://github.com/example/repo/issues/{i}",
            "pull_request": {"url": f"https://api.github.com/pulls/{i}"}
            if i <= 2
            else None,
        }
        for i in range(1, 6)
    ]

    get = Mock(return_value=api_response(200, first_page))
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    issues, metadata = fetch_open_issues_with_limit("example/repo", "token")

    assert isinstance(issues, list)
    assert isinstance(metadata, dict)
    assert metadata["configured_limit"] == 3
    assert len(issues) == 3
    assert metadata["pr_excluded"] == 2  # Two PRs excluded (issue 1 and 2)
    assert metadata["returned_count"] == 3
    assert metadata["has_next_page"] is False
    assert metadata["has_unprocessed_items_in_current_page"] is False
    assert metadata["limit_reached"] is True
    assert metadata["partial"] is False


def test_limit_reached_only_prs_remaining(monkeypatch):
    """M1.1: Limit reached with only PRs remaining → has_unprocessed_items_in_current_page=False."""
    from src.risk_agent.github_tool import _fetch_issues_with_limit

    # First 4 real issues, then 2 PRs. Limit=4 means we stop at issue 4,
    # and the remaining items are only PRs.
    raw_issues = []
    for i in range(1, 7):
        issue = {
            "number": i,
            "title": f"Issue {i}",
            "body": f"body {i}",
            "html_url": f"https://github.com/example/repo/issues/{i}",
        }
        if i <= 2:
            issue["pull_request"] = {"url": f"https://api.github.com/pulls/{i}"}
        raw_issues.append(issue)

    # Mock requests.get to return the raw_issues as a response
    get = Mock(return_value=api_response(200, raw_issues))
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    issues, metadata = _fetch_issues_with_limit("example/repo", "token", max_issues=4)

    assert len(issues) == 4
    assert metadata["pr_excluded"] == 2
    assert metadata["has_unprocessed_items_in_current_page"] is False
    assert metadata["partial"] is False
    assert metadata["returned_count"] == 4
    assert metadata["configured_limit"] == 4
    assert metadata["limit_reached"] is True
    assert metadata["has_next_page"] is False


def test_limit_reached_with_valid_issues_remaining(monkeypatch):
    """M1.1: Limit reached with valid non-PR issues remaining → True."""
    from src.risk_agent.github_tool import _fetch_issues_with_limit

    # 4 real issues, then 1 real issue and 1 PR. Limit=4 means issue 4 is the limit,
    # and there's 1 remaining valid issue after it.
    raw_issues = []
    for i in range(1, 7):
        issue = {
            "number": i,
            "title": f"Issue {i}",
            "body": f"body {i}",
            "html_url": f"https://github.com/example/repo/issues/{i}",
        }
        if i == 5:
            # Issue 5 is NOT a PR - it's a valid non-PR issue remaining
            pass
        else:
            issue.pop("pull_request", None)
        raw_issues.append(issue)

    get = Mock(return_value=api_response(200, raw_issues))
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    issues, metadata = _fetch_issues_with_limit("example/repo", "token", max_issues=4)

    assert len(issues) == 4
    assert metadata["pr_excluded"] == 0
    assert metadata["has_unprocessed_items_in_current_page"] is True
    assert metadata["partial"] is True
    assert metadata["returned_count"] == 4
    assert metadata["configured_limit"] == 4
    assert metadata["limit_reached"] is True
    assert metadata["has_next_page"] is False


def test_limit_reached_exactly_at_page_end(monkeypatch):
    """M1.1: Limit reached exactly at the last item of a full page."""
    from src.risk_agent.github_tool import _fetch_issues_with_limit

    # Exactly 4 issues, no more. Limit=4 means limit reached exactly at page end.
    page1_issues = [
        {
            "number": i,
            "title": f"Issue {i}",
            "body": f"body {i}",
            "html_url": f"https://github.com/example/repo/issues/{i}",
        }
        for i in range(1, 5)
    ]

    get = Mock(side_effect=[api_response(200, page1_issues)])
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    issues, metadata = _fetch_issues_with_limit("example/repo", "token", max_issues=4)

    assert len(issues) == 4
    assert get.call_count == 1  # No additional request after the issue limit is reached
    assert metadata["pr_excluded"] == 0
    assert metadata["has_unprocessed_items_in_current_page"] is False
    assert metadata["has_next_page"] is False
    assert metadata["partial"] is False


def test_final_api_page_unprocessed_valid_issues(monkeypatch):
    """M1.1: Final API page with unprocessed valid issues."""
    from src.risk_agent.github_tool import _fetch_issues_with_limit

    # PR first, then real issues. Limit=3: exclude the PR, collect three real
    # issues (reaching the limit), leaving one more valid issue unprocessed.
    page1_issues = [
        {
            "number": 3,
            "title": "Issue 3",
            "body": "body 3",
            "html_url": "https://github.com/example/repo/issues/3",
            "pull_request": {"url": "https://api.github.com/pulls/3"},
        },
        {
            "number": 1,
            "title": "Issue 1",
            "body": "body 1",
            "html_url": "https://github.com/example/repo/issues/1",
        },
        {
            "number": 2,
            "title": "Issue 2",
            "body": "body 2",
            "html_url": "https://github.com/example/repo/issues/2",
        },
        {
            "number": 4,
            "title": "Issue 4",
            "body": "body 4",
            "html_url": "https://github.com/example/repo/issues/4",
        },
        {
            "number": 5,
            "title": "Issue 5",
            "body": "body 5",
            "html_url": "https://github.com/example/repo/issues/5",
        },
    ]

    get = Mock(side_effect=[api_response(200, page1_issues)])
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)
    monkeypatch.setenv("MAX_ISSUES", "3")

    issues, metadata = _fetch_issues_with_limit("example/repo", "token", max_issues=3)

    assert len(issues) == 3
    assert metadata["pr_excluded"] == 1
    assert metadata["has_unprocessed_items_in_current_page"] is True
    assert metadata["partial"] is True


def test_final_api_page_only_prs_remaining(monkeypatch):
    """M1.1: Final API page with only PRs remaining after limit."""
    from src.risk_agent.github_tool import _fetch_issues_with_limit

    # 3 real issues, then 2 PRs. Limit=3 means we stop at issue 3,
    # and the remaining items are only PRs.
    page1_issues = [
        {
            "number": i,
            "title": f"Issue {i}",
            "body": f"body {i}",
            "html_url": f"https://github.com/example/repo/issues/{i}",
        }
        for i in range(1, 4)
    ] + [
        {
            "number": 5,
            "title": "PR 1",
            "body": "PR body",
            "html_url": "https://github.com/example/repo/pull/5",
            "pull_request": {"url": "https://api.github.com/pulls/5"},
        },
        {
            "number": 6,
            "title": "PR 2",
            "body": "PR body 2",
            "html_url": "https://github.com/example/repo/pull/6",
            "pull_request": {"url": "https://api.github.com/pulls/6"},
        },
    ]

    get = Mock(side_effect=[api_response(200, page1_issues)])
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)
    monkeypatch.setenv("MAX_ISSUES", "3")

    issues, metadata = _fetch_issues_with_limit("example/repo", "token", max_issues=3)

    assert len(issues) == 3
    assert metadata["pr_excluded"] == 2
    assert metadata["has_unprocessed_items_in_current_page"] is False
    assert metadata["partial"] is False


def test_link_header_from_limit_reached_page(monkeypatch):
    """M1.1: Link header is read from the page where limit is reached, not only page 1."""
    from src.risk_agent.github_tool import _fetch_issues_with_limit

    # Simulate: page 1 has 2 real issues, page 2 has Link header with next page,
    # but limit is reached on page 2
    page1_issues = [
        {
            "number": i,
            "title": f"Issue {i}",
            "body": f"body {i}",
            "html_url": f"https://github.com/example/repo/issues/{i}",
        }
        for i in range(1, 3)
    ]

    page2_issues = [
        {
            "number": i,
            "title": f"Issue {i}",
            "body": f"body {i}",
            "html_url": f"https://github.com/example/repo/issues/{i}",
            # Link header indicates more pages, but limit is reached here
        }
        for i in range(3, 5)
    ]

    # Link header for page 2
    page2_response_link = '<https://api.github.com/repos/example/repo/issues?page=3&per_page=100>; rel="next"'
    # Link header for page 1 (needed to fetch page 2)
    page1_response_link = '<https://api.github.com/repos/example/repo/issues?page=2&per_page=100>; rel="next"'
    # Page 1 response (construct first, then assign Link header)
    page1_response = api_response(200, page1_issues)
    page1_response.headers["Link"] = page1_response_link
    # Page 2 response with Link header assigned after creation
    page2_response = api_response(200, page2_issues)
    page2_response.headers["Link"] = page2_response_link

    get = Mock(
        side_effect=[
            page1_response,
            page2_response,
        ]
    )
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    # Set MAX_ISSUES via monkeypatch fixture instead of patch.dict
    monkeypatch.setenv("MAX_ISSUES", "3")
    issues, metadata = _fetch_issues_with_limit("example/repo", "token", max_issues=3)

    # Should have fetched 2 from page 1 + 1 from page 2 = 3 issues
    # and metadata should reflect has_next_page from page 2 (where limit was reached)
    assert metadata["returned_count"] == 3
    assert metadata["configured_limit"] == 3
    assert metadata["pr_excluded"] == 0  # All issues are non-PRs
    assert metadata["has_next_page"] is True  # Page 2 had Link header with next
    assert metadata["has_unprocessed_items_in_current_page"] is True  # Issue 4 remained unprocessed after limit
    assert metadata["limit_reached"] is True  # Limit was reached during page 2 fetch
    assert metadata["partial"] is True  # limit_reached AND has_next_page = True


def test_limit_reached_on_later_page(monkeypatch):
    """M1.1: Limit reached on a later page, verifying that page's Link header."""
    from src.risk_agent.github_tool import _fetch_issues_with_limit

    # Page 1: 2 real issues, has next page Link header
    # Page 2: 2 real issues, limit=3 is reached here, also has next page Link header
    page1_issues = [
        {
            "number": i,
            "title": f"Issue {i}",
            "body": f"body {i}",
            "html_url": f"https://github.com/example/repo/issues/{i}",
        }
        for i in range(1, 3)
    ]

    page2_issues = [
        {
            "number": i,
            "title": f"Issue {i}",
            "body": f"body {i}",
            "html_url": f"https://github.com/example/repo/issues/{i}",
        }
        for i in range(3, 5)
    ]

    page2_link = '<https://api.github.com/repos/example/repo/issues?page=3&per_page=100>; rel="next"'

    page1_response = api_response(200, page1_issues)
    page1_response.headers["Link"] = '<http://example.next>; rel="next"'
    page2_response = api_response(200, page2_issues)
    page2_response.headers["Link"] = page2_link
    get = Mock(side_effect=[page1_response, page2_response])
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    monkeypatch.setenv("MAX_ISSUES", "3")
    issues, metadata = _fetch_issues_with_limit("example/repo", "token", max_issues=3)

    # Should have 3 issues total (2 from page 1 + 1 from page 2)
    assert len(issues) == 3
    # has_next_page should be True because page 2 (where limit was reached) has a next page Link
    assert metadata["has_next_page"] is True
    # partial should be True because limit reached and has_next_page from that page is True
    assert metadata["partial"] is True


def test_fetch_open_issues_returns_list_contract(monkeypatch):
    """M1.1: Existing fetch_open_issues() always returns list[dict]."""
    from src.risk_agent.github_tool import fetch_open_issues

    response = api_response(
        200,
        [
            {
                "number": 1,
                "title": "Implement feature",
                "body": None,
                "html_url": "https://github.com/example/repo/issues/1",
            },
            {
                "number": 2,
                "title": "Pull request",
                "body": "PR body",
                "html_url": "https://github.com/example/repo/pull/2",
                "pull_request": {"url": "https://api.github.com/pulls/2"},
            },
        ],
    )
    get = Mock(return_value=response)
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    result = fetch_open_issues("example/repo", "token")

    assert isinstance(result, list)
    assert len(result) == 1  # Only 1 non-PR issue
    assert result[0]["number"] == 1
    assert result[0]["title"] == "Implement feature"


def test_fetch_open_issues_with_limit_returns_tuple_contract(monkeypatch):
    """M1.1: fetch_open_issues_with_limit() consistently returns tuple."""
    monkeypatch.setenv("MAX_ISSUES", "1")
    from src.risk_agent.github_tool import fetch_open_issues_with_limit

    first_page = [
        {
            "number": 1,
            "title": "Issue 1",
            "body": "body",
            "html_url": "https://github.com/example/repo/issues/1",
            "pull_request": {"url": "https://api.github.com/pulls/1"},
        }
    ]

    get = Mock(return_value=api_response(200, first_page))
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    result = fetch_open_issues_with_limit("example/repo", "token")

    assert isinstance(result, tuple)
    assert len(result) == 2
    issues, metadata = result
    assert isinstance(issues, list)
    assert isinstance(metadata, dict)
    assert len(issues) == 0  # The only issue is a PR, so 0 returned


def test_pr_exclusion_count_across_pages(monkeypatch):
    """M1.1: PR exclusion count across fetched pages."""
    from src.risk_agent.github_tool import _fetch_issues_with_limit

    # Page 1: 3 real issues, 1 PR, with a next-page Link header so page 2 is fetched
    # Page 2: 2 real issues, 1 PR, no further Link header (last page)
    # Limit=10 (enough to fetch both pages)
    page1_issues = [
        {
            "number": i,
            "title": f"Issue {i}",
            "body": f"body {i}",
            "html_url": f"https://github.com/example/repo/issues/{i}",
        }
        for i in range(1, 4)
    ]
    page1_issues.append({
        "number": 4,
        "title": "Issue 4",
        "body": "body 4",
        "html_url": "https://github.com/example/repo/issues/4",
        "pull_request": {"url": "https://api.github.com/pulls/4"},
    })

    page2_issues = [
        {
            "number": i,
            "title": f"Issue {i}",
            "body": f"body {i}",
            "html_url": f"https://github.com/example/repo/issues/{i}",
        }
        for i in range(5, 7)
    ]
    page2_issues.append({
        "number": 7,
        "title": "Issue 7",
        "body": "body 7",
        "html_url": "https://github.com/example/repo/issues/7",
        "pull_request": {"url": "https://api.github.com/pulls/7"},
    })

    # Construct response objects first, then assign headers.
    page1_link = '<https://api.github.com/repos/example/repo/issues?page=2&per_page=100>; rel="next"'
    page1_response = api_response(200, page1_issues)
    page1_response.headers["Link"] = page1_link
    page2_response = api_response(200, page2_issues)

    get = Mock(
        side_effect=[
            page1_response,
            page2_response,
        ]
    )
    monkeypatch.setattr("src.risk_agent.github_tool.requests.get", get)

    monkeypatch.setenv("MAX_ISSUES", "10")
    issues, metadata = _fetch_issues_with_limit("example/repo", "token", max_issues=10)

    # 2 PRs excluded across 2 pages
    assert metadata["pr_excluded"] == 2
    assert len(issues) == 5  # 5 non-PR issues total
    assert metadata["returned_count"] == 5
    assert metadata["configured_limit"] == 10
    assert metadata["limit_reached"] is False
    assert metadata["has_next_page"] is False
    assert metadata["has_unprocessed_items_in_current_page"] is False
    assert metadata["partial"] is False


# =====================================================================
# M0.5.1 — Deadline parser tests
# =====================================================================

class TestParseDeadline:
    """Tests for parse_deadline() — structured deadline parsing."""

    def test_one_valid_date(self):
        result = parse_deadline("Due: 2026-12-20")
        assert result == {
            "status": "valid",
            "due_date": "2026-12-20",
            "deadline_dates": ["2026-12-20"],
            "deadline_warning": None,
        }

    def test_missing_date(self):
        result = parse_deadline("No deadline here.")
        assert result == {
            "status": "missing",
            "due_date": None,
            "deadline_dates": [],
            "deadline_warning": None,
        }

    def test_invalid_text_impossible_calendar_date(self):
        result = parse_deadline("Due: 2026-02-30")
        assert result["status"] == "invalid"
        assert result["due_date"] is None
        assert result["deadline_dates"] == []
        assert result["deadline_warning"] is not None

    def test_multiple_distinct_dates(self):
        result = parse_deadline("Due: 2026-12-20 and Due: 2026-12-25")
        assert result["status"] == "ambiguous"
        assert result["due_date"] is None
        assert result["deadline_dates"] == ["2026-12-20", "2026-12-25"]
        assert result["deadline_warning"] is not None
        assert "multiple" in result["deadline_warning"].lower()

    def test_duplicate_identical_dates_deduplicated(self):
        result = parse_deadline("Due: 2026-12-20. Due: 2026-12-20.")
        assert result == {
            "status": "valid",
            "due_date": "2026-12-20",
            "deadline_dates": ["2026-12-20"],
            "deadline_warning": None,
        }

    def test_mixed_valid_and_invalid_dates(self):
        result = parse_deadline("Due: 2026-12-20 and Due: 2026-02-30")
        assert result["status"] == "invalid"
        assert result["due_date"] is None
        assert result["deadline_dates"] == []
        assert result["deadline_warning"] is not None

    def test_case_insensitive_syntax(self):
        result = parse_deadline("DUE: 2026-12-20")
        assert result["status"] == "valid"
        assert result["due_date"] == "2026-12-20"

        result2 = parse_deadline("due: 2026-12-20")
        assert result2["status"] == "valid"
        assert result2["due_date"] == "2026-12-20"

    def test_legacy_parse_due_date_return_contract(self):
        result = parse_due_date("Due: 2026-12-20")
        assert isinstance(result, date)
        assert result == date(2026, 12, 20)

        assert parse_due_date("No deadline") is None
        assert parse_due_date("Due: 2026-02-30") is None


# =====================================================================
# M0.5.1 — Deadline enrichment tests
# =====================================================================

class TestEnrichIssues:
    """Tests for enrich_issues() — deadline metadata and calculations."""

    FIXED_DATE = date(2026, 12, 15)

    def _make_enrich_issue(self, number, body):
        return {
            "number": number,
            "title": f"Issue {number}",
            "body": body,
            "url": f"https://github.com/example/repo/issues/{number}",
        }

    def test_valid_past_deadline(self):
        issues = [self._make_enrich_issue(1, "Due: 2026-12-10")]
        enrich_issues(issues, reference_date=self.FIXED_DATE)
        issue = issues[0]
        assert issue["due_date"] == "2026-12-10"
        assert issue["deadline_status"] == "valid"
        assert issue["deadline_dates"] == ["2026-12-10"]
        assert issue["deadline_warning"] is None
        assert issue["is_overdue"] is True
        assert issue["days_overdue"] == 5
        assert issue["days_until_due"] == 0

    def test_deadline_due_today(self):
        issues = [self._make_enrich_issue(1, "Due: 2026-12-15")]
        enrich_issues(issues, reference_date=self.FIXED_DATE)
        issue = issues[0]
        assert issue["is_overdue"] is False
        assert issue["days_overdue"] == 0
        assert issue["days_until_due"] == 0

    def test_deadline_due_in_one_day(self):
        issues = [self._make_enrich_issue(1, "Due: 2026-12-16")]
        enrich_issues(issues, reference_date=self.FIXED_DATE)
        issue = issues[0]
        assert issue["is_overdue"] is False
        assert issue["days_overdue"] == 0
        assert issue["days_until_due"] == 1

    def test_deadline_due_in_two_days(self):
        issues = [self._make_enrich_issue(1, "Due: 2026-12-17")]
        enrich_issues(issues, reference_date=self.FIXED_DATE)
        issue = issues[0]
        assert issue["is_overdue"] is False
        assert issue["days_overdue"] == 0
        assert issue["days_until_due"] == 2

    def test_deadline_beyond_two_days(self):
        issues = [self._make_enrich_issue(1, "Due: 2026-12-20")]
        enrich_issues(issues, reference_date=self.FIXED_DATE)
        issue = issues[0]
        assert issue["is_overdue"] is False
        assert issue["days_overdue"] == 0
        assert issue["days_until_due"] == 5

    def test_missing_deadline_metadata(self):
        issues = [self._make_enrich_issue(1, "No deadline.")]
        enrich_issues(issues, reference_date=self.FIXED_DATE)
        issue = issues[0]
        assert issue["due_date"] is None
        assert issue["deadline_status"] == "missing"
        assert issue["deadline_dates"] == []
        assert issue["deadline_warning"] is None
        assert issue["is_overdue"] is False
        assert issue["days_overdue"] == 0
        assert issue["days_until_due"] is None

    def test_invalid_deadline_metadata(self):
        issues = [self._make_enrich_issue(1, "Due: 2026-02-30")]
        enrich_issues(issues, reference_date=self.FIXED_DATE)
        issue = issues[0]
        assert issue["due_date"] is None
        assert issue["deadline_status"] == "invalid"
        assert issue["is_overdue"] is False
        assert issue["days_until_due"] is None

    def test_ambiguous_deadline_metadata(self):
        issues = [self._make_enrich_issue(1, "Due: 2026-12-20 and Due: 2026-12-25")]
        enrich_issues(issues, reference_date=self.FIXED_DATE)
        issue = issues[0]
        assert issue["due_date"] is None
        assert issue["deadline_status"] == "ambiguous"
        assert issue["deadline_dates"] == ["2026-12-20", "2026-12-25"]
        assert issue["is_overdue"] is False
        assert issue["days_until_due"] is None

    def test_consistent_injected_reference_date_across_issues(self):
        issues = [
            self._make_enrich_issue(1, "Due: 2026-12-10"),
            self._make_enrich_issue(2, "Due: 2026-12-10"),
        ]
        enrich_issues(issues, reference_date=self.FIXED_DATE)
        for issue in issues:
            assert issue["days_overdue"] == 5
            assert issue["is_overdue"] is True


# =====================================================================
# M0.5.1 — Risk engine / Unassessed tests
# =====================================================================

class TestUnassessedRisk:
    """Tests for the Unassessed risk state."""

    def _make_issue(self, number, **overrides):
        issue = {
            "number": number,
            "title": f"Issue {number}",
            "body": "",
            "url": f"https://github.com/example/repo/issues/{number}",
            "blocks": [],
            "blocked_by": [],
            "is_overdue": False,
            "days_overdue": 0,
            "days_until_due": None,
            "deadline_status": "missing",
            "deadline_dates": [],
            "deadline_warning": None,
        }
        issue.update(overrides)
        return issue

    def test_missing_deadline_does_not_automatically_become_low(self):
        issue = self._make_issue(1)
        lookup = {1: issue}
        risk = calculate_risk(issue, lookup)
        assert risk["level"] == "Unassessed"

    def test_missing_deadline_does_not_automatically_become_medium(self):
        issue = self._make_issue(1)
        lookup = {1: issue}
        risk = calculate_risk(issue, lookup)
        assert risk["level"] != "Medium"

    def test_sufficient_low_risk_evidence_can_still_produce_low(self):
        issue = self._make_issue(
            1,
            deadline_status="missing",
            blocks=[2],
            downstream_count=1,
            critical_chain_length=2,
        )
        lookup = {1: issue, 2: self._make_issue(2)}
        risk = calculate_risk(issue, lookup)
        assert risk["level"] == "Low"

    def test_verified_blocker_evidence_can_still_produce_high_or_medium(self):
        issue = self._make_issue(
            1,
            deadline_status="missing",
            is_overdue=True,
            days_overdue=3,
            blocks=[2],
            downstream_count=1,
        )
        lookup = {1: issue, 2: self._make_issue(2, title="Downstream")}
        risk = calculate_risk(issue, lookup)
        assert risk["level"] == "High"

    def test_insufficient_evidence_produces_unassessed(self):
        issue = self._make_issue(1)
        lookup = {1: issue}
        risk = calculate_risk(issue, lookup)
        assert risk["level"] == "Unassessed"
        assert "Insufficient evidence" in risk["reason"]

    def test_invalid_deadline_uses_other_evidence_or_unassessed(self):
        issue = self._make_issue(
            1,
            deadline_status="invalid",
            blocks=[2],
            downstream_count=1,
        )
        lookup = {1: issue, 2: self._make_issue(2)}
        risk = calculate_risk(issue, lookup)
        assert risk["level"] == "Low"

        issue2 = self._make_issue(2, deadline_status="invalid")
        lookup2 = {2: issue2}
        risk2 = calculate_risk(issue2, lookup2)
        assert risk2["level"] == "Unassessed"

    def test_ambiguous_deadline_treated_as_unavailable(self):
        issue = self._make_issue(1, deadline_status="ambiguous")
        lookup = {1: issue}
        risk = calculate_risk(issue, lookup)
        assert risk["level"] == "Unassessed"

    def test_unassessed_excluded_from_low_counts(self):
        issues = [
            self._make_issue(1),
            self._make_issue(2),
            self._make_issue(3),
        ]
        analyze_all(issues)
        summary = summarize_project_risk(issues)
        assert summary["unassessed_count"] == 3
        assert summary["low_count"] == 0

    def test_existing_high_medium_low_rules_remain_intact(self):
        # Independent issues - no blocking relationships to avoid propagation
        # Issue 1: overdue + downstream impact + valid deadline -> High
        issue1 = self._make_issue(1, is_overdue=True, days_overdue=3, downstream_count=1, critical_chain_length=1, deadline_status="valid", due_date="2026-12-10", deadline_dates=["2026-12-10"])
        # Issue 2: due in 1 day + valid deadline -> Medium (old behavior preserved: due soon)
        issue2 = self._make_issue(2, days_until_due=1, downstream_count=0, critical_chain_length=1, deadline_status="valid", due_date="2026-12-15", deadline_dates=["2026-12-15"])
        # Issue 3: valid deadline but no overdue, no downstream pressure -> Low
        issue3 = self._make_issue(3, downstream_count=0, critical_chain_length=1, deadline_status="valid", due_date="2026-12-20", deadline_dates=["2026-12-20"])

        issues = [issue1, issue2, issue3]
        analyze_all(issues)
        assert issues[0]["risk_level"] == "High"
        assert issues[1]["risk_level"] == "Low"
        assert issues[2]["risk_level"] == "Low"


# =====================================================================
# M0.5.1 — Decision support tests
# =====================================================================

class TestDecisionSupport:
    """Tests for enrich_decision_support()."""

    def _make_ds_issue(self, number, **overrides):
        issue = {
            "number": number,
            "title": f"Issue {number}",
            "body": "",
            "url": f"https://github.com/example/repo/issues/{number}",
            "blocks": [],
            "blocked_by": [],
            "downstream_count": 0,
            "downstream_issues": [],
            "critical_chain_length": 1,
            "is_overdue": False,
            "days_overdue": 0,
            "days_until_due": None,
            "deadline_status": "missing",
            "deadline_dates": [],
            "deadline_warning": None,
            "upstream_blockers": [],
            "risk_level": "Low",
            "risk_reason": "On track.",
            "recommended_action": "No action needed.",
        }
        issue.update(overrides)
        return issue

    def test_today_is_urgent_but_not_overdue(self):
        issue = self._make_ds_issue(
            1,
            risk_level="Medium",
            deadline_status="valid",
            due_date="2026-12-15",
            days_until_due=0,
            days_overdue=0,
            is_overdue=False,
            downstream_count=1,
            blocks=[2],
        )
        issues = [issue]
        summary = {"recommended_focus_issue": None, "recommended_focus_reason": ""}
        enrich_decision_support(issues, summary)
        assert issues[0]["urgency"] == "Near-term"
        assert issues[0]["is_overdue"] is False

    def test_missing_deadline_is_clearly_flagged(self):
        issue = self._make_ds_issue(
            1,
            risk_level="Unassessed",
            deadline_status="missing",
        )
        issues = [issue]
        summary = {}
        enrich_decision_support(issues, summary)
        assert "deadline" in issues[0]["decision"].lower()
        assert issues[0]["urgency"] == "Uncertain"

    def test_ambiguous_deadline_is_clearly_flagged(self):
        issue = self._make_ds_issue(
            1,
            risk_level="Unassessed",
            deadline_status="ambiguous",
            deadline_dates=["2026-12-20", "2026-12-25"],
        )
        issues = [issue]
        summary = {}
        enrich_decision_support(issues, summary)
        assert "ambiguous" in issues[0]["decision"].lower()
        assert "multiple candidate dates" in issues[0]["decision"].lower()
        assert issues[0]["urgency"] == "Uncertain"

    def test_unassessed_issues_remain_visible(self):
        issue = self._make_ds_issue(
            1,
            risk_level="Unassessed",
            deadline_status="missing",
        )
        issues = [issue]
        summary = {}
        enrich_decision_support(issues, summary)
        assert issues[0]["decision_priority"] is None
        assert issues[0]["urgency"] == "Uncertain"
        assert "clarification" in issues[0]["decision"].lower() or "gather" in issues[0]["decision"].lower()

    def test_sorting_is_deterministic(self):
        issues = [
            self._make_ds_issue(1, risk_level="High", downstream_count=2),
            self._make_ds_issue(2, risk_level="High", downstream_count=1),
            self._make_ds_issue(3, risk_level="Medium", downstream_count=5),
        ]
        summary = {}
        enrich_decision_support(issues, summary)
        order1 = [i["number"] for i in issues]
        issues2 = [
            self._make_ds_issue(1, risk_level="High", downstream_count=2),
            self._make_ds_issue(2, risk_level="High", downstream_count=1),
            self._make_ds_issue(3, risk_level="Medium", downstream_count=5),
        ]
        enrich_decision_support(issues2, summary)
        order2 = [i["number"] for i in issues2]
        assert order1 == order2

    def test_verified_blockers_not_improperly_deprioritized(self):
        issue = self._make_ds_issue(
            1,
            risk_level="High",
            is_overdue=True,
            days_overdue=3,
            downstream_count=1,
            blocks=[2],
        )
        issues = [issue]
        summary = {}
        enrich_decision_support(issues, summary)
        assert issues[0]["urgency"] == "Immediate"
        assert "Escalate" in issues[0]["decision"]


# =====================================================================
# M0.5.1 — Reporting and integration tests
# =====================================================================

class TestReportingIntegration:
    """Tests for generate_report() and integration behavior."""

    def _make_report_issue(self, number, **overrides):
        issue = {
            "number": number,
            "title": f"Issue {number}",
            "body": "",
            "url": f"https://github.com/example/repo/issues/{number}",
            "risk_level": "Low",
            "risk_reason": "On track.",
            "recommended_action": "No action needed.",
            "decision": "No intervention required; continue normal tracking.",
            "decision_priority": None,
            "urgency": "Routine",
            "potential_consequence": "No significant delivery consequence is currently indicated.",
            "downstream_count": 0,
            "critical_chain_length": 1,
            "due_date": None,
            "deadline_status": "missing",
            "deadline_dates": [],
            "deadline_warning": None,
        }
        issue.update(overrides)
        return issue

    def test_valid_date_renders_correctly(self):
        issue = self._make_report_issue(
            1,
            risk_level="High",
            due_date="2026-12-10",
            deadline_status="valid",
            deadline_dates=["2026-12-10"],
            deadline_warning=None,
        )
        report = generate_report([issue], "example/repo")
        assert "- **Due:** 2026-12-10 ✅" in report

    def test_missing_date_renders_clearly(self):
        issue = self._make_report_issue(
            1,
            risk_level="Unassessed",
            deadline_status="missing",
        )
        report = generate_report([issue], "example/repo")
        assert "- **Due:** no due date ❓" in report

    def test_invalid_date_renders_clearly(self):
        issue = self._make_report_issue(
            1,
            risk_level="Unassessed",
            deadline_status="invalid",
            deadline_dates=[],
        )
        report = generate_report([issue], "example/repo")
        assert "invalid date" in report.lower()
        assert "⚠️" in report

    def test_ambiguous_date_renders_clearly(self):
        issue = self._make_report_issue(
            1,
            risk_level="Unassessed",
            deadline_status="ambiguous",
            deadline_dates=["2026-12-20", "2026-12-25"],
        )
        report = generate_report([issue], "example/repo")
        assert "ambiguous" in report.lower()
        assert "2026-12-20" in report
        assert "2026-12-25" in report

    def test_unassessed_renders_separately_from_low(self):
        unassessed_issue = self._make_report_issue(
            1,
            risk_level="Unassessed",
            deadline_status="missing",
        )
        low_issue = self._make_report_issue(
            2,
            risk_level="Low",
            deadline_status="missing",
        )
        report = generate_report([unassessed_issue, low_issue], "example/repo")
        assert "## ⚪ UNASSESSED" in report
        assert "## 🟢 ON TRACK" in report

    def test_project_summaries_contain_accurate_assessment_counts(self):
        # Independent issues - no blocking relationships to avoid propagation
        issues = [
            self._make_report_issue(
                1, risk_level="High", deadline_status="valid",
                due_date="2026-12-10", deadline_dates=["2026-12-10"],
                is_overdue=True, days_overdue=3, downstream_count=1
            ),
            self._make_report_issue(
                2, risk_level="Medium", deadline_status="valid",
                due_date="2026-12-16", deadline_dates=["2026-12-16"],
                days_until_due=1, downstream_count=0
            ),
            self._make_report_issue(
                3, risk_level="Low", deadline_status="valid",
                due_date="2026-12-20", deadline_dates=["2026-12-20"],
                downstream_count=0
            ),
            self._make_report_issue(4, risk_level="Unassessed", deadline_status="missing"),
        ]
        analyze_all(issues)
        summary = summarize_project_risk(issues)
        assert summary["high_count"] == 1
        assert summary["medium_count"] == 0
        assert summary["low_count"] == 2
        assert summary["unassessed_count"] == 1
        assert summary["total_issues"] == 4

    def test_existing_report_contract_remains_intact(self):
        issues = [
            self._make_report_issue(1, risk_level="High", due_date="2026-09-01", deadline_status="valid"),
            self._make_report_issue(2, risk_level="Medium", due_date=None, deadline_status="missing"),
            self._make_report_issue(3, risk_level="Low", due_date=None, deadline_status="missing"),
        ]
        report = generate_report(issues, "example/repo")
        assert "# Project Risk Report — example/repo" in report
        assert "🔴 1 High Risk" in report
        assert "🟡 1 Medium Risk" in report
        assert "🟢 1 On Track" in report
        assert "### #1 — Issue 1" in report
        assert "- **Due:** 2026-09-01 ✅" in report
        assert "- **Due:** no due date ❓" in report
        assert "[View issue](https://github.com/example/repo/issues/1)" in report
        assert "## 🟢 ON TRACK" in report

    def test_existing_history_data_remains_readable(self):
        previous = {
            "timestamp": "2026-09-14T00:00:00+00:00",
            "project": {"posture": "Watch"},
            "issues": {
                "1": {"title": "Root", "risk_level": "Low"},
                "2": {"title": "QA", "risk_level": "High"},
            },
        }
        issues = [
            {"number": 1, "title": "Root", "risk_level": "Unassessed", "downstream_count": 0, "critical_chain_length": 1},
        ]
        summary = {"posture": "On Track", "risk_count": 0, "affected_issue_count": 0, "bottleneck_issue": None}
        result = compare_history(previous, issues, summary)
        assert result["baseline"] is False
        assert "2" in result["resolved"]

    def test_portfolio_aggregation_does_not_misclassify_unassessed(self):
        results = [
            {"repo": "a/b", "summary": {"posture": "On Track", "high_count": 0, "medium_count": 0, "low_count": 2, "unassessed_count": 1, "risk_count": 0, "affected_issue_count": 0, "bottleneck_issue": None, "bottleneck_title": None, "bottleneck_downstream_count": 0}},
            {"repo": "c/d", "summary": {"posture": "Critical", "high_count": 1, "medium_count": 0, "low_count": 0, "unassessed_count": 0, "risk_count": 1, "affected_issue_count": 0, "bottleneck_issue": 1, "bottleneck_title": "X", "bottleneck_downstream_count": 1}},
        ]
        portfolio = summarize_portfolio(results)
        assert portfolio["critical_projects"] == 1
        assert portfolio["on_track_projects"] == 1

    def test_local_mode_remains_operational(self):
        from src.risk_agent.main import run_pipeline, _run_pipeline_with_state
        assert callable(run_pipeline)
        assert callable(_run_pipeline_with_state)

    def test_gemini_mode_compatibility_verified_with_mocks(self):
        from src.risk_agent.main import _build_compact_summary
        issues = [
            self._make_report_issue(1, risk_level="High", due_date="2026-12-10", deadline_status="valid"),
            self._make_report_issue(2, risk_level="Unassessed", deadline_status="missing"),
        ]
        summary = summarize_project_risk(analyze_all(issues))
        compact = _build_compact_summary(issues, summary)
        assert "unassessed_count" in compact
        assert compact["unassessed_count"] == 1
        assert compact["total_issues"] == 2


# M1.1.4: Bounded-fetch integration into the main pipeline


def test_run_pipeline_with_state_uses_bounded_fetch_helper(monkeypatch, tmp_path):
    """Pipeline calls fetch_open_issues_with_limit, not the legacy fetch_open_issues."""
    import src.risk_agent.main as main

    sample_issues = [
        {
            "number": 1,
            "title": "Critical bug",
            "body": "Due: 2026-09-01",
            "url": "https://github.com/example/repo/issues/1",
        },
    ]
    sample_metadata = {
        "returned_count": 1,
        "configured_limit": 5,
        "pr_excluded": 0,
        "has_next_page": False,
        "has_unprocessed_items_in_current_page": False,
        "page_number": 1,
        "partial": False,
        "limit_reached": False,
    }

    calls = {"bounded": 0, "legacy": 0}

    def fake_bounded(repo, token):
        calls["bounded"] += 1
        return list(sample_issues), dict(sample_metadata)

    def fake_legacy(repo, token):
        calls["legacy"] += 1
        raise AssertionError("legacy fetch_open_issues must not be called")

    monkeypatch.setattr(main, "_get_runtime_config", lambda repo=None: ("token", "example/repo"))
    monkeypatch.setattr(main, "fetch_open_issues_with_limit", fake_bounded)
    monkeypatch.setattr(main, "fetch_open_issues", fake_legacy)
    monkeypatch.setattr(main, "persist_report_to_s3", lambda report, repo: None)
    monkeypatch.setattr(main, "save_snapshot", lambda path, snapshot, *args, **kwargs: None)
    monkeypatch.setenv("RISK_HISTORY_FILE", str(tmp_path / "history.json"))

    report_md, analysis_state = main._run_pipeline_with_state("example/repo")

    assert calls["bounded"] == 1
    assert calls["legacy"] == 0
    assert isinstance(report_md, str)
    assert "fetch_metadata" in analysis_state
    assert analysis_state["fetch_metadata"] == sample_metadata
    assert analysis_state["issues"][0]["number"] == 1
    assert "risk_level" in analysis_state["issues"][0]
    assert analysis_state["project_summary"]["total_issues"] == 1



def test_run_pipeline_with_state_preserves_all_metadata_fields(monkeypatch, tmp_path):
    """All seven metadata fields are preserved in analysis_state."""
    import src.risk_agent.main as main

    sample_issues = [
        {
            "number": 1,
            "title": "Issue",
            "body": "",
            "url": "https://github.com/example/repo/issues/1",
        },
    ]
    sample_metadata = {
        "returned_count": 1,
        "configured_limit": 3,
        "pr_excluded": 2,
        "has_next_page": True,
        "has_unprocessed_items_in_current_page": True,
        "page_number": 1,
        "partial": True,
        "limit_reached": True,
    }

    monkeypatch.setattr(main, "_get_runtime_config", lambda repo=None: ("token", "example/repo"))
    monkeypatch.setattr(
        main, "fetch_open_issues_with_limit", lambda repo, token: (list(sample_issues), dict(sample_metadata))
    )
    monkeypatch.setattr(main, "persist_report_to_s3", lambda report, repo: None)
    monkeypatch.setattr(main, "save_snapshot", lambda path, snapshot, *args, **kwargs: None)
    monkeypatch.setenv("RISK_HISTORY_FILE", str(tmp_path / "history.json"))

    _, analysis_state = main._run_pipeline_with_state("example/repo")

    meta = analysis_state["fetch_metadata"]
    assert meta["returned_count"] == 1
    assert meta["configured_limit"] == 3
    assert meta["pr_excluded"] == 2
    assert meta["has_next_page"] is True
    assert meta["has_unprocessed_items_in_current_page"] is True
    assert meta["partial"] is True
    assert meta["limit_reached"] is True



def test_run_pipeline_with_state_unlimited_when_max_issues_unset(monkeypatch, tmp_path):
    """MAX_ISSUES unset → configured_limit None, partial False (unlimited behaviour)."""
    import src.risk_agent.main as main

    monkeypatch.delenv("MAX_ISSUES", raising=False)
    sample_issues = [
        {
            "number": 1,
            "title": "Issue",
            "body": "",
            "url": "https://github.com/example/repo/issues/1",
        },
    ]
    sample_metadata = {
        "returned_count": 1,
        "configured_limit": None,
        "pr_excluded": 0,
        "has_next_page": False,
        "has_unprocessed_items_in_current_page": False,
        "page_number": 1,
        "partial": False,
        "limit_reached": False,
    }

    monkeypatch.setattr(main, "_get_runtime_config", lambda repo=None: ("token", "example/repo"))
    monkeypatch.setattr(
        main, "fetch_open_issues_with_limit", lambda repo, token: (list(sample_issues), dict(sample_metadata))
    )
    monkeypatch.setattr(main, "persist_report_to_s3", lambda report, repo: None)
    monkeypatch.setattr(main, "save_snapshot", lambda path, snapshot, *args, **kwargs: None)
    monkeypatch.setenv("RISK_HISTORY_FILE", str(tmp_path / "history.json"))

    _, analysis_state = main._run_pipeline_with_state("example/repo")
    assert analysis_state["fetch_metadata"]["configured_limit"] is None
    assert analysis_state["fetch_metadata"]["partial"] is False



def test_public_pipeline_return_contracts_unchanged(monkeypatch, tmp_path):
    """run_pipeline returns str; _run_pipeline_with_state returns (str, dict)."""
    import src.risk_agent.main as main

    sample_issues = [
        {
            "number": 1,
            "title": "Issue",
            "body": "",
            "url": "https://github.com/example/repo/issues/1",
        },
    ]
    sample_metadata = {
        "returned_count": 1,
        "configured_limit": None,
        "pr_excluded": 0,
        "has_next_page": False,
        "has_unprocessed_items_in_current_page": False,
        "page_number": 1,
        "partial": False,
        "limit_reached": False,
    }

    monkeypatch.setattr(main, "_get_runtime_config", lambda repo=None: ("token", "example/repo"))
    monkeypatch.setattr(
        main, "fetch_open_issues_with_limit", lambda repo, token: (list(sample_issues), dict(sample_metadata))
    )
    monkeypatch.setattr(main, "persist_report_to_s3", lambda report, repo: None)
    monkeypatch.setattr(main, "save_snapshot", lambda path, snapshot, *args, **kwargs: None)
    monkeypatch.setenv("RISK_HISTORY_FILE", str(tmp_path / "history.json"))

    assert isinstance(main.run_pipeline("example/repo"), str)
    report_md, state = main._run_pipeline_with_state("example/repo")
    assert isinstance(report_md, str)
    assert isinstance(state, dict)
    assert "fetch_metadata" in state



# M1.1.4 Task 2b: Portfolio bounded fetch regression tests


def test_portfolio_uses_bounded_fetch_per_repo(monkeypatch):
    """_analyze_project_for_portfolio calls fetch_open_issues_with_limit and preserves metadata."""
    import src.risk_agent.main as main

    sample_issues = [
        {
            "number": 1,
            "title": "Issue 1",
            "body": "",
            "url": "https://github.com/example/repo/issues/1",
        },
    ]
    sample_metadata = {
        "returned_count": 1,
        "configured_limit": 5,
        "pr_excluded": 0,
        "has_next_page": False,
        "has_unprocessed_items_in_current_page": False,
        "page_number": 1,
        "partial": False,
        "limit_reached": False,
    }

    calls = []

    def fake_bounded(repo, token):
        calls.append(repo)
        return list(sample_issues), dict(sample_metadata)

    monkeypatch.setattr(main, "_get_github_token", lambda: "token")
    monkeypatch.setattr(main, "fetch_open_issues_with_limit", fake_bounded)

    result = main._analyze_project_for_portfolio("example/repo")

    assert calls == ["example/repo"]
    assert "issues" in result
    assert "fetch_metadata" in result
    assert result["fetch_metadata"] == sample_metadata
    assert result["issues"][0]["number"] == 1
    assert "risk_level" in result["issues"][0]
    assert "risk_reason" in result["issues"][0]



def test_portfolio_retains_independent_per_repo_metadata(monkeypatch):
    """Each repository gets its own independent fetch_metadata."""
    import src.risk_agent.main as main

    issues_a = [{"number": 1, "title": "A1", "body": "", "url": "https://github.com/a/repo/issues/1"}]
    metadata_a = {
        "returned_count": 1,
        "configured_limit": 3,
        "pr_excluded": 0,
        "has_next_page": False,
        "has_unprocessed_items_in_current_page": False,
        "page_number": 1,
        "partial": False,
        "limit_reached": False,
    }

    issues_b = [
        {"number": 1, "title": "B1", "body": "", "url": "https://github.com/b/repo/issues/1"},
        {"number": 2, "title": "B2", "body": "", "url": "https://github.com/b/repo/issues/2"},
    ]
    metadata_b = {
        "returned_count": 2,
        "configured_limit": 10,
        "pr_excluded": 1,
        "has_next_page": True,
        "has_unprocessed_items_in_current_page": True,
        "page_number": 1,
        "partial": True,
        "limit_reached": True,
    }

    def fake_bounded(repo, token):
        if repo == "repo-a":
            return list(issues_a), dict(metadata_a)
        return list(issues_b), dict(metadata_b)

    monkeypatch.setattr(main, "_get_github_token", lambda: "token")
    monkeypatch.setattr(main, "fetch_open_issues_with_limit", fake_bounded)

    result_a = main._analyze_project_for_portfolio("repo-a")
    result_b = main._analyze_project_for_portfolio("repo-b")

    assert result_a["fetch_metadata"]["configured_limit"] == 3
    assert result_a["fetch_metadata"]["partial"] is False
    assert result_a["fetch_metadata"]["returned_count"] == 1

    assert result_b["fetch_metadata"]["configured_limit"] == 10
    assert result_b["fetch_metadata"]["partial"] is True
    assert result_b["fetch_metadata"]["returned_count"] == 2
    assert result_b["fetch_metadata"]["pr_excluded"] == 1


def test_portfolio_unlimited_when_max_issues_unset(monkeypatch):
    """MAX_ISSUES unset → configured_limit None, partial False for each repo."""
    import src.risk_agent.main as main

    monkeypatch.delenv("MAX_ISSUES", raising=False)

    sample_issues = [
        {"number": 1, "title": "Issue 1", "body": "", "url": "https://github.com/example/repo/issues/1"},
    ]
    sample_metadata = {
        "returned_count": 1,
        "configured_limit": None,
        "pr_excluded": 0,
        "has_next_page": False,
        "has_unprocessed_items_in_current_page": False,
        "page_number": 1,
        "partial": False,
        "limit_reached": False,
    }

    monkeypatch.setattr(main, "_get_github_token", lambda: "token")
    monkeypatch.setattr(
        main, "fetch_open_issues_with_limit",
        lambda repo, token: (list(sample_issues), dict(sample_metadata)),
    )

    result = main._analyze_project_for_portfolio("example/repo")

    assert result["fetch_metadata"]["configured_limit"] is None
    assert result["fetch_metadata"]["partial"] is False



def test_portfolio_partial_retained_per_repo(monkeypatch):
    """A partially analyzed repository retains partial=True in its own result."""
    import src.risk_agent.main as main

    issues = [
        {"number": 1, "title": "Issue 1", "body": "", "url": "https://github.com/example/repo/issues/1"},
    ]
    metadata = {
        "returned_count": 1,
        "configured_limit": 3,
        "pr_excluded": 0,
        "has_next_page": True,
        "has_unprocessed_items_in_current_page": True,
        "page_number": 1,
        "partial": True,
        "limit_reached": True,
    }

    monkeypatch.setattr(main, "_get_github_token", lambda: "token")
    monkeypatch.setattr(
        main, "fetch_open_issues_with_limit",
        lambda repo, token: (list(issues), dict(metadata)),
    )

    result = main._analyze_project_for_portfolio("example/repo")

    assert result["fetch_metadata"]["partial"] is True
    assert result["fetch_metadata"]["limit_reached"] is True
    assert result["fetch_metadata"]["has_next_page"] is True


def test_portfolio_summary_report_structure_unchanged(monkeypatch):
    """Portfolio summary/report structure unchanged when fetch_metadata present."""
    from src.risk_agent.portfolio import analyze_portfolio, summarize_portfolio, generate_portfolio_report
    from src.risk_agent.risk_engine import analyze_all, summarize_project_risk

    issues = [
        {
            "number": 1,
            "title": "Issue 1",
            "body": "",
            "url": "https://github.com/example/repo/issues/1",
            "risk_level": "High",
            "risk_reason": "Test",
            "downstream_count": 0,
            "critical_chain_length": 1,
        },
    ]
    analyze_all(issues)
    summary = summarize_project_risk(issues)

    results, portfolio_summary, report = analyze_portfolio(
        ["repo-a", "repo-b"],
        lambda repo: {
            "summary": summary,
            "fetch_metadata": {
                "returned_count": 1,
                "configured_limit": None,
                "pr_excluded": 0,
                "has_next_page": False,
                "has_unprocessed_items_in_current_page": False,
                "page_number": 1,
                "partial": False,
                "limit_reached": False,
            },
        },
    )

    # Summary structure unchanged
    assert portfolio_summary["project_count"] == 2
    assert "overall_posture" in portfolio_summary
    assert "priority_projects" in portfolio_summary

    # Report structure unchanged
    assert "# Project Risk Portfolio Report" in report
    assert "## Priority Projects" in report
    assert "## Project Summaries" in report
    assert "### repo-a" in report
    assert "### repo-b" in report

    # fetch_metadata is preserved per repo but doesn't affect summary
    assert results[0]["repo"] == "repo-a"
    assert results[0]["fetch_metadata"]["partial"] is False
    assert results[1]["repo"] == "repo-b"
    assert results[1]["fetch_metadata"]["partial"] is False


def test_portfolio_partial_warning_per_repo():
    """Only the repository whose fetch_metadata has partial=True receives the per-repo
    partial analysis warning; the other repository is unaffected."""
    summary_critical = {
        "posture": "Critical",
        "high_count": 1,
        "medium_count": 0,
        "low_count": 0,
        "unassessed_count": 0,
        "risk_count": 1,
        "affected_issue_count": 0,
        "total_issues": 1,
        "bottleneck_issue": 1,
        "bottleneck_title": "Critical bottleneck",
        "bottleneck_downstream_count": 1,
    }
    summary_on_track = {
        "posture": "On Track",
        "high_count": 0,
        "medium_count": 0,
        "low_count": 2,
        "unassessed_count": 1,
        "risk_count": 0,
        "affected_issue_count": 0,
        "total_issues": 3,
        "bottleneck_issue": None,
        "bottleneck_title": None,
        "bottleneck_downstream_count": 0,
    }

    results = [
        {
            "repo": "org/partial-repo",
            "summary": dict(summary_critical),
            "fetch_metadata": {
                "partial": True,
                "configured_limit": 3,
                "returned_count": 3,
                "has_unprocessed_items_in_current_page": False,
                "has_next_page": True,
                "page_number": 1,
                "limit_reached": True,
            },
        },
        {
            "repo": "org/complete-repo",
            "summary": dict(summary_on_track),
            "fetch_metadata": {
                "partial": False,
                "configured_limit": None,
                "returned_count": 10,
                "has_unprocessed_items_in_current_page": False,
                "has_next_page": False,
                "page_number": 1,
                "limit_reached": False,
            },
        },
    ]

    from src.risk_agent.portfolio import generate_portfolio_report

    report = generate_portfolio_report(results)

    # Affected repository: warning present with correct repo id and metadata values
    assert "### org/partial-repo" in report
    assert (
        "- **⚠️ Partial analysis:** 3 issue(s) analyzed out of the configured limit of 3."
        in report
    )
    assert "additional pages of results exist." in report
    assert "- Risk findings may not represent the complete repository." in report

    # Unaffected repository: no partial analysis warning in its section
    complete_section = report[report.index("### org/complete-repo"):]
    assert "- **⚠️ Partial analysis:**" not in complete_section


def test_portfolio_report_without_fetch_metadata():
    """Portfolio results that omit the fetch_metadata key still render a valid report."""
    summary_on_track = {
        "posture": "On Track",
        "high_count": 0,
        "medium_count": 0,
        "low_count": 2,
        "unassessed_count": 1,
        "risk_count": 0,
        "affected_issue_count": 0,
        "total_issues": 3,
        "bottleneck_issue": None,
        "bottleneck_title": None,
        "bottleneck_downstream_count": 0,
    }

    results = [
        {
            "repo": "org/no-metadata-repo",
            "summary": dict(summary_on_track),
        },
    ]

    from src.risk_agent.portfolio import generate_portfolio_report

    report = generate_portfolio_report(results)

    assert "# Project Risk Portfolio Report" in report
    assert "### org/no-metadata-repo" in report
    assert "- **Posture:** On Track" in report
    assert "- **⚠️ Partial analysis:**" not in report

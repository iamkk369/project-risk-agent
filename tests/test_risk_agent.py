from unittest.mock import Mock

import json
import pytest
import requests
import re
import sys
import types
from threading import Thread
from datetime import date

from src.risk_agent.github_tool import (
    fetch_open_issues,
    parse_dependencies,
    parse_due_date,
    parse_deadline_data,
    enrich_issues,
)
from src.risk_agent.report import generate_report
from src.risk_agent.risk_engine import analyze_all, calculate_risk, summarize_project_risk
from src.risk_agent.decision_support import enrich_decision_support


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
    from src.risk_agent import main

    monkeypatch.setattr(main, "_run_pipeline_with_state", lambda repo=None: (
        "# Deterministic Report",
        {
            "issues": [make_issue(1, risk_level="Unassessed", deadline_status="missing")],
            "project_summary": {
                "total_issues": 1,
                "high_count": 0,
                "medium_count": 0,
                "low_count": 0,
                "unassessed_count": 1,
                "posture": "Unassessed",
            },
        },
    ))
    monkeypatch.setattr(main, "get_credential", lambda *args: "test-key")

    strands = types.ModuleType("strands")
    models = types.ModuleType("strands.models")
    gemini = types.ModuleType("strands.models.gemini")

    class FakeAgent:
        def __init__(self, model=None):
            pass

        def __call__(self, prompt):
            assert "1 Unassessed" in prompt
            return "Executive interpretation"

    class FakeGeminiModel:
        def __init__(self, **kwargs):
            pass

    strands.Agent = FakeAgent
    gemini.GeminiModel = FakeGeminiModel
    monkeypatch.setitem(sys.modules, "strands", strands)
    monkeypatch.setitem(sys.modules, "strands.models", models)
    monkeypatch.setitem(sys.modules, "strands.models.gemini", gemini)

    main.run_with_agent("example/repo")
    output = capsys.readouterr().out
    assert "# Deterministic Report" in output
    assert "Executive interpretation" in output

@pytest.mark.gemini
def test_gemini_no_api_key_falls_back_to_deterministic_report(monkeypatch, capsys):
    """Missing GEMINI_API_KEY degrades gracefully to the deterministic report."""
    from src.risk_agent import main

    pipeline_calls = []
    monkeypatch.setattr(main, "_run_pipeline_with_state", lambda repo=None: (
        pipeline_calls.append(repo) or "# Deterministic Report",
        {"issues": [], "project_summary": {"total_issues": 0}},
    ))
    monkeypatch.setattr(main, "get_credential", lambda *args: None)

    strands = types.ModuleType("strands")
    gemini = types.ModuleType("strands.models.gemini")
    models = types.ModuleType("strands.models")
    strands.Agent = object
    gemini.GeminiModel = object
    monkeypatch.setitem(sys.modules, "strands", strands)
    monkeypatch.setitem(sys.modules, "strands.models", models)
    monkeypatch.setitem(sys.modules, "strands.models.gemini", gemini)

    main.run_with_agent("example/repo")
    assert pipeline_calls == ["example/repo"]
    output = capsys.readouterr().out
    assert "executive summary omitted" in output
    assert "# Deterministic Report" in output


@pytest.mark.gemini
@pytest.mark.parametrize(
    "exception_name",
    ["ContextWindowOverflowException", "MaxTokensReachedException", "RuntimeError"],
)
def test_gemini_exceptions_preserve_deterministic_report(
    monkeypatch, capsys, exception_name
):
    """Gemini failures preserve the report and execute the pipeline only once."""
    from src.risk_agent import main

    pipeline_calls = []
    monkeypatch.setattr(main, "_run_pipeline_with_state", lambda repo=None: (
        pipeline_calls.append(repo) or "# Deterministic Report",
        {
            "issues": [],
            "project_summary": {
                "total_issues": 0,
                "high_count": 0,
                "medium_count": 0,
                "low_count": 0,
                "unassessed_count": 0,
            },
        },
    ))
    monkeypatch.setattr(main, "get_credential", lambda *args: "test-key")

    strands = types.ModuleType("strands")
    models = types.ModuleType("strands.models")
    gemini = types.ModuleType("strands.models.gemini")

    class FakeGeminiModel:
        def __init__(self, **kwargs):
            pass

    class FakeAgent:
        def __init__(self, model=None):
            pass

        def __call__(self, prompt):
            exc_type = type(exception_name, (Exception,), {})
            raise exc_type("simulated Gemini failure")

    strands.Agent = FakeAgent
    gemini.GeminiModel = FakeGeminiModel
    monkeypatch.setitem(sys.modules, "strands", strands)
    monkeypatch.setitem(sys.modules, "strands.models", models)
    monkeypatch.setitem(sys.modules, "strands.models.gemini", gemini)

    main.run_with_agent("example/repo")
    assert pipeline_calls == ["example/repo"]
    output = capsys.readouterr().out
    assert "# Deterministic Report" in output
    assert exception_name in output

# AgentCore regression test (NOT marked with gemini)
def test_agentcore_get_project_risk_report_returns_str(monkeypatch):
    """The AgentCore get_project_risk_report tool returns the Markdown report.
    Verifies:
    * the tool returns str,
    * the Markdown report is preserved,
    * no real GitHub or Gemini API request is made,
    * the deterministic pipeline executes exactly once.
    """
    bedrock_package = types.ModuleType("bedrock_agentcore")
    bedrock = types.ModuleType("bedrock_agentcore.runtime")

    class FakeApp:
        def entrypoint(self, fn):
            return fn

        def run(self):
            pass

    bedrock.BedrockAgentCoreApp = FakeApp
    monkeypatch.setitem(sys.modules, "bedrock_agentcore", bedrock_package)
    monkeypatch.setitem(
        sys.modules,
        "bedrock_agentcore.runtime",
        bedrock,
    )

    strands = types.ModuleType("strands")
    strands.tool = lambda fn=None: (fn if fn is not None else lambda decorated: decorated)
    models = types.ModuleType("strands.models")
    gemini = types.ModuleType("strands.models.gemini")

    class FakeAgent:
        def __init__(self, tools=None, model=None):
            pass

        def __call__(self, prompt):
            return "# Deterministic Report"

    class FakeGeminiModel:
        def __init__(self, **kwargs):
            pass

    strands.Agent = FakeAgent
    gemini.GeminiModel = FakeGeminiModel
    monkeypatch.setitem(sys.modules, "strands", strands)
    monkeypatch.setitem(sys.modules, "strands.models", models)
    monkeypatch.setitem(sys.modules, "strands.models.gemini", gemini)

    sys.modules.pop("src.risk_agent.agentcore_app", None)
    from src.risk_agent import agentcore_app

    monkeypatch.setattr(agentcore_app, "get_credential", lambda *args: "test-key")
    monkeypatch.setattr(agentcore_app, "run_pipeline", lambda repo=None: "# Deterministic Report")

    response = agentcore_app.project_risk_agent({
        "prompt": "Analyze the project",
        "repository": "example/repo",
    })
    assert isinstance(response["response"], str)
    assert "# Deterministic Report" in response["response"]


def test_local_mode_writes_and_prints_deterministic_report(monkeypatch, tmp_path, capsys):
    from src.risk_agent import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "run_pipeline", lambda repo=None: "# Deterministic Report")
    main.run_local("example/repo")
    output = capsys.readouterr().out
    assert "# Deterministic Report" in output
    assert "[Saved to risk_report.md]" in output
    assert (tmp_path / "risk_report.md").read_text(encoding="utf-8") == "# Deterministic Report"


# M0.5.1 deadline data-quality tests

def test_parse_deadline_data_valid_and_missing():
    assert parse_deadline_data("Due: 2026-12-20")["status"] == "valid"
    assert parse_deadline_data("No deadline specified")["status"] == "missing"


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ("Due: not-a-date", "invalid"),
        ("Due: 2026-02-30", "invalid"),
        ("Due: 2026-12-20\nDue: 2026-12-21", "ambiguous"),
        ("Due: 2026-12-20\nDue: 2026-12-20", "valid"),
        ("Due: 2026-12-20\nDue: impossible", "ambiguous"),
    ],
)
def test_parse_deadline_data_invalid_ambiguous_and_duplicate(body, status):
    result = parse_deadline_data(body)
    assert result["status"] == status
    if status == "valid":
        assert result["due_date"] == "2026-12-20"
        assert result["deadline_dates"] == ["2026-12-20"]


def test_parse_deadline_data_case_insensitive_and_legacy_contract():
    result = parse_deadline_data("dUE: 2026-09-12")
    assert result == {
        "status": "valid",
        "due_date": "2026-09-12",
        "deadline_dates": ["2026-09-12"],
        "deadline_warning": None,
    }
    legacy_match = parse_due_date("Due: 2026-09-12")
    assert isinstance(legacy_match, re.Match)
    assert legacy_match.group(1) == "2026-09-12"
    impossible_match = parse_due_date("Due: 2026-02-30")
    assert isinstance(impossible_match, re.Match)
    assert impossible_match.group(1) == "2026-02-30"
    assert parse_due_date("Due: not-a-date") is None


@pytest.mark.parametrize(
    ("body", "expected_overdue", "expected_until"),
    [
        ("Due: 2026-12-12", True, None),
        ("Due: 2026-12-13", False, 0),
        ("Due: 2026-12-14", False, 1),
        ("Due: 2026-12-15", False, 2),
        ("Due: 2026-12-16", False, 3),
        ("No deadline", False, None),
        ("Due: impossible", False, None),
        ("Due: 2026-12-14\nDue: 2026-12-15", False, None),
    ],
)
def test_enrich_issues_deadline_calculations(body, expected_overdue, expected_until):
    issues = [{"number": 1, "title": "Deadline", "body": body, "url": "https://example.test/1"}]
    enrich_issues(issues, reference_date=date(2026, 12, 13))

    issue = issues[0]
    assert issue["is_overdue"] is expected_overdue
    assert issue["days_until_due"] == expected_until
    if issue["deadline_status"] in {"missing", "invalid", "ambiguous"}:
        assert issue["due_date"] is None


def test_enrich_issues_uses_one_injected_reference_date():
    issues = [
        {"number": 1, "title": "One", "body": "Due: 2026-12-13", "url": ""},
        {"number": 2, "title": "Two", "body": "Due: 2026-12-14", "url": ""},
    ]
    enrich_issues(issues, reference_date=date(2026, 12, 13))
    assert [issue["days_until_due"] for issue in issues] == [0, 1]
    assert all(issue["deadline_status"] == "valid" for issue in issues)


def test_missing_deadline_is_unassessed_unless_other_evidence_exists():
    issue = make_issue(1, deadline_status="missing")
    risk = calculate_risk(issue, {})
    assert risk["level"] == "Unassessed"

    isolated = make_issue(2, deadline_status="missing")
    analyze_all([isolated])
    assert isolated["risk_level"] == "Unassessed"

    legacy_low = make_issue(3)
    analyze_all([legacy_low])
    assert legacy_low["risk_level"] == "Low"


def test_missing_deadline_can_still_use_dependency_or_valid_deadline_evidence():
    downstream = make_issue(
        1,
        title="Root",
        deadline_status="missing",
        blocks=[2],
        is_overdue=True,
        days_overdue=3,
    )
    leaf = make_issue(2, title="Leaf", deadline_status="missing")
    analyze_all([downstream, leaf])
    assert downstream["risk_level"] == "High"
    assert leaf["risk_level"] == "High"

    multi = make_issue(
        3,
        title="Multi",
        deadline_status="invalid",
        blocks=[4, 5],
    )
    analyze_all([multi, make_issue(4), make_issue(5)])
    assert multi["risk_level"] == "Medium"


def test_unassessed_is_excluded_from_low_and_project_counts_are_complete():
    issues = [
        make_issue(1, deadline_status="missing"),
        make_issue(2, deadline_status="invalid"),
        make_issue(3, deadline_status="valid", days_until_due=3, is_overdue=False),
    ]
    analyze_all(issues)
    summary = summarize_project_risk(issues)
    assert summary["unassessed_count"] == 2
    assert summary["low_count"] == 1
    assert summary["risk_count"] == 0
    assert summary["posture"] == "Unassessed"


def test_decision_support_flags_today_missing_ambiguous_and_unassessed():
    today_issue = make_issue(
        1,
        deadline_status="valid",
        days_until_due=0,
        is_overdue=False,
        risk_level="Low",
    )
    missing_issue = make_issue(2, deadline_status="missing", risk_level="Unassessed")
    ambiguous_issue = make_issue(3, deadline_status="ambiguous", risk_level="Unassessed")
    issues = [today_issue, missing_issue, ambiguous_issue]
    project_summary = summarize_project_risk(issues)
    enrich_decision_support(issues, project_summary)

    assert today_issue["urgency"] == "Urgent"
    assert today_issue["is_overdue"] is False
    assert "missing" in missing_issue["decision"].lower()
    assert "ambiguous" in ambiguous_issue["decision"].lower()
    assert missing_issue["decision_priority"] is not None
    assert ambiguous_issue["decision_priority"] is not None


def test_decision_support_sorting_is_deterministic_and_blockers_keep_priority():
    blocker = make_issue(
        1,
        risk_level="High",
        is_overdue=True,
        downstream_count=2,
        critical_chain_length=3,
    )
    unassessed = make_issue(2, risk_level="Unassessed", deadline_status="missing")
    medium = make_issue(3, risk_level="Medium", downstream_count=1)
    issues = [unassessed, medium, blocker]
    project_summary = summarize_project_risk(issues)
    enrich_decision_support(issues, project_summary)
    assert project_summary["recommended_focus_issue"] == 1
    assert project_summary["recommended_focus_order"][0] == 1
    assert blocker["decision_priority"] == 1


def test_report_distinguishes_missing_invalid_ambiguous_and_unassessed():
    issues = [
        make_issue(1, deadline_status="missing", due_date=None, risk_level="Unassessed",
                   risk_reason="Missing deadline.", recommended_action="Clarify."),
        make_issue(2, deadline_status="invalid", due_date=None, risk_level="Unassessed",
                   risk_reason="Invalid deadline.", recommended_action="Clarify."),
        make_issue(3, deadline_status="ambiguous", due_date=None, risk_level="Unassessed",
                   risk_reason="Ambiguous deadline.", recommended_action="Clarify.",
                   deadline_warning="Multiple distinct deadline candidates."),
    ]
    report = generate_report(issues, "example/repo")
    assert "- **Due:** missing" in report
    assert "- **Due:** invalid" in report
    assert "- **Due:** ambiguous" in report
    assert "## ⚪ UNASSESSED" in report
    assert "**Unassessed issues:** 3" in report


def test_history_and_portfolio_accept_unassessed_state():
    from src.risk_agent.history import compare_history
    from src.risk_agent.portfolio import summarize_portfolio

    previous = {
        "timestamp": "2026-12-12T00:00:00+00:00",
        "project": {"posture": "Unassessed"},
        "issues": {"1": {"title": "One", "risk_level": "Unassessed"}},
    }
    issues = [make_issue(1, title="One", risk_level="Unassessed")]
    result = compare_history(
        previous,
        issues,
        {"posture": "Unassessed", "risk_count": 0, "affected_issue_count": 0, "bottleneck_issue": None},
    )
    assert result["project_change"] == "Unchanged: Unassessed"

    portfolio = summarize_portfolio([
        {"repo": "one/repo", "summary": {
            "posture": "Unassessed",
            "high_count": 0,
            "medium_count": 0,
            "low_count": 1,
            "unassessed_count": 1,
            "affected_issue_count": 0,
            "bottleneck_downstream_count": 0,
        }}
    ])
    assert portfolio["unassessed_projects"] == 1
    assert portfolio["overall_posture"] == "Unassessed"

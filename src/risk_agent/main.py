"""
Project Risk Agent - main entry point.

Two ways to run this:
1. python -m src.risk_agent.main --local -> runs the deterministic pipeline directly.
2. python -m src.risk_agent.main         -> runs it through the Strands Agent + Gemini,
                                            so the model adds the executive reasoning pass.
"""
import os
import re
import sys
import argparse
from dotenv import load_dotenv
from google.genai.types import HttpOptions
import httpx

from .github_tool import fetch_open_issues, fetch_open_issues_with_limit, enrich_issues
from .risk_engine import analyze_all, summarize_project_risk
from .report import generate_report
from .history import load_latest_history, compare_history, save_snapshot
from .decision_support import enrich_decision_support
from .security import get_credential
from .observability import configure_logging, log_event, set_request_id
from .portfolio import analyze_portfolio, parse_project_repos
from .storage import persist_report_to_s3

configure_logging()

load_dotenv()


def _get_github_token() -> str:
    """Read the GitHub credential at runtime."""
    github_token = get_credential("GITHUB_TOKEN", "GITHUB_TOKEN_SECRET_ARN")
    if not github_token:
        raise RuntimeError("Set GITHUB_TOKEN in your .env file.")
    return github_token


_REPO_OWNER_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?$")
_REPO_NAME_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?$")


def _validate_repo_format(value: str) -> str:
    """Validate and normalize a GitHub owner/repository identifier.

    Strips surrounding whitespace and enforces the owner/repository format.
    Raises ValueError for empty, malformed, or URL-based inputs.
    """
    if not isinstance(value, str):
        raise ValueError("Repository must be a string.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Repository cannot be empty or whitespace-only.")
    if cleaned.count("/") != 1:
        raise ValueError(
            f"Invalid repository format: '{value}'. Expected 'owner/repository'."
        )
    owner, repo_name = cleaned.split("/")
    if not _REPO_OWNER_RE.match(owner):
        raise ValueError(
            f"Invalid repository owner: '{owner}'. "
            "Use alphanumeric characters and hyphens only."
        )
    if "--" in owner:
        raise ValueError(
            f"Invalid repository owner: '{owner}'. Consecutive hyphens are not allowed."
        )
    if not _REPO_NAME_RE.match(repo_name):
        raise ValueError(
            f"Invalid repository name: '{repo_name}'. "
            "Use alphanumeric characters, hyphens, underscores, and periods only."
        )
    if ".." in repo_name:
        raise ValueError(
            f"Invalid repository name: '{repo_name}'. Consecutive periods are not allowed."
        )
    return cleaned


def _get_runtime_config(repo: str | None = None) -> tuple[str, str]:
    """Read the repository settings at runtime with configurable precedence.

    Precedence:
    - Explicit ``repo`` argument first.
    - ``GITHUB_REPO`` environment variable as fallback.
    - Raise ``RuntimeError`` if neither is provided.
    """
    github_repo = repo or os.getenv("GITHUB_REPO")
    if not github_repo:
        raise RuntimeError(
            "Set GITHUB_REPO to an owner/repository value, or provide --repo argument."
        )
    github_repo = _validate_repo_format(github_repo)
    return _get_github_token(), github_repo


def _build_compact_summary(issues: list[dict], project_summary: dict) -> dict:
    """Build a compact structured summary from deterministic analysis results.

    This is passed to Gemini instead of the full Markdown report, preventing
    token-limit exhaustion. Gemini only receives repository-level aggregated
    evidence, never issue numbers, titles, or individual issue details.

    Fields included:
    - Repository-level aggregates (total, counts, posture)
    - Metadata availability (due dates, dependencies)
    - Bottleneck aggregates (presence, downstream count, chain length)
    """
    total = project_summary.get("total_issues", len(issues))
    high_count = project_summary.get("high_count", 0)
    medium_count = project_summary.get("medium_count", 0)
    low_count = project_summary.get("low_count", 0)
    unassessed_count = project_summary.get("unassessed_count", 0)
    posture = project_summary.get("posture", "On Track")
    risk_count = project_summary.get("risk_count", 0)
    affected_issue_count = project_summary.get("affected_issue_count", 0)
    bottleneck_issue = project_summary.get("bottleneck_issue")
    bottleneck_downstream = project_summary.get("bottleneck_downstream_count", 0)
    bottleneck_chain = project_summary.get("bottleneck_chain_length", 0)

    # Count unique issues with due dates and dependency metadata
    issues_with_due_date = sum(
        1 for i in issues if i.get("due_date") is not None
    )
    dependency_issue_ids = {
        i.get("number", idx)
        for idx, i in enumerate(issues)
        if i.get("blocks") or i.get("blocked_by")
    }

    return {
        "total_issues": total,
        "high_count": high_count,
        "medium_count": medium_count,
        "low_count": low_count,
        "unassessed_count": unassessed_count,
        "posture": posture,
        "risk_count": risk_count,
        "affected_issue_count": affected_issue_count,
        "has_bottleneck": bottleneck_issue is not None,
        "bottleneck_downstream": bottleneck_downstream,
        "bottleneck_chain_length": bottleneck_chain,
        "issues_with_due_date": issues_with_due_date,
        "issues_with_dependencies": len(dependency_issue_ids),
    }


def _run_pipeline_with_state(repo: str | None = None) -> tuple[str, dict]:
    """Run the deterministic pipeline and return ``(report_md, analysis_state)``."""
    request_id = set_request_id()
    log_event(20, "analysis_started", "Project risk analysis started")
    github_token, github_repo = _get_runtime_config(repo)

    issues, fetch_metadata = fetch_open_issues_with_limit(github_repo, github_token)
    issues = enrich_issues(issues)
    issues = analyze_all(issues)
    project_summary = summarize_project_risk(issues)
    issues = enrich_decision_support(issues, project_summary)

    history_path = os.getenv("RISK_HISTORY_FILE", ".risk_history.json")
    previous = load_latest_history(history_path, repository=github_repo)
    trajectory = compare_history(previous, issues, project_summary)

    report_md = generate_report(issues, github_repo, trajectory, fetch_metadata)
    s3_uri = persist_report_to_s3(report_md, github_repo)
    if s3_uri:
        log_event(20, "report_persisted", "Risk report persisted to S3", repository=github_repo, s3_uri=s3_uri)
    save_snapshot(history_path, trajectory["current_snapshot"], repository=github_repo)
    log_event(20, "analysis_completed", "Project risk analysis completed", repository=github_repo, outcome=project_summary["posture"])

    analysis_state = {
        "issues": issues,
        "project_summary": project_summary,
        "trajectory": trajectory,
        "fetch_metadata": fetch_metadata,
    }

    return report_md, analysis_state


def run_pipeline(repo: str | None = None) -> str:
    """The core deterministic pipeline: fetch -> enrich -> score -> report."""
    report_md, _ = _run_pipeline_with_state(repo)
    return report_md


def run_portfolio() -> str:
    """Analyze all repositories configured in PROJECT_REPOS independently."""
    repos = parse_project_repos(os.getenv("PROJECT_REPOS"))
    if not repos:
        raise RuntimeError("Set PROJECT_REPOS to a comma-separated list of owner/repo values.")
    results, _, report = analyze_portfolio(
        repos,
        lambda project_repo: (lambda analyzed: {
            "summary": summarize_project_risk(analyzed["issues"]),
            "fetch_metadata": analyzed["fetch_metadata"],
        })(_analyze_project_for_portfolio(project_repo)),
    )
    return report


def _analyze_project_for_portfolio(repo: str) -> dict:
    """Run deterministic analysis for one repository without writing its report.

    Fetches issues with the configured MAX_ISSUES limit and preserves the
    per-repository fetch metadata so each repository's result stays isolated.
    """
    github_token = _get_github_token()
    issues, fetch_metadata = fetch_open_issues_with_limit(repo, github_token)
    issues = enrich_issues(issues)
    return {
        "issues": analyze_all(issues),
        "fetch_metadata": fetch_metadata,
    }

def _safe_print(text: str) -> None:
    """Print text to stdout without crashing on console-unsupported characters."""
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8", errors="replace"))
        buffer.write(b"\n")
        buffer.flush()
    else:
        print(text)


def run_local(repo: str | None = None):
    """Run the deterministic pipeline directly and print the report. No Strands agent call."""
    report_md = run_pipeline(repo)
    _safe_print(report_md)

    with open("risk_report.md", "w", encoding="utf-8") as f:
        f.write(report_md)
    _safe_print("\n\n[Saved to risk_report.md]")


def _gemini_prompt_for_compact_summary(compact: dict) -> str:
    """Build a compact prompt for Gemini using only aggregated evidence.

    Gemini receives structured data, not the full Markdown report.
    This prevents token-limit exhaustion and focuses Gemini on executive
    interpretation rather than report reproduction.

    The prompt emphasizes:
    - Verified deterministic findings only
    - Reasonable interpretation of those findings
    - Missing or unavailable evidence
    - No invented issue IDs, due dates, or dependency relationships
    """
    total = compact.get("total_issues", 0)
    high = compact.get("high_count", 0)
    medium = compact.get("medium_count", 0)
    low = compact.get("low_count", 0)
    posture = compact.get("posture", "On Track")
    risk_count = compact.get("risk_count", 0)
    affected = compact.get("affected_issue_count", 0)
    has_bottleneck = compact.get("has_bottleneck", False)
    bottleneck_downstream = compact.get("bottleneck_downstream", 0)
    bottleneck_chain = compact.get("bottleneck_chain_length", 0)
    due_date_meta = compact.get("issues_with_due_date", 0)
    dep_meta = compact.get("issues_with_dependencies", 0)

    # Build evidence summary - only what's actually known, no issue details
    evidence_parts = [
        f"Repository has {total} total issues analyzed.",
        f"Risk distribution: {high} High, {medium} Medium, {low} Low.",
        f"Project posture: {posture}.",
        f"Risk-bearing issues: {risk_count} of {total}.",
    ]

    if affected > 0:
        evidence_parts.append(
            f"{affected} issue(s) affected by downstream risk."
        )

    if has_bottleneck:
        evidence_parts.append(
            f"Primary bottleneck affects {bottleneck_downstream} downstream issue(s) "
            f"(chain depth {bottleneck_chain})."
        )

    if due_date_meta == 0:
        evidence_parts.append(
            "No due-date metadata available to assess deadline pressure."
        )
    else:
        evidence_parts.append(
            f"{due_date_meta} issue(s) have due-date metadata."
        )

    if dep_meta == 0:
        evidence_parts.append(
            "No dependency/blocking metadata available to assess cascading risk."
        )
    else:
        evidence_parts.append(
            f"{dep_meta} issue(s) have dependency metadata."
        )

    evidence_summary = " ".join(evidence_parts)

    prompt = f"""You are an engineering manager's assistant analyzing project delivery risk.

Based on deterministic analysis of GitHub issues, provide a concise executive summary.

Evidence:
{evidence_summary}

Please provide:
1. A brief interpretation of the project's delivery health based on the risk distribution.
2. If there are High or Medium risks, identify the most important risk factors and recommended next decisions.
3. Note any data limitations that prevent deeper analysis (e.g., missing due dates or dependency info).
4. A practical recommendation for engineering management.

Keep your response concise (2-3 short paragraphs). Strict constraints:
- DO NOT invent issue IDs, due dates, or dependency relationships.
- DO NOT claim verified project health or delivery on-track status if no due dates or dependency metadata are recognized ({'due dates' if due_date_meta == 0 else ''}{'/' if due_date_meta == 0 and dep_meta == 0 else ''}{'dependency relationships' if dep_meta == 0 else ''}).
- DO NOT reproduce the full Markdown report or issue-by-issue details.

Your response should be an evidence-grounded executive interpretation, not report generation.
"""

    return prompt


def run_with_agent(repo: str | None = None):
    """
    Run the pipeline through a Strands Agent so the model can add executive
    reasoning on top of the deterministic report.
    """
    from strands import Agent
    from strands.models.gemini import GeminiModel

    # Run the deterministic pipeline once and get analysis state
    report_md, analysis_state = _run_pipeline_with_state(repo)
    issues = analysis_state["issues"]
    project_summary = analysis_state["project_summary"]

    # Build compact structured summary for Gemini (no full Markdown report)
    compact = _build_compact_summary(issues, project_summary)

    gemini_api_key = get_credential("GEMINI_API_KEY", "GEMINI_API_KEY_SECRET_ARN")

    if not gemini_api_key:
        # Gemini not available - return deterministic results clearly
        _safe_print("\n--- Gemini Executive Summary ---\n")
        _safe_print(
            "Gemini API key not available; executive summary omitted. "
            "Using deterministic results below."
        )
        _safe_print("\n=== Project Risk Report ===\n")
        _safe_print(report_md)
        return

    model = GeminiModel(
        client_args={
            "api_key": gemini_api_key,
            "http_options": HttpOptions(timeout=30000),
        },
        model_id=os.getenv("GEMINI_MODEL_ID", "gemini-3.6-flash"),
        params={"temperature": 0.7, "max_output_tokens": 4096},
    )

    # Build the compact prompt - Gemini only gets aggregated evidence, not issue-by-issue details
    prompt = _gemini_prompt_for_compact_summary(compact)

    agent = Agent(
        model=model,
    )

    try:
        result = agent(prompt)
        # Combine deterministic report with Gemini summary
        _safe_print("\n=== Project Risk Report ===\n")
        _safe_print(report_md)
        _safe_print("\n--- Gemini Executive Summary ---\n")
        _safe_print(str(result))
    except httpx.TimeoutException as e:
        # Gemini request timed out - preserve deterministic report, report clearly
        _safe_print("\n--- Gemini Executive Summary ---\n")
        _safe_print(
            "Gemini summary unavailable (timeout): the Gemini API request "
            "did not complete within the configured deadline. "
            "Using deterministic results below."
        )
        _safe_print("\n=== Project Risk Report ===\n")
        _safe_print(report_md)
    except Exception as e:
        # Gemini failed - preserve deterministic report, clearly state summary unavailable
        exc_type = type(e).__name__
        exc_msg = str(e)[:200]

        _safe_print("\n--- Gemini Executive Summary ---\n")
        _safe_print(
            f"Gemini summary unavailable ({exc_type}): {exc_msg}. "
            "Using deterministic results below."
        )
        _safe_print("\n=== Project Risk Report ===\n")
        _safe_print(report_md)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", action="store_true", help="Run without the Strands agent")
    parser.add_argument("--webhook", action="store_true", help="Start the GitHub webhook listener")
    parser.add_argument("--portfolio", action="store_true", help="Analyze repositories listed in PROJECT_REPOS")
    parser.add_argument(
        "--repo",
        type=_validate_repo_format,
        help="Analyze this GitHub repository (owner/repository)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Webhook bind host")
    parser.add_argument("--port", type=int, default=8080, help="Webhook bind port")
    args = parser.parse_args()

    if args.webhook:
        from .webhook import run_webhook_server
        run_webhook_server(args.host, args.port)
    elif args.portfolio:
        report = run_portfolio()
        _safe_print(report)
        with open("portfolio_risk_report.md", "w", encoding="utf-8") as f:
            f.write(report)
    elif args.local:
        run_local(args.repo)
    else:
        run_with_agent(args.repo)
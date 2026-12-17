"""
GitHub Issues fetcher - pulls open issues with their body text
so we can later parse due dates and dependencies out of them.
"""
import re
import requests
from datetime import datetime, date

GITHUB_API = "https://api.github.com"


def fetch_open_issues(repo: str, token: str) -> list[dict]:
    """
    Fetch all open issues (not PRs) from a GitHub repo.
    Returns a list of dicts with number, title, body, and raw due date text.
    """
    url = f"{GITHUB_API}/repos/{repo}/issues"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
    }
    issues = []
    page = 1
    while True:
        params = {"state": "open", "per_page": 100, "page": page}

        try:
            response = requests.get(url, headers=headers, params=params, timeout=15)
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(
                f"Unable to fetch open issues from GitHub: {exc}"
            ) from exc

        if response.status_code == 429:
            reset_at = response.headers.get("X-RateLimit-Reset")
            reset_message = f" Rate limit resets at {reset_at}." if reset_at else ""
            raise RuntimeError(
                f"GitHub API rate limit reached while fetching open issues "
                f"(HTTP 429).{reset_message}"
            )

        if response.status_code == 403:
            details = response.text.strip()
            if len(details) > 300:
                details = f"{details[:297]}..."
            detail_message = f": {details}" if details else ""
            raise RuntimeError(
                "GitHub API denied access while fetching open issues "
                f"(HTTP 403){detail_message}. Check token permissions and repository access."
            )

        if response.status_code != 200:
            details = response.text.strip()
            if len(details) > 300:
                details = f"{details[:297]}..."
            detail_message = f": {details}" if details else ""
            raise RuntimeError(
                f"GitHub API returned HTTP {response.status_code} while "
                f"fetching open issues{detail_message}"
            )

        try:
            raw_issues = response.json()
        except ValueError as exc:
            raise RuntimeError(
                f"GitHub API returned invalid JSON while fetching open issues "
                f"(page {page})."
            ) from exc

        if not isinstance(raw_issues, list):
            raise RuntimeError(
                f"GitHub API returned an unexpected response while fetching "
                f"open issues (page {page})."
            )

        for item in raw_issues:
            # Skip pull requests - GitHub's issues endpoint includes PRs too
            if "pull_request" in item:
                continue

            body = item.get("body") or ""
            issues.append({
                "number": item["number"],
                "title": item["title"],
                "body": body,
                "url": item["html_url"],
            })

        if len(raw_issues) < 100:
            break
        page += 1

    return issues


def parse_due_date(body: str) -> date | None:
    """Extract a due date from issue body text like 'Due: 2026-09-12'.

    Preserved for backward compatibility. Returns a ``date`` or ``None``.
    """
    match = re.search(r"Due:\s*(\d{4}-\d{2}-\d{2})", body, re.IGNORECASE)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_deadline(body: str) -> dict:
    """Parse deadline information from issue body text.

    Returns a dict with:
        status: "valid" | "missing" | "invalid" | "ambiguous"
        due_date: "YYYY-MM-DD" or None
        deadline_dates: list of date strings
        deadline_warning: str or None
    """
    matches = re.findall(r"Due:\s*(\d{4}-\d{2}-\d{2})", body, re.IGNORECASE)

    if not matches:
        return {
            "status": "missing",
            "due_date": None,
            "deadline_dates": [],
            "deadline_warning": None,
        }

    valid_dates = []
    invalid_candidates = []
    for candidate in matches:
        try:
            datetime.strptime(candidate, "%Y-%m-%d").date()
            valid_dates.append(candidate)
        except ValueError:
            invalid_candidates.append(candidate)

    # Deduplicate valid dates while preserving first-seen order
    seen: set[str] = set()
    unique_valid: list[str] = []
    for d in valid_dates:
        if d not in seen:
            seen.add(d)
            unique_valid.append(d)

    if invalid_candidates:
        # Mixed valid and invalid, or all invalid: unresolved
        return {
            "status": "invalid",
            "due_date": None,
            "deadline_dates": [],
            "deadline_warning": (
                "Deadline contains invalid or ambiguous date candidates; "
                "cannot determine a single reliable due date."
            ),
        }

    if len(unique_valid) == 0:
        return {
            "status": "invalid",
            "due_date": None,
            "deadline_dates": [],
            "deadline_warning": "No valid calendar dates found.",
        }

    if len(unique_valid) > 1:
        return {
            "status": "ambiguous",
            "due_date": None,
            "deadline_dates": unique_valid,
            "deadline_warning": (
                f"Multiple deadline candidates found: {', '.join(unique_valid)}. "
                "Cannot select a single date automatically."
            ),
        }

    # Exactly one valid date
    return {
        "status": "valid",
        "due_date": unique_valid[0],
        "deadline_dates": unique_valid,
        "deadline_warning": None,
    }


def parse_dependencies(body: str) -> dict:
    """Extract unique blocking and blocked-by issue references."""
    blocks_pattern = r"(?:blocks\s+#|blocks\s+issue\s+|blocking\s+#)(\d+)"
    blocked_by_pattern = (
        r"(?:blocked\s+by|blocked-by|depends\s+on|depends-on)\s+#(\d+)"
    )

    blocks = list(dict.fromkeys(
        int(number) for number in re.findall(blocks_pattern, body, re.IGNORECASE)
    ))
    blocked_by = list(dict.fromkeys(
        int(number)
        for number in re.findall(blocked_by_pattern, body, re.IGNORECASE)
    ))
    return {"blocks": blocks, "blocked_by": blocked_by}


def enrich_issues(issues: list[dict], reference_date: date | None = None) -> list[dict]:
    """Attach parsed due_date, deadline metadata, and dependency info to each issue dict.

    All issues in one analysis run share the same ``reference_date`` so that
    deadline calculations are consistent within the run.
    """
    today = reference_date or date.today()
    for issue in issues:
        deadline_info = parse_deadline(issue["body"])
        deps = parse_dependencies(issue["body"])

        issue["due_date"] = deadline_info["due_date"]
        issue["deadline_status"] = deadline_info["status"]
        issue["deadline_dates"] = deadline_info["deadline_dates"]
        issue["deadline_warning"] = deadline_info["deadline_warning"]
        issue["blocks"] = deps["blocks"]
        issue["blocked_by"] = deps["blocked_by"]

        status = deadline_info["status"]
        if status == "valid":
            due = datetime.strptime(deadline_info["due_date"], "%Y-%m-%d").date()
            days_overdue = (today - due).days
            issue["is_overdue"] = days_overdue > 0
            issue["days_overdue"] = max(days_overdue, 0)
            issue["days_until_due"] = max(-days_overdue, 0)
        else:
            issue["is_overdue"] = False
            issue["days_overdue"] = 0
            issue["days_until_due"] = None

    return issues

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


def parse_due_date(body: str) -> re.Match | None:
    """Return the legacy regex match for ``Due: YYYY-MM-DD`` syntax.

    This compatibility parser intentionally does not validate calendar dates or
    select among multiple candidates. Deadline quality and calculations use
    :func:`parse_deadline_data` instead.
    """
    if not isinstance(body, str):
        return None
    return re.search(r"Due:\s*(\d{4}-\d{2}-\d{2})", body, re.IGNORECASE)


def parse_deadline_data(body: str) -> dict:
    """Parse issue deadline candidates without silently selecting an ambiguous date."""
    if not isinstance(body, str):
        body = ""

    candidates = [
        match.group(1).strip()
        for match in re.finditer(r"(?im)\bDue:\s*([^\r\n]+)", body)
    ]
    if not candidates:
        return {
            "status": "missing",
            "due_date": None,
            "deadline_dates": [],
            "deadline_warning": None,
        }

    valid_dates = []
    invalid_candidates = []
    for candidate in candidates:
        candidate_text = candidate.rstrip(" \t.,;")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate_text):
            invalid_candidates.append(candidate_text)
            continue
        try:
            parsed = datetime.strptime(candidate_text, "%Y-%m-%d").date()
        except ValueError:
            invalid_candidates.append(candidate_text)
        else:
            valid_dates.append(parsed.isoformat())

    valid_dates = list(dict.fromkeys(valid_dates))
    if invalid_candidates:
        status = "invalid" if not valid_dates else "ambiguous"
        warning = (
            "Deadline is unresolved because invalid candidate(s) are present"
            + (": " + ", ".join(invalid_candidates) + "." if invalid_candidates else "")
            + (" Valid candidate(s): " + ", ".join(valid_dates) + "." if valid_dates else "")
        )
        return {
            "status": status,
            "due_date": None,
            "deadline_dates": valid_dates,
            "deadline_warning": warning,
        }
    if len(valid_dates) == 0:
        return {
            "status": "invalid",
            "due_date": None,
            "deadline_dates": [],
            "deadline_warning": "Deadline contains no valid calendar date.",
        }
    if len(valid_dates) > 1:
        return {
            "status": "ambiguous",
            "due_date": None,
            "deadline_dates": valid_dates,
            "deadline_warning": (
                "Multiple distinct deadline candidates were found: "
                + ", ".join(valid_dates)
                + "."
            ),
        }
    return {
        "status": "valid",
        "due_date": valid_dates[0],
        "deadline_dates": valid_dates,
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


def enrich_issues(
    issues: list[dict],
    reference_date: date | None = None,
) -> list[dict]:
    """Attach parsed due_date and dependency info to each issue dict."""
    today = reference_date or date.today()
    if isinstance(today, datetime):
        today = today.date()
    for issue in issues:
        deadline = parse_deadline_data(issue.get("body") or "")
        deps = parse_dependencies(issue.get("body") or "")

        issue["due_date"] = deadline["due_date"]
        issue["deadline_status"] = deadline["status"]
        issue["deadline_dates"] = deadline["deadline_dates"]
        issue["deadline_warning"] = deadline["deadline_warning"]
        issue["blocks"] = deps["blocks"]
        issue["blocked_by"] = deps["blocked_by"]

        due = None
        if deadline["status"] == "valid":
            due = datetime.strptime(deadline["due_date"], "%Y-%m-%d").date()

        if due is not None:
            delta = (due - today).days
            if delta < 0:
                issue["is_overdue"] = True
                issue["days_overdue"] = -delta
                issue["days_until_due"] = None
            elif delta == 0:
                issue["is_overdue"] = False
                issue["days_overdue"] = 0
                issue["days_until_due"] = 0
            else:
                issue["is_overdue"] = False
                issue["days_overdue"] = 0
                issue["days_until_due"] = delta
        else:
            issue["is_overdue"] = False
            issue["days_overdue"] = 0
            issue["days_until_due"] = None

    return issues

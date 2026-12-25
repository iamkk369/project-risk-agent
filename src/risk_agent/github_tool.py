"""
GitHub Issues fetcher - pulls open issues with their body text
so we can later parse due dates and dependencies out of them.
"""
import re
import os
import time
from email.utils import parsedate_to_datetime
import requests
from datetime import datetime, date, timezone

GITHUB_API = "https://api.github.com"

# Retry configuration constants
MAX_RETRIES = 3
BACKOFF_BASE = 1.0  # seconds, exponential backoff multiplier base
MAX_SERVER_WAIT = 60  # seconds, maximum server-directed wait before failing


def max_issues_from_env() -> int | None:
    """Fetch the MAX_ISSUES environment variable with validation.

    Returns:
        int | None: The configured limit if valid, or None if unset.

    Raises:
        ValueError: If MAX_ISSUES is empty, zero, negative, or invalid.
    """
    value = os.environ.get("MAX_ISSUES")
    if value is None:
        return None
    if value == "":
        raise ValueError(
            "MAX_ISSUES environment variable must be a positive integer or unset, got: ''"
        )
    try:
        int_val = int(value)
    except (ValueError, TypeError):
        raise ValueError(
            f"MAX_ISSUES environment variable must be a positive integer or unset, "
            f"got: {value!r}"
        )
    if int_val <= 0:
        raise ValueError(
            f"MAX_ISSUES environment variable must be a positive integer, got: {int_val}"
        )
    return int_val


def _is_rate_limited_403(response) -> bool:
    remaining = response.headers.get("X-RateLimit-Remaining")
    if remaining is not None:
        try:
            if int(remaining) == 0:
                return True
        except (ValueError, TypeError):
            pass
    try:
        body = (response.text or "").lower()
    except Exception:
        body = ""
    rate_limit_indicators = ("rate limit", "rate_limit", "abuse", "secondary")
    return any(indicator in body for indicator in rate_limit_indicators)


def _parse_retry_after(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        pass
    try:
        retry_dt = parsedate_to_datetime(value)
        if retry_dt.tzinfo is None:
            return None
        retry_dt = retry_dt.astimezone(timezone.utc)
        now_dt = datetime.now(timezone.utc)
        delta = int((retry_dt - now_dt).total_seconds())
        return max(delta, 0)
    except Exception:
        return None


def _parse_reset_timestamp(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _compute_server_wait(response) -> int | None:
    retry_after = response.headers.get("Retry-After")
    wait = _parse_retry_after(retry_after)
    if wait is not None:
        return wait
    reset_at = _parse_reset_timestamp(response.headers.get("X-RateLimit-Reset"))
    if reset_at is not None:
        now = int(time.time())
        wait = reset_at - now
        return max(wait, 1)
    return None


def _github_get_with_retry(url: str, headers: dict, params: dict, timeout: int = 15):
    last_exc = None

    for attempt in range(MAX_RETRIES):
        try:
            response = requests.get(url, headers=headers, params=params, timeout=timeout)
        except requests.exceptions.RequestException as exc:
            last_exc = exc
            if attempt < MAX_RETRIES - 1:
                delay = BACKOFF_BASE * (2 ** attempt)
                time.sleep(delay)
                continue
            raise RuntimeError(
                f"Unable to fetch open issues from GitHub: {exc}"
            ) from exc

        if response.status_code == 200:
            return response

        if response.status_code == 429:
            server_wait = _compute_server_wait(response)
            reset_at = response.headers.get("X-RateLimit-Reset")
            reset_message = f" Rate limit resets at {reset_at}." if reset_at else ""

            if server_wait is not None:
                if server_wait > MAX_SERVER_WAIT:
                    raise RuntimeError(
                        f"GitHub API rate limit reached while fetching open issues "
                        f"(HTTP 429). Server-directed wait of {server_wait}s exceeds "
                        f"maximum allowed wait of {MAX_SERVER_WAIT}s.{reset_message}"
                    )
                if attempt < MAX_RETRIES - 1:
                    time.sleep(min(server_wait, MAX_SERVER_WAIT))
                    continue
            elif attempt < MAX_RETRIES - 1:
                # No usable server-directed wait; fall back to exponential backoff
                delay = BACKOFF_BASE * (2 ** attempt)
                time.sleep(delay)
                continue

            raise RuntimeError(
                f"GitHub API rate limit reached while fetching open issues "
                f"(HTTP 429).{reset_message}"
            )

        if response.status_code == 403:
            if _is_rate_limited_403(response):
                server_wait = _compute_server_wait(response)
                reset_at = response.headers.get("X-RateLimit-Reset")
                reset_message = f" Rate limit resets at {reset_at}." if reset_at else ""

                if server_wait is not None:
                    if server_wait > MAX_SERVER_WAIT:
                        raise RuntimeError(
                            f"GitHub API denied access while fetching open issues "
                            f"(HTTP 403). Server-directed wait of {server_wait}s exceeds "
                            f"maximum allowed wait of {MAX_SERVER_WAIT}s.{reset_message}"
                        )
                    if attempt < MAX_RETRIES - 1:
                        time.sleep(min(server_wait, MAX_SERVER_WAIT))
                        continue
                elif attempt < MAX_RETRIES - 1:
                    # No usable server-directed wait; fall back to exponential backoff
                    delay = BACKOFF_BASE * (2 ** attempt)
                    time.sleep(delay)
                    continue

                details = response.text.strip()
                if len(details) > 300:
                    details = f"{details[:297]}..."
                detail_message = f": {details}" if details else ""
                raise RuntimeError(
                    f"GitHub API denied access while fetching open issues "
                    f"(HTTP 403){detail_message}. Check token permissions and "
                    f"repository access.{reset_message}"
                )

            details = response.text.strip()
            if len(details) > 300:
                details = f"{details[:297]}..."
            detail_message = f": {details}" if details else ""
            raise RuntimeError(
                f"GitHub API denied access while fetching open issues "
                f"(HTTP 403){detail_message}. Check token permissions and "
                f"repository access."
            )

        if 500 <= response.status_code < 600:
            if attempt < MAX_RETRIES - 1:
                delay = BACKOFF_BASE * (2 ** attempt)
                time.sleep(delay)
                continue
            details = response.text.strip()
            if len(details) > 300:
                details = f"{details[:297]}..."
            detail_message = f": {details}" if details else ""
            raise RuntimeError(
                f"GitHub API returned HTTP {response.status_code} while "
                f"fetching open issues{detail_message}"
            )

        details = response.text.strip()
        if len(details) > 300:
            details = f"{details[:297]}..."
        detail_message = f": {details}" if details else ""
        raise RuntimeError(
            f"GitHub API returned HTTP {response.status_code} while "
            f"fetching open issues{detail_message}"
        )

    if last_exc:
        raise RuntimeError(
            f"Unable to fetch open issues from GitHub: {last_exc}"
        ) from last_exc
    raise RuntimeError("Unable to fetch open issues from GitHub after retries exhausted")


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

        response = _github_get_with_retry(url, headers, params)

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

def fetch_open_issues_with_limit(repo: str, token: str) -> tuple[list[dict], dict]:
    """Fetch open issues (not PRs) from a GitHub repo with a configured limit.

    Returns a tuple of (issues, metadata) where metadata is a dict with
    pagination and exclusion information.

    If MAX_ISSUES is not set, behaves like fetch_open_issues (unlimited).
    Otherwise uses MAX_ISSUES as the configured limit.

    Returns:
        tuple[list[dict], dict]: A tuple of (issues, metadata) where metadata contains:
            - returned_count: Number of issues returned
            - configured_limit: The MAX_ISSUES limit (None if unlimited)
            - pr_excluded: Number of pull requests excluded
            - has_next_page: Whether more pages are available
            - has_unprocessed_items_in_current_page: Whether there are non-PR items
              remaining in the last fetched page after hitting the limit
            - page_number: The page number that was fetched
            - partial: Whether the results are partial (limit reached with potential
              more items available)
    """
    max_issues = max_issues_from_env()

    url = f"{GITHUB_API}/repos/{repo}/issues"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
    }

    if max_issues is None:
        # Unlimited mode - just fetch all issues like fetch_open_issues
        issues = []
        pr_excluded_count = 0
        page = 1
        while True:
            params = {"state": "open", "per_page": 100, "page": page}

            response = _github_get_with_retry(url, headers, params)

            try:
                raw_issues = response.json()
            except ValueError as exc:
                raise RuntimeError(
                    f"GitHub API returned invalid JSON while fetching open issues "
                    f"(page {page})."
                ) from exc

            if not isinstance(raw_issues, list):
                raise RuntimeError(
                    f"GitHub API returned an unexpected response while fetching open issues "
                    f"(page {page}): expected list, got {type(raw_issues).__name__}"
                )

            # Parse Link header for next page
            link_header = response.headers.get("Link", "")
            has_next = False
            if link_header and 'rel="next"' in link_header:
                has_next = True

            for raw_issue in raw_issues:
                # Exclude pull requests - PRs have a 'pull_request' key
                if isinstance(raw_issue, dict) and raw_issue.get("pull_request"):
                    pr_excluded_count += 1
                    continue
                issue = {
                    "number": raw_issue["number"],
                    "title": raw_issue.get("title", ""),
                    "body": raw_issue.get("body") or "",
                    "url": raw_issue["html_url"],
                }
                issues.append(issue)

            if not has_next:
                break

            page += 1

        return issues, {
            "returned_count": len(issues),
            "configured_limit": None,
            "pr_excluded": pr_excluded_count,
            "has_next_page": False,
            "has_unprocessed_items_in_current_page": False,
            "page_number": page,
            "partial": False,
        }

    # Limited mode - use internal function
    return _fetch_issues_with_limit(repo, token, max_issues)
def _fetch_issues_with_limit(repo: str, token: str, max_issues: int) -> tuple[list[dict], dict]:
    """Internal function to fetch issues with a limit.

    Returns a tuple of (issues, metadata) where metadata contains
    pagination and exclusion information.

    The implementation:
    - Excludes pull requests before counting issues
    - When MAX_ISSUES is reached, inspects remaining items in the already-fetched
      page locally
    - Correctly detects unprocessed non-PR issues in the current page: only sets
      has_unprocessed_items_in_current_page True if at least one remaining item
      (after the MAX_ISSUES-th valid issue) is a valid non-PR issue.
    - Counts excluded PRs across fetched pages
    - Records has_next_page from the actual current page response where the limit
      is reached (not only page == 1).
    - Never makes another API request after reaching the limit
    - Implements the partial formula: limit_reached and (has_next_page or
      has_unprocessed_items_in_current_page)
    """
    url = f"{GITHUB_API}/repos/{repo}/issues"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
    }
    issues = []
    page = 1
    pr_excluded_count = 0
    has_next_page = True  # will be set from first response
    issues_collected = 0

    while True:
        params = {"state": "open", "per_page": 100, "page": page}

        response = _github_get_with_retry(url, headers, params)

        try:
            raw_issues = response.json()
        except ValueError as exc:
            raise RuntimeError(
                f"GitHub API returned invalid JSON while fetching open issues "
                f"(page {page})."
            ) from exc

        if not isinstance(raw_issues, list):
            raise RuntimeError(
                f"GitHub API returned an unexpected response while fetching open issues "
                f"(page {page}): expected list, got {type(raw_issues).__name__}"
            )

        # Parse Link header for next page
        link_header = response.headers.get("Link", "")
        has_next = False
        if link_header and 'rel="next"' in link_header:
            has_next = True
        has_next_page = has_next

        limit_reached = False
        has_unprocessed_items_in_current_page = False

        for raw_issue in raw_issues:
            # Exclude pull requests - PRs have a 'pull_request' key
            if isinstance(raw_issue, dict) and raw_issue.get("pull_request"):
                pr_excluded_count += 1
                continue

            # Check if we've already collected max_issues issues
            if issues_collected >= max_issues:
                # We've reached the limit; this and subsequent non-PR issues are
                # "remaining" in the current page
                has_unprocessed_items_in_current_page = True
                continue  # Don't add to issues

            # Process the issue (we haven't reached the limit yet)
            issue = {
                "number": raw_issue["number"],
                "title": raw_issue.get("title", ""),
                "body": raw_issue.get("body") or "",
                "url": raw_issue["html_url"],
            }
            issues.append(issue)
            issues_collected += 1

        if issues_collected >= max_issues and not has_unprocessed_items_in_current_page:
            # Limit was reached exactly at the end of available issues in the page
            # or the page has no remaining non-PR issues after the limit
            pass  # has_unprocessed_items_in_current_page stays False

        if issues_collected >= max_issues:
            limit_reached = True
            # We've reached the limit; don't fetch another page
            break

        # Check if there's a next page
        if not has_next:
            break

        page += 1

    # Compute metadata
    configured_limit = max_issues
    returned_count = len(issues)
    partial = limit_reached and (has_next_page or has_unprocessed_items_in_current_page)

    metadata = {
        "returned_count": returned_count,
        "configured_limit": configured_limit,
        "pr_excluded": pr_excluded_count,
        "has_next_page": has_next_page,
        "has_unprocessed_items_in_current_page": has_unprocessed_items_in_current_page,
        "page_number": page,
        "partial": partial,
        "limit_reached": limit_reached,
    }

    return issues, metadata

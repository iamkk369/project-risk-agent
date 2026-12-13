"""Local historical snapshots and risk-trajectory analysis.

The history layer is intentionally provider-neutral: it can later be backed by
S3 or another durable store without changing the risk engine.
"""
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

RISK_RANK = {"Unassessed": -1, "Low": 0, "Medium": 1, "High": 2}

# Shared lock protecting history read-modify-write transactions. Using a
# reentrant lock so that callers (e.g. run_pipeline) can safely invoke
# load_latest_history and save_snapshot without risking self-deadlock.
_HISTORY_LOCK = RLock()


def _snapshot(issues: list[dict], project_summary: dict, repository: str | None = None) -> dict:
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "repository": repository,
        "project": {
            "posture": project_summary["posture"],
            "risk_count": project_summary["risk_count"],
            "affected_issue_count": project_summary["affected_issue_count"],
            "bottleneck_issue": project_summary["bottleneck_issue"],
            "unassessed_count": project_summary.get("unassessed_count", 0),
        },
        "issues": {
            str(issue["number"]): {
                "title": issue["title"],
                "risk_level": issue["risk_level"],
                "downstream_count": issue.get("downstream_count", 0),
                "critical_chain_length": issue.get("critical_chain_length", 0),
            }
            for issue in issues
        },
    }


def load_latest_history(
    path: str | Path, repository: str | None = None
) -> dict | None:
    """Return the latest snapshot, optionally filtered by repository identity.

    When ``repository`` is provided, only snapshots created for that repository
    are considered. Snapshots from other repositories, and legacy snapshots
    without repository identity, are never matched: the caller receives ``None``
    and starts a first-analysis trajectory instead of comparing across
    repositories. When ``repository`` is omitted, the latest snapshot overall is
    returned for backward compatibility.

    The entire read is guarded by ``_HISTORY_LOCK`` so a concurrent
    :func:`save_snapshot` cannot expose a torn or partially replaced file.
    """
    history_path = Path(path)
    with _HISTORY_LOCK:
        if not history_path.exists():
            return None
        try:
            data = json.loads(history_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        snapshots = data.get("snapshots", [])
        if repository is not None:
            snapshots = [s for s in snapshots if s.get("repository") == repository]
    return snapshots[-1] if snapshots else None


def compare_history(previous: dict | None, issues: list[dict], project_summary: dict) -> dict:
    """Compare current risk state with the previous successful snapshot."""
    current = _snapshot(issues, project_summary)
    if previous is None:
        return {
            "baseline": True,
            "previous_timestamp": None,
            "project_change": "Baseline — no previous analysis available.",
            "new_risks": [],
            "escalating": [],
            "deescalating": [],
            "persistent": [],
            "resolved": [],
            "current_snapshot": current,
        }

    old_issues = previous.get("issues", {})
    current_issues = current["issues"]
    new_risks, escalating, deescalating, persistent, resolved = [], [], [], [], []

    for number, current_issue in current_issues.items():
        old_issue = old_issues.get(number)
        current_rank = RISK_RANK[current_issue["risk_level"]]
        if old_issue is None:
            if current_rank > 0:
                new_risks.append(number)
            continue
        old_rank = RISK_RANK.get(old_issue.get("risk_level", "Low"), 0)
        if current_rank > old_rank:
            escalating.append(number)
        elif current_rank < old_rank:
            deescalating.append(number)
        elif current_rank > 0:
            persistent.append(number)

    for number, old_issue in old_issues.items():
        if number not in current_issues and RISK_RANK.get(old_issue.get("risk_level", "Low"), 0) > 0:
            resolved.append(number)

    old_posture = previous.get("project", {}).get("posture")
    new_posture = current["project"]["posture"]
    project_change = f"{old_posture} → {new_posture}" if old_posture != new_posture else f"Unchanged: {new_posture}"

    return {
        "baseline": False,
        "previous_timestamp": previous.get("timestamp"),
        "project_change": project_change,
        "new_risks": sorted(new_risks, key=int),
        "escalating": sorted(escalating, key=int),
        "deescalating": sorted(deescalating, key=int),
        "persistent": sorted(persistent, key=int),
        "resolved": sorted(resolved, key=int),
        "current_snapshot": current,
    }


def save_snapshot(
    path: str | Path,
    snapshot: dict,
    max_snapshots: int = 30,
    *,
    repository: str | None = None,
) -> None:
    """Append a successful snapshot and retain a bounded local history.

    When ``repository`` is provided, it is stamped onto the snapshot so that
    later calls to :func:`load_latest_history` can filter history per
    repository and never compare snapshots from different repositories.

    The complete read-modify-write transaction is guarded by ``_HISTORY_LOCK``
    so concurrent calls cannot overwrite each other's snapshots. The updated
    history is written to a temporary file in the same directory and then
    atomically replaced via :func:`os.replace`, so readers never observe a
    torn or partially written file.
    """
    history_path = Path(path)
    with _HISTORY_LOCK:
        try:
            history_path.parent.mkdir(parents=True, exist_ok=True)
            data = (
                json.loads(history_path.read_text(encoding="utf-8"))
                if history_path.exists()
                else {}
            )
        except (OSError, json.JSONDecodeError):
            data = {}
        if repository is not None:
            snapshot["repository"] = repository
        snapshots = data.get("snapshots", [])
        snapshots.append(snapshot)
        data["snapshots"] = snapshots[-max_snapshots:]

        serialized = json.dumps(data, indent=2)

        # Write to a temporary file in the same directory (same volume) so the
        # replacement is atomic and the existing file is never truncated before
        # a successful write.
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(history_path.parent),
                prefix=history_path.name + ".",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp.write(serialized)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp_path = tmp.name
            os.replace(tmp_path, history_path)
        except Exception:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise

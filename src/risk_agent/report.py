"""
Formats analyzed issues into a readable, prioritized Markdown report.
"""
from datetime import date
from .risk_engine import summarize_project_risk


def _trajectory_section(trajectory: dict, issues: list[dict]) -> list[str]:
    if trajectory["baseline"]:
        return ["## Risk Trajectory\n", "- **Status:** Baseline — this is the first recorded analysis.\n"]
    lookup = {str(i["number"]): i for i in issues}
    lines = ["## Risk Trajectory\n", f"- **Project change:** {trajectory["project_change"]}"]
    lines.append(f"- **New risks:** {len(trajectory["new_risks"])}")
    lines.append(f"- **Escalating:** {len(trajectory["escalating"])}")
    lines.append(f"- **De-escalating:** {len(trajectory["deescalating"])}")
    lines.append(f"- **Persistent risks:** {len(trajectory["persistent"])}")
    lines.append(f"- **Resolved risks:** {len(trajectory["resolved"])}")
    groups = [("Escalating", trajectory["escalating"]), ("New", trajectory["new_risks"]), ("Resolved", trajectory["resolved"])]
    for label, numbers in groups:
        if numbers:
            rendered = [f"#{n} — {lookup[n]["title"]}" for n in numbers if n in lookup]
            if label == "Resolved":
                rendered = [f"#{n}" for n in numbers]
            lines.append(f"- **{label}:** {", ".join(rendered)}")
    lines.append("")
    return lines

RISK_EMOJI = {
    "High": "🔴",
    "Medium": "🟡",
    "Low": "🟢",
    "Unassessed": "⚪",
}

DEADLINE_STATUS_EMOJI = {
    "valid": "✅",
    "missing": "❓",
    "invalid": "⚠️",
    "ambiguous": "🔀",
}


def _deadline_line(issue: dict) -> str:
    """Render the Due line with deadline quality information."""
    status = issue.get("deadline_status", "missing")
    due_date = issue.get("due_date")

    # If a due_date is present but deadline_status wasn't set (older format),
    # treat it as valid for display purposes.
    if due_date:
        return f"- **Due:** {due_date} {DEADLINE_STATUS_EMOJI['valid']}"
    if status == "missing":
        return f"- **Due:** no due date {DEADLINE_STATUS_EMOJI['missing']}"
    if status == "invalid":
        dates = ", ".join(issue.get("deadline_dates", [])) or "none"
        return (
            f"- **Due:** invalid date {DEADLINE_STATUS_EMOJI['invalid']} "
            f"(candidates: {dates})"
        )
    if status == "ambiguous":
        dates = ", ".join(issue.get("deadline_dates", []))
        return (
            f"- **Due:** ambiguous {DEADLINE_STATUS_EMOJI['ambiguous']} "
            f"(candidates: {dates})"
        )
    return f"- **Due:** no due date {DEADLINE_STATUS_EMOJI['missing']}"


def generate_report(
    issues: list[dict], repo: str, trajectory: dict | None = None, fetch_metadata: dict | None = None
) -> str:
    high = [i for i in issues if i["risk_level"] == "High"]
    medium = [i for i in issues if i["risk_level"] == "Medium"]
    low = [i for i in issues if i["risk_level"] == "Low"]
    unassessed = [i for i in issues if i["risk_level"] == "Unassessed"]

    lines = []
    lines.append(f"# Project Risk Report — {repo}")
    lines.append(f"**Date:** {date.today().isoformat()}\n")
    summary = summarize_project_risk(issues)
    lines.append(
        f"🔴 {len(high)} High Risk &nbsp;&nbsp; 🟡 {len(medium)} Medium Risk "
        f"&nbsp;&nbsp; 🟢 {len(low)} On Track &nbsp;&nbsp; ⚪ {len(unassessed)} Unassessed\n"
    )
    lines.append("## Project Health\n")
    lines.append(f"- **Posture:** {summary['posture']}")
    lines.append(f"- **Risk-bearing issues:** {summary['risk_count']} of {summary['total_issues']}")
    lines.append(f"- **Downstream issues exposed by risk:** {summary['affected_issue_count']}")
    if summary.get("unassessed_count", 0) > 0:
        lines.append(
            f"- **Unassessed issues:** {summary['unassessed_count']} "
            "(insufficient evidence for classification)"
        )
    if summary["bottleneck_issue"] is not None:
        lines.append(
            f"- **Primary bottleneck:** #{summary['bottleneck_issue']} — "
            f"{summary['bottleneck_title']} "
            f"({summary['bottleneck_downstream_count']} downstream, "
            f"chain depth {summary['bottleneck_chain_length']})"
        )

    # Partial analysis warning - rendered only when results are truncated
    if fetch_metadata is not None and fetch_metadata.get("partial") is True:
        returned_count = fetch_metadata.get("returned_count", 0)
        configured_limit = fetch_metadata.get("configured_limit")
        has_unprocessed = fetch_metadata.get("has_unprocessed_items_in_current_page", False)
        has_next_page = fetch_metadata.get("has_next_page", False)

        lines.append("")
        lines.append("## ⚠️ Partial Analysis")

        if configured_limit is not None:
            lines.append(f"- **Configured issue limit:** {configured_limit}")
        lines.append(f"- **Issues analyzed:** {returned_count}")

        details = []
        if has_unprocessed:
            details.append("additional issues remain unprocessed in the current page")
        if has_next_page:
            details.append("additional pages of results exist")
        if details:
            lines.append("- " + "; ".join(details) + ".")
        lines.append("- Risk findings may not represent the complete repository.")
        lines.append("")

    focus = summary.get("recommended_focus_issue")
    if focus is not None:
        focus_issue = next((i for i in issues if i["number"] == focus), None)
        if focus_issue:
            lines.append("## Decision Focus\n")
            lines.append(f"- **First priority:** #{focus_issue['number']} — {focus_issue['title']}")
            lines.append(f"- **Urgency:** {focus_issue.get('urgency', 'Unknown')}")
            lines.append(f"- **Impact:** {focus_issue.get('impact_summary', 'Not available')}")
            lines.append(f"- **Why first:** {summary.get('recommended_focus_reason', '')}")
            lines.append(f"- **Decision:** {focus_issue.get('decision', focus_issue.get('recommended_action', ''))}\n")
    if trajectory is not None:
        lines.extend(_trajectory_section(trajectory, issues))
    lines.append("\n---\n")

    for group, label in [(high, "HIGH RISK"), (medium, "MEDIUM RISK")]:
        if not group:
            continue
        lines.append(f"## {RISK_EMOJI[group[0]['risk_level']]} {label}\n")
        for issue in group:
            lines.append(f"### #{issue['number']} — {issue['title']}")
            lines.append(_deadline_line(issue))
            lines.append(f"- **Downstream impact:** {issue.get('downstream_count', 0)} issue(s)")
            if issue.get("critical_chain_length", 1) > 1:
                lines.append(f"- **Dependency chain depth:** {issue['critical_chain_length']} level(s)")
            lines.append(f"- **Why it matters:** {issue['risk_reason']}")
            lines.append(f"- **Potential consequence:** {issue.get('potential_consequence', 'Not available')}")
            lines.append(f"- **Decision priority:** {issue.get('decision_priority', '—')}")
            lines.append(f"- **Recommended action:** {issue.get('decision', issue['recommended_action'])}")
            lines.append(f"- [View issue]({issue['url']})\n")
        lines.append("---\n")

    if low:
        lines.append(f"## 🟢 ON TRACK\n")
        lines.append(f"{len(low)} issue(s) currently show no significant delivery risk:\n")
        for issue in low:
            lines.append(f"- #{issue['number']} {issue['title']}")
            lines.append(_deadline_line(issue))
        lines.append("\n")

    if unassessed:
        lines.append(f"## ⚪ UNASSESSED\n")
        lines.append(
            f"{len(unassessed)} issue(s) have insufficient evidence for a risk classification.\n"
        )
        for issue in unassessed:
            lines.append(f"- #{issue['number']} {issue['title']}")
            lines.append(_deadline_line(issue))
            lines.append(f"- **Why:** {issue.get('risk_reason', 'No evidence available.')}")
            lines.append(f"- **Action:** {issue.get('recommended_action', 'Gather more information.')}\n")
        lines.append("\n")

    return "\n".join(lines)

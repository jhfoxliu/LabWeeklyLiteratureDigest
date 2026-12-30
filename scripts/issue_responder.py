"""Deterministic human paper feedback. No model clients or review-state writes."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

if __package__:
    from .paper_identity import normalize_doi, numeric_pmid, paper_key
else:
    from paper_identity import normalize_doi, numeric_pmid, paper_key


HELP = """Use the numbered papers in **this report**. One command per line, optional leading slash.

`approve #1` · `reject #2 -- optional reason` · `defer #3` · `clear #1`
`status` · `status #1` · `help`

A new decision replaces your current one for that paper. History is retained.
Only approvals and rejections appear in the manual export. No model is called."""
LABELS = {"approve": "positive", "reject": "negative", "defer": "deferred", "clear": "cleared"}
COMMAND_START = re.compile(r"/?(approve|reject|defer|clear|status|help)\b", re.I | re.ASCII)
COMMAND = re.compile(r"/?(approve|reject|defer|clear|status|help)(?:[ \t]+#([1-9][0-9]{0,4}))?"
                     r"(?:[ \t]+--[ \t]+(.{1,500}))?", re.I | re.ASCII)
REPORTS = {
    "triage-digest": ("triage", r"\[Triage Digest\] LabWeeklyLiteratureDigest Wet-Lab Tech Radar \(([0-9]{4}-W[0-9]{2}_[0-9]{8})\)"),
    "weekly-digest": ("digests", r"\[LabWeeklyLiteratureDigest\] Literature Report \(([a-zA-Z0-9_-]{1,128})\)"),
}


class Refused(ValueError):
    """Safe, fixed text for an actionable command error."""


def parse(body):
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines or not COMMAND_START.match(lines[0]):
        return []
    if len(lines) > 50:
        raise Refused("At most 50 commands per comment.")
    commands = []
    for line in lines:
        match = COMMAND.fullmatch(line)
        if not match:
            raise Refused("Invalid command. Use `help` for the exact syntax.")
        verb, number, reason = match.groups()
        verb = verb.lower()
        if verb in LABELS:
            if not number:
                raise Refused("A paper number is required, for example `approve #1`.")
        elif len(lines) != 1 or reason or (verb == "help" and number):
            raise Refused("Use `help` or `status [#N]` in a separate comment.")
        commands.append((verb, int(number or 0), (reason or "").strip()))
    return commands


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def body_hash(body):
    return hashlib.sha256(body.replace("\r\n", "\n").strip().encode()).hexdigest()


def report_index(folder, body):
    """Use the rendered order, including stable ties. Ignore a truncated last entry."""
    markdown = (folder / "digest.md").read_text(encoding="utf-8")
    published = body.replace("\r\n", "\n").strip()
    visible = markdown.strip()
    if folder.parent.name == "digests" and len(markdown) > 60000:
        visible = markdown[:60000]
    suffix = published[len(visible):].strip()
    if not published.startswith(visible) or (suffix and not suffix.startswith("---\n")):
        raise Refused("Issue text differs from the archived report.")
    pitches = read_json(folder / "01_pitches.json")
    verdicts = read_json(folder / "04_verdict.json")
    by_id = {item["pitchId"]: item for item in pitches}
    scores = {item["pitchId"]: item for item in verdicts}
    headers = list(re.finditer(r"^## ([0-9]+)\. \[([A-Z_ ]+)\] (.+)$", markdown, re.M))
    if not (len(pitches) == len(by_id) == len(scores) == len(verdicts) == len(headers)):
        raise Refused("Ambiguous report numbering.")
    papers = []
    for n, header in enumerate(headers, 1):
        end = headers[n].start() if n < len(headers) else len(markdown)
        section = markdown[header.end():end]
        match = re.match(r"\n- \*\*(?:Pitch ID|ID)\*\*: `([^`\n]+)` .*?\n- \*\*(?:Source|Link)\*\*: ([^\n]+)", section)
        if not match or int(header[1]) != n:
            raise Refused("Unrecognized report format.")
        pid = match[1]
        pitch = by_id.pop(pid, None)
        verdict = scores.get(pid)
        if not pitch or not verdict or header[3] != pitch["title"]:
            raise Refused("Paper identity mismatch.")
        src = pitch["sourceApiRef"]
        doi, pmid = normalize_doi(src.get("doi")), numeric_pmid(src.get("pmid"))
        url = src.get("url") or ("https://doi.org/" + src["doi"] if doi else "N/A")
        if match[2] != url or header[2].replace(" ", "_") != verdict["decision"].upper():
            raise Refused("Archived source or decision mismatch.")
        if header.end() + match.end() <= len(visible):
            papers.append(dict(paper_key=paper_key(doi, pitch["title"], pmid), pitch_id=pid,
                               title=pitch["title"], doi=doi, pmid=pmid, url=url,
                               journal=src.get("journal", ""), model_decision=verdict["decision"],
                               model_score=verdict["finalScore"]))
    return dict(report=folder.name, channel=folder.parent.name, body_hash=body_hash(body), papers=papers)


def snapshot(root, folder, number, body_file):
    """Keep the displayed mapping even if a later same-day run replaces the archive."""
    if not (folder / "01_pitches.json").is_file() or not (folder / "04_verdict.json").is_file():
        return  # Legacy markdown-only reports have no verified identities.
    data = report_index(folder, body_file.read_text(encoding="utf-8"))
    target = root / "feedback" / "issues" / f"{number}.json"
    if target.is_symlink():
        raise Refused("Unexpected snapshot path.")
    if target.is_file() and read_json(target)["papers"] != data["papers"]:
        raise Refused("Cannot change a published paper list.")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def issue_papers(root, issue):
    labels = {label["name"] for label in issue["labels"]}
    path = root / "feedback" / "issues" / f"{issue['number']}.json"
    if path.is_symlink():
        raise Refused("Unexpected snapshot path.")
    for label, (channel, pattern) in REPORTS.items():
        match = re.fullmatch(pattern, issue["title"])
        if label not in labels or not match:
            continue
        report = match[1]
        if path.is_file():
            index = read_json(path)
            if (index["report"], index["channel"], index["body_hash"]) != (report, channel, body_hash(issue["body"])):
                raise Refused("This Issue no longer matches its published paper list.")
        else:
            # Pre-responder reports must still match the archived release.
            folder = root / channel / report
            try:
                if channel == "digests":
                    status = read_json(folder / "delivery_status.json")
                    if str(status.get("issue_number")) != str(issue["number"]):
                        raise Refused("Issue is not linked to this release.")
                index = report_index(folder, issue["body"])
            except FileNotFoundError:
                raise Refused("No verifiable paper archive for this Issue.") from None
        return index
    raise Refused("Only published literature reports support feedback.")


def respond(root, event, commands):
    issue, comment = event["issue"], event["comment"]
    actor = comment["user"]
    if commands[0][0] == "help":
        return HELP
    index = issue_papers(root, issue)
    papers = index["papers"]
    if __package__:
        from .private_store import FeedbackStore, current
    else:
        from private_store import FeedbackStore, current
    store = FeedbackStore(root)
    events = store.read()
    verb, number, _ = commands[0]
    if any(n > len(papers) for _, n, _ in commands):
        raise Refused(f"Paper number outside this report (1–{len(papers)}).")
    if verb == "status":
        latest = current(events)
        rows = []
        for n, paper in enumerate(papers, 1):
            if not number or n == number:
                record = latest.get((actor["id"], paper["paper_key"]), {})
                rows.append(f"`#{n}` · {LABELS.get(record.get('action'), 'unrated')}")
        return "**Your paper preferences**\n\n" + "\n\n".join(rows)
    if any(e["comment_id"] == comment["id"] for e in events):
        return "This comment was already recorded."
    additions, seen = [], set()
    for verb, n, reason in commands:
        paper = papers[n - 1]
        if paper["paper_key"] in seen:
            raise Refused("Use only one decision per paper in a comment.")
        seen.add(paper["paper_key"])
        additions.append(dict(paper, action=verb, label=LABELS[verb], reason=reason,
                              reviewer=actor["login"], reviewer_id=actor["id"],
                              issue_number=issue["number"], paper_number=n,
                              comment_id=comment["id"], created_at=comment["created_at"],
                              channel=index["channel"], report=index["report"]))
    store.append(events, additions)
    return "**Recorded**\n\n" + "\n\n".join(
        f"`#{e['paper_number']}` · {e['label']}" for e in additions
    )


def github_get(endpoint):
    env = {k: v for k, v in os.environ.items() if k != "FEEDBACK_PRIVATE_KEY"}
    result = subprocess.run(["gh", "api", endpoint], env=env, capture_output=True, check=True, timeout=30)
    return json.loads(result.stdout)


def handle(root, event, repo, reviewers, api=github_get):
    issue, comment = event["issue"], event["comment"]
    actor = comment["user"]
    if (event["action"] != "created" or "pull_request" in issue or actor["type"] != "User"
            or issue["user"]["login"] != "github-actions[bot]" or actor["id"] != event["sender"]["id"]
            or event["repository"]["full_name"] != repo
            or not any(label["name"] in REPORTS for label in issue["labels"])):
        return ""
    owner = event["repository"]["owner"]["id"]
    if actor["id"] != owner and str(actor["id"]) not in reviewers:
        return ""
    if not COMMAND_START.match(comment["body"].lstrip()):
        return ""
    permission = api(f"repos/{repo}/collaborators/{actor['login']}/permission")
    if permission.get("permission") not in {"admin", "write", "maintain"}:
        return ""
    live = api(f"repos/{repo}/issues/comments/{comment['id']}")
    if (live["user"]["id"] != actor["id"] or live["body"] != comment["body"]
            or live["issue_url"] != issue["url"]):
        return ""
    return respond(root, event, parse(comment["body"]))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, required=True)
    sub = cli.add_subparsers(dest="mode", required=True)
    freeze = sub.add_parser("snapshot")
    freeze.add_argument("folder", type=Path)
    freeze.add_argument("number", type=int)
    freeze.add_argument("body", type=Path)
    sub.add_parser("migrate")
    process = sub.add_parser("respond")
    process.add_argument("--reply", type=Path, required=True)
    args = cli.parse_args()
    # Never follow a data-branch symlink when reading or writing feedback.
    feedback = args.root / "feedback"
    for path in (feedback, feedback / "issues", feedback / "events.jsonl", feedback / "current.jsonl"):
        if path.is_symlink():
            raise Refused("Unexpected feedback path.")
    if args.mode == "snapshot":
        snapshot(args.root, args.folder, args.number, args.body)
        return
    if args.mode == "migrate":
        from private_store import FeedbackStore
        FeedbackStore(args.root, migrating=True).migrate()
        return
    event = read_json(Path(os.environ["GITHUB_EVENT_PATH"]))
    reviewers = {value.strip() for value in os.getenv("PAPER_FEEDBACK_REVIEWERS", "").split(",")}
    try:
        reply = handle(args.root, event, os.environ["GITHUB_REPOSITORY"], reviewers)
    except Refused as exc:
        reply = f"No changes. {exc}"
    if reply:
        args.reply.write_text(reply, encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Feedback operation failed. Check permissions, vault key and storage consistency.") from None

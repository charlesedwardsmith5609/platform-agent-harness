#!/usr/bin/env python3
"""Lightweight PR gate for coordination hygiene.

Fails when:
- PR body lacks Closes #<n> (or Tracking: none)
- PR body lacks a Blast radius section
- Diff touches shared-foundation paths without 'foundation/' branch or
  'lane:foundation' mentioned in body/title (coordinator signal)

The two body rules are skipped for Dependabot PRs (see is_dependabot_pr); the
foundation-path rule still applies to them.

Designed for GitHub Actions; also runnable locally against an event JSON or
with --body-file / --diff-files for tests.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

CLOSES_RE = re.compile(r"(?i)\b(?:closes|fixes|resolves)\s+#([1-9]\d*)\b")
TRACKING_NONE_RE = re.compile(r"(?im)^tracking:\s*none\b")
BLAST_RE = re.compile(r"(?im)^##\s*blast radius\b")

# Paths that require coordinator/foundation signal in this harness and fleet copies.
FOUNDATION_PREFIXES = (
    "setup/project-taxonomy.json",
    "setup/platform_harness/",
    "foundation/",
)


DEPENDABOT_LOGIN = "dependabot[bot]"
DEPENDABOT_BRANCH_PREFIX = "dependabot/"


def is_dependabot_pr(pr: dict) -> bool:
    """True only for a PR authored by the Dependabot app.

    The author (`pull_request.user`) is set by GitHub and a human cannot choose
    it, unlike the branch name or the PR body. The `dependabot/` head ref and the
    same-repository head are extra conditions that must all hold; the ref alone
    is never enough, so a human branch named `dependabot/x` is still gated.
    """
    user = pr.get("user") or {}
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    head_repo = (head.get("repo") or {}).get("full_name")
    base_repo = (base.get("repo") or {}).get("full_name")
    return (
        user.get("login") == DEPENDABOT_LOGIN
        and user.get("type") == "Bot"
        and str(head.get("ref") or "").startswith(DEPENDABOT_BRANCH_PREFIX)
        and bool(head_repo)
        and head_repo == base_repo
    )


def load_event(path: Path | None) -> dict:
    if path is None:
        env = os.environ.get("GITHUB_EVENT_PATH")
        if not env:
            return {}
        path = Path(env)
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def collect_findings(
    *,
    body: str,
    title: str,
    branch: str,
    changed_files: list[str],
    skip_body_rules: bool = False,
) -> list[str]:
    findings: list[str] = []
    if skip_body_rules:
        pass
    elif not (CLOSES_RE.search(body or "") or TRACKING_NONE_RE.search(body or "")):
        findings.append(
            "PR body must include `Closes #<issue>` (or Fixes/Resolves) "
            "or an explicit `Tracking: none` line for meta/harness work"
        )
    if not skip_body_rules and not BLAST_RE.search(body or ""):
        findings.append("PR body must include a `## Blast radius` section")
    foundation_hits = [
        path
        for path in changed_files
        if any(path == prefix or path.startswith(prefix) for prefix in FOUNDATION_PREFIXES)
    ]
    if foundation_hits:
        coordinator_signal = (
            branch.startswith("foundation/")
            or "lane:foundation" in (body or "").lower()
            or "lane:foundation" in (title or "").lower()
            or "foundation" in (title or "").lower()
        )
        if not coordinator_signal:
            findings.append(
                "foundation-path changes require a foundation/* branch or explicit "
                f"lane:foundation signal in title/body (touched: {', '.join(foundation_hits[:5])})"
            )
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", type=Path, help="GitHub event JSON path")
    parser.add_argument("--body-file", type=Path, help="PR body file (tests/local)")
    parser.add_argument("--title", default="")
    parser.add_argument("--branch", default="")
    parser.add_argument(
        "--diff-files",
        type=Path,
        help="Newline-separated file paths changed in the PR",
    )
    parser.add_argument("--warn-only", action="store_true")
    args = parser.parse_args(argv)

    event = load_event(args.event)
    pr = event.get("pull_request") or {}
    body = (args.body_file.read_text(encoding="utf-8") if args.body_file else None) or (
        pr.get("body") or ""
    )
    title = args.title or pr.get("title") or ""
    branch = args.branch or (pr.get("head") or {}).get("ref") or ""
    if args.diff_files and args.diff_files.is_file():
        changed = [
            line.strip().replace("\\", "/")
            for line in args.diff_files.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    else:
        changed = []
        # Local/Actions without explicit list: try git if available via subprocess-free env.
        # Actions should pass --diff-files from `git diff --name-only`.
    findings = collect_findings(
        body=body,
        title=title,
        branch=branch,
        changed_files=changed,
        skip_body_rules=is_dependabot_pr(pr),
    )
    result = {"ok": not findings, "findings": findings}
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if findings and not args.warn_only:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

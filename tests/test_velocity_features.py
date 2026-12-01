import json
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "setup"
sys.path.insert(0, str(SETUP))

from platform_harness import IssueError, load_taxonomy, set_command_runners
from platform_harness.doctor import run_doctor
from platform_harness.issue_ops import (
    assert_lane_wip_available,
    claim_issue,
    count_lane_wip,
    format_claim_body,
    lane_wip_limit,
)
from platform_harness.pr_draft import build_pr_draft
from platform_harness.sweep import find_stale_claims
from platform_harness.velocity import first_claim_timestamp, velocity_report
from pr_gate import collect_findings, is_dependabot_pr

# Reuse claim fake from the primary suite.
from test_repo_issue import FakeGitHub


class WipLimitTests(unittest.TestCase):
    def test_taxonomy_declares_wip_limits(self):
        taxonomy = load_taxonomy()
        self.assertEqual(lane_wip_limit(taxonomy, "lane:observability"), 1)
        self.assertEqual(lane_wip_limit(taxonomy, "lane:foundation"), 2)

    def test_claim_blocked_when_lane_at_limit(self):
        busy = {
            "number": 8,
            "title": "busy",
            "state": "OPEN",
            "labels": [{"name": "lane:compute"}, {"name": "status:wip"}],
            "comments": [],
            "url": "https://example.test/issues/8",
        }
        target = {
            "number": 9,
            "title": "next",
            "state": "OPEN",
            "labels": [{"name": "lane:compute"}],
            "comments": [],
            "url": "https://example.test/issues/9",
        }
        fake = FakeGitHub(target, catalog=[busy, target])
        set_command_runners(gh=fake)
        taxonomy = load_taxonomy()
        self.assertEqual(count_lane_wip("lane:compute"), 1)
        with self.assertRaisesRegex(IssueError, "WIP limit"):
            assert_lane_wip_available(taxonomy, "lane:compute")
        with self.assertRaisesRegex(IssueError, "WIP limit"):
            claim_issue(
                taxonomy,
                [
                    "--issue",
                    "9",
                    "--lane",
                    "lane:compute",
                    "--worker",
                    "alice",
                    "--branch",
                    "issue/9-next",
                ],
            )


def _velocity_gh(open_issue: dict):
    """Fake gh for velocity_report; kept outside the test so the test body holds the assertions."""

    def gh(args: list[str]) -> str:
        if args[:2] == ["issue", "list"]:
            state = args[args.index("--state") + 1]
            if state == "open":
                return json.dumps([open_issue])
            return json.dumps([])
        if args[:2] == ["issue", "view"]:
            return json.dumps(open_issue)
        if args[:2] == ["pr", "list"]:
            return json.dumps([])
        raise AssertionError(args)

    return gh


class VelocityUnitTests(unittest.TestCase):
    def test_first_claim_timestamp(self):
        claim_id = "11111111-1111-1111-1111-111111111111"
        issue = {
            "comments": [
                {
                    "body": format_claim_body(
                        claim_id=claim_id,
                        lane="lane:ci-cd",
                        worker="a",
                        branch="issue/1-a",
                        stamp="2026-01-02T00:00:00Z",
                    ),
                    "createdAt": "2026-01-02T00:00:00Z",
                }
            ]
        }
        ts = first_claim_timestamp(issue)
        self.assertEqual(ts, datetime(2026, 1, 2, tzinfo=UTC))

    def test_velocity_report_summary_shape(self):
        open_issue = {
            "number": 1,
            "title": "wip",
            "state": "OPEN",
            "labels": [{"name": "lane:ci-cd"}, {"name": "status:wip"}, {"name": "P1"}],
            "comments": [
                {
                    "body": format_claim_body(
                        claim_id="11111111-1111-1111-1111-111111111111",
                        lane="lane:ci-cd",
                        worker="a",
                        branch="issue/1-a",
                        stamp="2026-01-01T00:00:00Z",
                    ),
                    "createdAt": "2026-01-01T00:00:00Z",
                }
            ],
            "createdAt": "2026-01-01T00:00:00Z",
            "url": "https://example.test/issues/1",
        }

        set_command_runners(gh=_velocity_gh(open_issue))
        report = velocity_report(
            days=14, now=datetime(2026, 1, 5, tzinfo=UTC)
        )
        self.assertEqual(report["summary"]["open_wip_count"], 1)
        self.assertEqual(report["summary"]["stale_wip_count"], 1)
        self.assertEqual(len(report["p0_p1_open_aging"]), 1)
        self.assertEqual(
            set(report["summary"]),
            {
                "open_wip_count",
                "open_in_review_count",
                "stale_wip_count",
                "median_claim_to_close_hours",
                "median_claim_to_merge_hours",
                "samples_claim_to_close",
                "samples_claim_to_merge",
            },
        )
        self.assertEqual(report["summary"]["open_in_review_count"], 0)
        self.assertEqual(report["summary"]["samples_claim_to_close"], 0)
        self.assertEqual(report["summary"]["samples_claim_to_merge"], 0)
        self.assertIsNone(report["summary"]["median_claim_to_close_hours"])
        self.assertIsNone(report["summary"]["median_claim_to_merge_hours"])
        self.assertEqual(report["window_days"], 14)
        self.assertEqual(report["generated_at"], "2026-01-05T00:00:00Z")
        self.assertEqual([row["issue"] for row in report["open_wip"]], [1])
        self.assertEqual([row["issue"] for row in report["stale_wip_over_3d"]], [1])
        self.assertEqual(report["merged_prs"], [])


class PrDraftTests(unittest.TestCase):
    def test_pr_draft_contains_closes_and_blast_radius(self):
        issue = {
            "number": 42,
            "title": "Add burn rate alert",
            "state": "OPEN",
            "labels": [{"name": "lane:observability"}],
            "comments": [],
            "url": "https://example.test/issues/42",
        }
        set_command_runners(gh=FakeGitHub(issue))
        draft = build_pr_draft(issue=42)
        self.assertIn("Closes #42", draft["body"])
        self.assertIn("## Blast radius", draft["body"])
        self.assertIn("lane:observability", draft["body"])


class SweepTests(unittest.TestCase):
    def test_find_stale_claims(self):
        claim_id = "11111111-1111-1111-1111-111111111111"
        issue = {
            "number": 3,
            "title": "stale",
            "state": "OPEN",
            "labels": [{"name": "lane:cost"}, {"name": "status:wip"}],
            "comments": [
                {
                    "id": 1,
                    "body": format_claim_body(
                        claim_id=claim_id,
                        lane="lane:cost",
                        worker="a",
                        branch="issue/3-a",
                        stamp="2026-01-01T00:00:00Z",
                    ),
                    "createdAt": "2026-01-01T00:00:00Z",
                }
            ],
            "url": "https://example.test/issues/3",
        }
        set_command_runners(gh=FakeGitHub(issue))
        stale = find_stale_claims(
            days=2, now=datetime(2026, 1, 10, tzinfo=UTC)
        )
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["issue"], 3)


class DoctorScorecardTests(unittest.TestCase):
    def test_self_doctor_has_score(self):
        report = run_doctor(probe_github=False)
        self.assertTrue(report["ok"])
        self.assertEqual(report["mode"], "self")
        self.assertGreaterEqual(report["score"], 80)

    def test_adoption_target_scorecard(self):
        report = run_doctor(probe_github=False, target=ROOT)
        self.assertEqual(report["mode"], "adoption")
        self.assertIn("score", report)
        self.assertTrue(report["ok"])


class PrGateTests(unittest.TestCase):
    def test_missing_closes_and_blast_radius(self):
        findings = collect_findings(
            body="hello",
            title="fix",
            branch="issue/1-x",
            changed_files=["README.md"],
        )
        self.assertEqual(len(findings), 2)

    def test_tracking_none_allowed(self):
        findings = collect_findings(
            body="Tracking: none\n\nlane:foundation\n\n## Blast radius\nlow\n",
            title="meta harness",
            branch="cursor/fix-docs",
            changed_files=["setup/platform_harness/cli.py"],
        )
        self.assertEqual(findings, [])

    def test_foundation_requires_signal(self):
        findings = collect_findings(
            body="Closes #1\n\n## Blast radius\nlow\n",
            title="tweak taxonomy",
            branch="issue/1-x",
            changed_files=["setup/project-taxonomy.json"],
        )
        self.assertTrue(any("foundation-path" in item for item in findings))

    def test_foundation_branch_ok(self):
        findings = collect_findings(
            body="Closes #1\n\n## Blast radius\norg-wide\n",
            title="taxonomy",
            branch="foundation/wip-limits",
            changed_files=["setup/project-taxonomy.json"],
        )
        self.assertEqual(findings, [])


def _pr(login="dependabot[bot]", utype="Bot", ref="dependabot/pip/x-1", head_repo="o/r"):
    return {
        "user": {"login": login, "type": utype},
        "head": {"ref": ref, "repo": {"full_name": head_repo}},
        "base": {"repo": {"full_name": "o/r"}},
    }


class PrGateDependabotTests(unittest.TestCase):
    def _findings(self, pr, body="bump x", files=("requirements.txt",)):
        return collect_findings(
            body=body,
            title="Bump x",
            branch=pr["head"]["ref"],
            changed_files=list(files),
            skip_body_rules=is_dependabot_pr(pr),
        )

    def test_human_pr_still_fails(self):
        pr = _pr(login="alice", utype="User", ref="fix/x")
        self.assertFalse(is_dependabot_pr(pr))
        self.assertEqual(len(self._findings(pr)), 2)

    def test_dependabot_pr_passes_without_body_sections(self):
        pr = _pr()
        self.assertTrue(is_dependabot_pr(pr))
        self.assertEqual(self._findings(pr), [])

    def test_spoofed_branch_name_by_human_fails(self):
        pr = _pr(login="alice", utype="User", ref="dependabot/pip/x-1")
        self.assertFalse(is_dependabot_pr(pr))
        self.assertEqual(len(self._findings(pr)), 2)

    def test_spoofed_login_text_or_fork_fails(self):
        self.assertFalse(is_dependabot_pr(_pr(login="dependabot-bot")))
        self.assertFalse(is_dependabot_pr(_pr(utype="User")))
        self.assertFalse(is_dependabot_pr(_pr(ref="fix/x")))
        self.assertFalse(is_dependabot_pr(_pr(head_repo="fork/r")))
        self.assertFalse(is_dependabot_pr({}))

    def test_dependabot_still_gated_on_foundation_paths(self):
        pr = _pr()
        findings = self._findings(pr, files=("setup/project-taxonomy.json",))
        self.assertEqual(len(findings), 1)
        self.assertIn("foundation-path", findings[0])

    def test_main_reads_author_from_event(self):
        import io
        import json as _json
        import os
        import tempfile
        from contextlib import redirect_stdout

        from pr_gate import main

        for pr, expected in ((_pr(), 0), (_pr(login="alice", utype="User"), 1)):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                _json.dump({"pull_request": {**pr, "body": "bump", "title": "Bump"}}, fh)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--event", fh.name]), expected)
            os.unlink(fh.name)


if __name__ == "__main__":
    unittest.main()

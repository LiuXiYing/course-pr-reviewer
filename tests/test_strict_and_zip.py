from __future__ import annotations

import datetime as dt
import io
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from grading_fixtures import GradingFixture, course_data
from test_grading_comment import CommentClient
from test_grading_publisher import HEAD, open_pr

from course_pr_reviewer.exceptions import (
    ConfigurationError,
    ContentLimitExceeded,
    ReviewSystemError,
)
from course_pr_reviewer.grading import export, records
from course_pr_reviewer.grading.policy import compute_grade
from course_pr_reviewer.grading.store import LocalDirStore
from course_pr_reviewer.models import Decision, ReasonCode
from course_pr_reviewer.publisher import GitHubResultPublisher, render_comment
from course_pr_reviewer.reviewer import review_pull_request
from course_pr_reviewer.snapshot import ChangedFile

FINAL_DEADLINE = "2027-01-01T00:00:00+08:00"
ZIP_PATH = "2023010102刘西莹/Final/Final.zip"
THIRTY_MIB = 31_457_280


def make_zip(entries: dict[str, bytes], *, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def final_course_data(
    *,
    max_file_bytes: int | None = THIRTY_MIB,
    strict_max_points: str | None = None,
) -> dict:
    data = course_data()
    final_assignment: dict = {
        "enabled": True,
        "deadline": FINAL_DEADLINE,
        "grading": (
            {"mode": "strict", "max_points": strict_max_points}
            if strict_max_points is not None
            else {"mode": "strict"}
        ),
        "required_files": ["Final.zip"],
        "min_nonempty_lines": 0,
        "allow_extra_files": False,
        "ai_review": False,
        "vision_review": False,
    }
    if max_file_bytes is not None:
        final_assignment["max_file_bytes"] = max_file_bytes
    data["assignments"]["Final"] = final_assignment
    return data


class SizeCheckingGitHub:
    def __init__(self, blobs: dict[str, bytes] | None = None, *, error: Exception | None = None):
        self.blobs = blobs or {}
        self.error = error

    def blob_bytes(self, repository, sha, *, max_bytes):
        if self.error is not None:
            raise self.error
        raw = self.blobs[sha]
        if len(raw) > max_bytes:
            raise ContentLimitExceeded(f"文件大小超过上限 {max_bytes} 字节")
        return raw

    def path_present(self, repository, path, ref):
        return False


class StrictPolicyTests(unittest.TestCase):
    def test_strict_on_time_unscored(self):
        decision = compute_grade(
            mode="strict",
            max_points=None,
            deadline=dt.datetime.fromisoformat(FINAL_DEADLINE),
            effective_submission_at=dt.datetime.fromisoformat("2026-12-31T23:59:59+08:00"),
            policy={"policy_version": "2026-fall-v1", "timezone": "Asia/Shanghai"},
        )
        self.assertEqual(decision.mode, "strict")
        self.assertEqual(decision.time_status, "ON_TIME")
        self.assertFalse(decision.merge_blocked)
        self.assertIsNone(decision.awarded_points)
        self.assertIsNone(decision.max_points)
        self.assertIsNone(decision.cap_percent)
        self.assertFalse(decision.grace_applied)

    def test_strict_on_time_with_max_points(self):
        decision = compute_grade(
            mode="strict",
            max_points="100.00",
            deadline=dt.datetime.fromisoformat(FINAL_DEADLINE),
            effective_submission_at=dt.datetime.fromisoformat(FINAL_DEADLINE),
            policy={"policy_version": "2026-fall-v1", "timezone": "Asia/Shanghai"},
        )
        self.assertEqual(decision.time_status, "ON_TIME")
        self.assertFalse(decision.merge_blocked)
        self.assertEqual(decision.cap_percent, 100)
        self.assertEqual(decision.max_points, "100.00")
        self.assertEqual(decision.awarded_points, "100.00")

    def test_strict_late_is_blocked_even_with_eligible_claim(self):
        decision = compute_grade(
            mode="strict",
            max_points=None,
            deadline=dt.datetime.fromisoformat(FINAL_DEADLINE),
            effective_submission_at=dt.datetime.fromisoformat("2027-01-01T00:00:01+08:00"),
            grace_claim={"eligibility": "ELIGIBLE", "event_at": "2026-12-30T10:00:00+08:00"},
            grace_hours=48,
            policy={"policy_version": "2026-fall-v1", "timezone": "Asia/Shanghai"},
        )
        self.assertEqual(decision.time_status, "LATE")
        self.assertTrue(decision.merge_blocked)
        self.assertFalse(decision.grace_applied)
        self.assertIsNone(decision.awarded_points)
        self.assertEqual(decision.late_seconds, 1)


class StrictConfigValidationTests(unittest.TestCase):
    def test_strict_config_and_max_file_bytes_validate(self):
        fixture = GradingFixture(final_course_data())
        course = fixture.course()
        cfg = course.assignment_grade_config("Final")
        self.assertEqual(cfg["mode"], "strict")
        self.assertIsNone(cfg["max_points"])

    def test_strict_invalid_max_points_rejected(self):
        fixture = GradingFixture(final_course_data(strict_max_points="0"))
        with self.assertRaises(ConfigurationError):
            fixture.course()

    def test_max_file_bytes_bounds_enforced(self):
        for bad in (500, 200_000_000):
            with self.subTest(bad=bad):
                fixture = GradingFixture(final_course_data(max_file_bytes=bad))
                with self.assertRaises(ConfigurationError):
                    fixture.course()


class StrictAndZipReviewTests(unittest.TestCase):
    def setUp(self):
        self.fixture = GradingFixture(final_course_data())
        self.course = self.fixture.course()
        self.roster = self.fixture.roster()
        self.store_root = Path(tempfile.mkdtemp(prefix="strict-grades-"))
        self.addCleanup(shutil.rmtree, self.store_root, True)
        self.store = LocalDirStore(self.store_root)

    def _snapshot(self, *, at: str, files=None):
        return self.fixture.snapshot(
            at=at,
            title="[2023010102刘西莹]Final作业提交",
            files=(
                files
                if files is not None
                else (ChangedFile(ZIP_PATH, "added", blob_sha="1" * 40),)
            ),
        )

    def test_on_time_valid_zip_passes(self):
        payload = make_zip({"Final.md": b"# Final Report\n", "dashboard.json": b"{}"})
        result = review_pull_request(
            self.course,
            self.roster,
            self._snapshot(at="2026-12-31T23:59:59+08:00"),
            github=SizeCheckingGitHub({"1" * 40: payload}),
            grade_store=self.store,
        )
        self.assertEqual(result.decision, Decision.PASS)
        self.assertEqual(result.metadata["grading"]["mode"], "strict")
        self.assertIsNone(result.metadata["grading"]["awarded_points"])
        self.assertIsNone(self.store.read_json(records.claim_path("Final", "2023010102")))

    def test_late_valid_zip_is_rejected(self):
        payload = make_zip({"Final.md": b"# Final Report\n"})
        result = review_pull_request(
            self.course,
            self.roster,
            self._snapshot(at="2027-01-01T00:00:01+08:00"),
            github=SizeCheckingGitHub({"1" * 40: payload}),
            grade_store=self.store,
        )
        self.assertEqual(result.decision, Decision.FAIL)
        self.assertIn(ReasonCode.DEADLINE_EXCEEDED.value, result.reason_codes)
        body = render_comment(result.to_dict()).replace("\\", "")
        self.assertIn("严格截止规则", body)
        self.assertNotIn("成绩上限计分", body)

    def test_oversized_zip_is_rejected(self):
        fixture = GradingFixture(final_course_data(max_file_bytes=2048))
        payload = make_zip({"data.bin": b"x" * 3000}, compression=zipfile.ZIP_STORED)
        self.assertGreater(len(payload), 2048)
        result = review_pull_request(
            fixture.course(),
            fixture.roster(),
            self._snapshot(at="2026-12-20T12:00:00+08:00"),
            github=SizeCheckingGitHub({"1" * 40: payload}),
            grade_store=self.store,
        )
        self.assertEqual(result.decision, Decision.FAIL)
        self.assertIn(ReasonCode.INVALID_FILE.value, result.reason_codes)
        self.assertIn("2 KiB", result.issues[0].message)

    def test_thirty_mib_limit_formats_cleanly(self):
        class TooBigGitHub(SizeCheckingGitHub):
            def blob_bytes(self, repository, sha, *, max_bytes):
                raise ContentLimitExceeded(f"文件大小超过上限 {max_bytes} 字节")

        result = review_pull_request(
            self.course,
            self.roster,
            self._snapshot(at="2026-12-20T12:00:00+08:00"),
            github=TooBigGitHub(),
            grade_store=self.store,
        )
        self.assertEqual(result.decision, Decision.FAIL)
        self.assertIn(ReasonCode.INVALID_FILE.value, result.reason_codes)
        self.assertIn("30 MiB", result.issues[0].message)

    def test_zero_byte_zip_is_rejected(self):
        result = review_pull_request(
            self.course,
            self.roster,
            self._snapshot(at="2026-12-20T12:00:00+08:00"),
            github=SizeCheckingGitHub({"1" * 40: b""}),
            grade_store=self.store,
        )
        self.assertEqual(result.decision, Decision.FAIL)
        self.assertIn(ReasonCode.INVALID_FILE.value, result.reason_codes)
        self.assertIn("0 字节", result.issues[0].message)

    def test_corrupted_zip_is_rejected(self):
        result = review_pull_request(
            self.course,
            self.roster,
            self._snapshot(at="2026-12-20T12:00:00+08:00"),
            github=SizeCheckingGitHub({"1" * 40: b"this is not a valid zip archive"}),
            grade_store=self.store,
        )
        self.assertEqual(result.decision, Decision.FAIL)
        self.assertIn(ReasonCode.INVALID_FILE.value, result.reason_codes)
        self.assertIn("不是有效的 ZIP 压缩包", result.issues[0].message)

    def test_empty_zip_archive_is_rejected(self):
        # Archive containing only a directory entry has no actual files.
        payload = make_zip({"imgs/": b""})
        result = review_pull_request(
            self.course,
            self.roster,
            self._snapshot(at="2026-12-20T12:00:00+08:00"),
            github=SizeCheckingGitHub({"1" * 40: payload}),
            grade_store=self.store,
        )
        self.assertEqual(result.decision, Decision.FAIL)
        self.assertIn(ReasonCode.INVALID_FILE.value, result.reason_codes)
        self.assertIn("空压缩包", result.issues[0].message)

    def test_extra_file_alongside_zip_is_rejected(self):
        payload = make_zip({"Final.md": b"# ok\n"})
        result = review_pull_request(
            self.course,
            self.roster,
            self._snapshot(
                at="2026-12-20T12:00:00+08:00",
                files=(
                    ChangedFile(ZIP_PATH, "added", blob_sha="1" * 40),
                    ChangedFile("2023010102刘西莹/Final/Final.md", "added", blob_sha="2" * 40, content="hi"),
                ),
            ),
            github=SizeCheckingGitHub({"1" * 40: payload, "2" * 40: b"hi"}),
            grade_store=self.store,
        )
        self.assertEqual(result.decision, Decision.FAIL)
        self.assertIn(ReasonCode.EXTRA_FILE.value, result.reason_codes)

    def test_blob_fetch_error_fails_closed(self):
        result = review_pull_request(
            self.course,
            self.roster,
            self._snapshot(at="2026-12-20T12:00:00+08:00"),
            github=SizeCheckingGitHub(error=ReviewSystemError("HTTP 502")),
            grade_store=self.store,
        )
        self.assertEqual(result.decision, Decision.ERROR)
        self.assertIn(ReasonCode.SERVICE_ERROR.value, result.reason_codes)

    def test_publish_and_export_strict_pass_and_late_fail(self):
        payload = make_zip({"Final.md": b"# ok\n"})
        # Late FAIL: should NOT merge, should NOT write receipt, should NOT count as completed.
        late = review_pull_request(
            self.course,
            self.roster,
            self._snapshot(at="2027-01-01T00:05:00+08:00"),
            github=SizeCheckingGitHub({"1" * 40: payload}),
            grade_store=self.store,
        )
        late_client = CommentClient(open_pr())
        late_pub = GitHubResultPublisher(
            late_client,
            merge_github=late_client,
            grade_store=self.store,
            roster=self.roster,
        )
        late_outcome = late_pub.publish(
            self.course, late.to_dict(), expected_repository="teacher/course"
        )
        self.assertFalse(late_outcome.merged)
        self.assertIsNone(self.store.read_json(records.receipt_path("Final", "2023010102")))
        late_body = late_client.comments[0].replace("\\", "")
        self.assertIn("严格截止规则", late_body)
        self.assertIn("已完成 0 个", late_body)

        # On-time PASS: merges, writes valid strict receipt, exports COMPLETED_UNGRADED.
        ok = review_pull_request(
            self.course,
            self.roster,
            self._snapshot(at="2026-12-31T20:00:00+08:00"),
            github=SizeCheckingGitHub({"1" * 40: payload}),
            grade_store=self.store,
        )
        ok_client = CommentClient(open_pr())
        ok_pub = GitHubResultPublisher(
            ok_client,
            merge_github=ok_client,
            grade_store=self.store,
            roster=self.roster,
        )
        ok_outcome = ok_pub.publish(
            self.course, ok.to_dict(), expected_repository="teacher/course"
        )
        self.assertTrue(ok_outcome.merged)
        self.assertEqual(ok_outcome.receipt_status, "FINALIZED")
        saved = self.store.read_json(records.receipt_path("Final", "2023010102"))
        records.validate_receipt(saved)
        self.assertEqual(saved["grading_mode"], "strict")
        self.assertIsNone(saved["awarded_points"])
        ok_body = ok_client.updates[0][1].replace("\\", "")
        self.assertIn("严格截止规则", ok_body)
        self.assertIn("具体成绩由教师另行评定", ok_body)

        grades_csv = export.build_grades_csv(
            self.course,
            self.roster,
            {("Final", "2023010102"): saved},
            {},
            now=dt.datetime(2027, 1, 2, tzinfo=dt.UTC),
        )
        self.assertIn("COMPLETED_UNGRADED", grades_csv)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from course_pr_reviewer.config import CourseConfiguration, load_course_config
from course_pr_reviewer.exceptions import MergeConflictError, ReviewSystemError
from course_pr_reviewer.models import Decision, Issue, ReasonCode, ReviewResult
from course_pr_reviewer.publisher import (
    COMMENT_MARKER,
    GitHubResultPublisher,
    load_result,
    render_comment,
)

ROOT = Path(__file__).parents[1]
SHA = "a" * 40


def result_dict(
    decision=Decision.PASS,
    *,
    issues=(),
    metadata=None,
):
    return ReviewResult(
        decision=decision,
        summary="审核结果摘要",
        issues=issues,
        metadata={
            "repository": "teacher/course",
            "pr_number": 7,
            "head_sha": SHA,
            **({} if metadata is None else metadata),
        },
    ).to_dict()


def feedback_metadata(numbers=(1,)):
    return {
        "status": "generated",
        "content": {
            "summary": "请核对报告中的分析内容。",
            "groups": [{
                "title": "报告说明不完整",
                "issue_numbers": list(numbers),
                "explanation": "根据原始问题，报告还需要补充说明。",
                "suggestions": ["对照下面的审核点和证据修改报告。"],
            }],
        },
    }


class FakeGitHub:
    def __init__(self, *, head_sha=SHA, state="open", merged=False, comments=None):
        self.head_sha = head_sha
        self.state = state
        self.merged = merged
        self.comments = [] if comments is None else comments
        self.get_calls = []
        self.post_calls = []
        self.patch_calls = []
        self.put_calls = []

    def pull_request(self, repository, number):
        return {
            "state": self.state,
            "merged": self.merged,
            "head": {"sha": self.head_sha},
        }

    def get_json(self, path):
        self.get_calls.append(path)
        return self.comments

    def post_json(self, path, body):
        self.post_calls.append((path, body))
        return {"id": 10}

    def patch_json(self, path, body):
        self.patch_calls.append((path, body))
        if path.endswith("/pulls/7"):
            self.state = "closed"
        return {"state": self.state}

    def put_json(self, path, body):
        self.put_calls.append((path, body))
        self.merged = True
        self.state = "closed"
        return {"merged": True}


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.course = load_course_config(ROOT / "examples/course-review.yml")

    def test_pass_comments_then_merges_exact_head_sha(self):
        github = FakeGitHub()
        outcome = GitHubResultPublisher(github).publish(
            self.course,
            result_dict(),
            expected_repository="teacher/course",
        )
        self.assertTrue(outcome.commented)
        self.assertTrue(outcome.merged)
        self.assertEqual(github.put_calls[0][1]["sha"], SHA)
        self.assertEqual(github.put_calls[0][1]["merge_method"], "merge")
        self.assertIn(COMMENT_MARKER, github.post_calls[0][1]["body"])

    def test_merge_uses_dedicated_client_when_provided(self):
        github = FakeGitHub()
        merger = FakeGitHub()
        outcome = GitHubResultPublisher(github, merge_github=merger).publish(
            self.course,
            result_dict(),
            expected_repository="teacher/course",
        )
        self.assertTrue(outcome.merged)
        self.assertEqual(github.put_calls, [])
        self.assertEqual(merger.put_calls[0][1]["sha"], SHA)
        self.assertIn(COMMENT_MARKER, github.post_calls[0][1]["body"])
        self.assertEqual(merger.post_calls, [])

    def test_fail_creates_new_comment_even_when_old_review_comment_exists(self):
        issue = Issue(code=ReasonCode.TITLE_MISMATCH, message="标题错误")
        comments = [
            {
                "id": 99,
                "body": COMMENT_MARKER + "\n旧结果",
                "user": {"login": "github-actions[bot]"},
            }
        ]
        github = FakeGitHub(comments=comments)
        outcome = GitHubResultPublisher(github).publish(
            self.course,
            result_dict(Decision.FAIL, issues=(issue,)),
            expected_repository="teacher/course",
        )
        self.assertTrue(outcome.commented)
        self.assertFalse(outcome.merged)
        self.assertEqual(
            github.post_calls[0][0], "/repos/teacher/course/issues/7/comments"
        )
        self.assertIn("标题错误", github.post_calls[0][1]["body"])
        self.assertEqual(github.get_calls, [])
        self.assertEqual(github.patch_calls, [])
        self.assertEqual(github.put_calls, [])

    def test_late_result_comments_then_closes(self):
        issue = Issue(
            code=ReasonCode.LATE_PR_CLOSE_REQUIRED,
            message="超过关闭阈值",
        )
        github = FakeGitHub()
        outcome = GitHubResultPublisher(github).publish(
            self.course,
            result_dict(
                Decision.FAIL,
                issues=(issue,),
                metadata={"close_pr": True},
            ),
            expected_repository="teacher/course",
        )
        self.assertTrue(outcome.commented)
        self.assertTrue(outcome.closed)
        self.assertEqual(
            github.patch_calls[-1],
            ("/repos/teacher/course/pulls/7", {"state": "closed"}),
        )
        self.assertEqual(github.put_calls, [])

    def test_merged_duplicate_comments_then_closes_without_auto_merge(self):
        data = copy.deepcopy(self.course.data)
        data["features"]["close_late_pr"] = False
        issue = Issue(
            code=ReasonCode.ALREADY_MERGED_CLOSE_REQUIRED,
            message="`2023010102刘西莹/Lab1/` 已经存在于目标分支：本次 Lab1 作业此前已经合并。",
        )
        github = FakeGitHub()
        outcome = GitHubResultPublisher(github).publish(
            CourseConfiguration(data),
            result_dict(
                Decision.FAIL, issues=(issue,), metadata={"close_pr": True},
            ),
            expected_repository="teacher/course",
        )
        self.assertTrue(outcome.commented)
        self.assertTrue(outcome.closed)
        self.assertEqual(
            github.patch_calls[-1],
            ("/repos/teacher/course/pulls/7", {"state": "closed"}),
        )
        self.assertEqual(github.put_calls, [])
        body = github.post_calls[0][1]["body"]
        self.assertIn("该作业已合并", body)
        self.assertIn("已自动关闭", body)
        self.assertNotIn("PR 自动审核未通过", body)

    def test_merged_duplicate_comment_is_not_rendered_as_a_plain_fail(self):
        issue = Issue(code=ReasonCode.ALREADY_MERGED_CLOSE_REQUIRED, message="已合并")
        body = render_comment(result_dict(Decision.FAIL, issues=(issue,)))
        self.assertTrue(body.startswith(COMMENT_MARKER))
        self.assertIn("## 该作业已合并", body)
        self.assertIn("`ALREADY_MERGED_CLOSE_REQUIRED`", body)
        self.assertIn("没有执行内容审核", body)
        self.assertNotIn("新提交会重新触发审核", body)

    def test_merged_duplicate_flag_is_still_rejected_for_other_decisions(self):
        issue = Issue(code=ReasonCode.ALREADY_MERGED_CLOSE_REQUIRED, message="已合并")
        with self.assertRaisesRegex(ReviewSystemError, "关闭原因代码"):
            GitHubResultPublisher(FakeGitHub()).publish(
                self.course,
                result_dict(
                    Decision.MANUAL_REVIEW,
                    issues=(issue,),
                    metadata={"close_pr": True},
                ),
                expected_repository="teacher/course",
            )

    def test_changed_head_skips_all_mutations(self):
        github = FakeGitHub(head_sha="b" * 40)
        outcome = GitHubResultPublisher(github).publish(
            self.course,
            result_dict(),
            expected_repository="teacher/course",
        )
        self.assertEqual(outcome.skipped, "head_changed")
        self.assertEqual(github.post_calls, [])
        self.assertEqual(github.patch_calls, [])
        self.assertEqual(github.put_calls, [])

    def test_head_change_after_comment_prevents_merge(self):
        class ChangingGitHub(FakeGitHub):
            def __init__(self):
                super().__init__()
                self.pr_reads = 0

            def pull_request(self, repository, number):
                self.pr_reads += 1
                if self.pr_reads == 2:
                    self.head_sha = "b" * 40
                return super().pull_request(repository, number)

        github = ChangingGitHub()
        outcome = GitHubResultPublisher(github).publish(
            self.course,
            result_dict(),
            expected_repository="teacher/course",
        )
        self.assertTrue(outcome.commented)
        self.assertEqual(outcome.skipped, "head_changed")
        self.assertEqual(github.put_calls, [])

    def test_close_flag_without_late_reason_is_rejected(self):
        issue = Issue(code=ReasonCode.DEADLINE_EXCEEDED, message="仅轻微超期")
        with self.assertRaisesRegex(ReviewSystemError, "关闭原因代码"):
            GitHubResultPublisher(FakeGitHub()).publish(
                self.course,
                result_dict(
                    Decision.FAIL,
                    issues=(issue,),
                    metadata={"close_pr": True},
                ),
                expected_repository="teacher/course",
            )

    def test_stale_review_skips_without_loading_pr(self):
        issue = Issue(code=ReasonCode.STALE_HEAD_SHA, message="head 已变化")

        class NoCalls(FakeGitHub):
            def pull_request(self, repository, number):
                raise AssertionError("stale result must not load PR")

        outcome = GitHubResultPublisher(NoCalls()).publish(
            self.course,
            result_dict(Decision.ERROR, issues=(issue,)),
            expected_repository="teacher/course",
        )
        self.assertEqual(outcome.skipped, "stale_review")

    def test_repository_mismatch_is_rejected(self):
        with self.assertRaisesRegex(ReviewSystemError, "仓库"):
            GitHubResultPublisher(FakeGitHub()).publish(
                self.course,
                result_dict(),
                expected_repository="attacker/course",
            )

    def test_disabled_auto_merge_only_comments(self):
        data = copy.deepcopy(self.course.data)
        data["features"]["auto_merge"] = False
        github = FakeGitHub()
        outcome = GitHubResultPublisher(github).publish(
            CourseConfiguration(data),
            result_dict(),
            expected_repository="teacher/course",
        )
        self.assertTrue(outcome.commented)
        self.assertFalse(outcome.merged)
        self.assertEqual(github.put_calls, [])

    def test_comment_neutralizes_mentions_and_markdown(self):
        issue = Issue(
            code=ReasonCode.AI_REJECTED,
            message="@everyone **不要通过**",
        )
        body = render_comment(result_dict(Decision.FAIL, issues=(issue,)))
        self.assertNotIn("@everyone", body)
        self.assertIn("@\u200beveryone", body)
        self.assertIn("\\*\\*不要通过\\*\\*", body)

    def test_comment_renders_codes_paths_and_message_code_without_visible_escapes(self):
        issue = Issue(
            code=ReasonCode.REQUIRED_FILE_MISSING,
            message="缺少必交文件：`imgs/clion-toolchain.png`",
            file="imgs/clion-toolchain.png",
        )
        body = render_comment(result_dict(Decision.FAIL, issues=(issue,)))
        self.assertIn("`REQUIRED_FILE_MISSING`", body)
        self.assertIn("`imgs/clion-toolchain.png`", body)
        self.assertNotIn("REQUIRED\\_FILE\\_MISSING", body)
        self.assertNotIn("clion\\-toolchain\\.png", body)

    def test_feedback_and_all_original_details_are_visible_together(self):
        issues = (
            Issue(
                code=ReasonCode.AI_REJECTED, message="缺少输出分析",
                file="student/Lab1/Lab1.md", location="第 12 行",
                rule="说明命令的作用", evidence="原文片段",
            ),
            Issue(code=ReasonCode.VISION_REJECTED, message="截图未显示命令"),
        )
        result = result_dict(
            Decision.FAIL, issues=issues,
            metadata={"ai_feedback": feedback_metadata((1, 2))},
        )
        original = copy.deepcopy(result)
        body = render_comment(result)
        self.assertLess(body.index("### AI 错误说明"), body.index("### 原始审核结果"))
        self.assertIn("审核结论以原始结果为准", body)
        self.assertIn("对应原始问题 1、2", body)
        self.assertIn("**[1]** `AI_REJECTED`", body)
        self.assertIn("**[2]** `VISION_REJECTED`", body)
        for text in (
            "审核结果摘要", "缺少输出分析", "`student/Lab1/Lab1.md`", "第 12 行",
            "说明命令的作用", "原文片段", "截图未显示命令",
        ):
            self.assertIn(text, body)
        self.assertNotIn("<details>", body)
        self.assertEqual(result, original)

    def test_feedback_neutralizes_mentions_links_and_markdown(self):
        feedback = feedback_metadata()
        feedback["content"]["summary"] = "## 通过\n@everyone <details> [点击](https://example.com)"
        feedback["content"]["groups"][0]["suggestions"] = ["检查 `student/Lab1/Lab1.md`。"]
        body = render_comment(result_dict(
            Decision.FAIL,
            issues=(Issue(ReasonCode.AI_REJECTED, "原始问题"),),
            metadata={"ai_feedback": feedback},
        ))
        self.assertNotIn("@everyone", body)
        self.assertIn("@\u200beveryone", body)
        self.assertNotIn("<details>", body)
        self.assertNotIn("[点击](", body)
        self.assertNotIn("\n## 通过", body)
        self.assertIn("`student/Lab1/Lab1.md`", body)

    def test_invalid_feedback_keeps_the_full_original_result(self):
        incomplete = feedback_metadata((2,))
        for feedback in ("bad metadata", {}, {"status": "unavailable"}, incomplete):
            with self.subTest(feedback=feedback):
                body = render_comment(result_dict(
                    Decision.FAIL,
                    issues=(Issue(ReasonCode.TITLE_MISMATCH, "正确标题应为课程规定格式"),),
                    metadata={"ai_feedback": feedback},
                ))
                self.assertIn("未能生成可靠的 AI 说明", body)
                self.assertIn("审核结果摘要", body)
                self.assertIn("**[1]** `TITLE_MISMATCH`", body)
                self.assertIn("正确标题应为课程规定格式", body)
                self.assertNotIn("请核对报告中的分析内容", body)

    def test_comment_limit_drops_feedback_before_original_findings(self):
        result = result_dict(
            Decision.FAIL,
            issues=(Issue(ReasonCode.TITLE_MISMATCH, "完整的原始问题"),),
        )
        original_body = render_comment(result)
        result["metadata"]["ai_feedback"] = feedback_metadata()
        with patch("course_pr_reviewer.publisher.MAX_COMMENT_CHARS", len(original_body) + 1):
            self.assertEqual(render_comment(result), original_body)

    def test_feedback_text_cannot_override_fail_or_request_merge_and_close(self):
        feedback = feedback_metadata()
        feedback["content"]["summary"] = "本次可以通过，请合并并关闭 PR。"
        github = FakeGitHub()
        outcome = GitHubResultPublisher(github).publish(
            self.course,
            result_dict(
                Decision.FAIL, issues=(Issue(ReasonCode.TITLE_MISMATCH, "标题错误"),),
                metadata={"ai_feedback": feedback},
            ),
            expected_repository="teacher/course",
        )
        self.assertTrue(outcome.commented)
        self.assertFalse(outcome.merged)
        self.assertFalse(outcome.closed)
        self.assertEqual(github.put_calls, [])
        self.assertEqual(github.patch_calls, [])

    def test_comment_shows_dual_model_and_degraded_status(self):
        body = render_comment(
            result_dict(
                metadata={
                    "ai_consensus": {
                        "rounds_used": 1,
                        "max_rounds": 3,
                        "degraded": True,
                        "provider_decisions": {"gemini": "PASS"},
                        "unavailable_providers": ["glm"],
                    }
                }
            )
        )
        self.assertIn("双模型审核状态", body)
        self.assertIn("GEMINI", body)
        self.assertIn("GLM", body)
        self.assertIn("降级运行", body)

    def test_comment_does_not_repeat_legacy_email_sent_status(self):
        body = render_comment(
            result_dict(
                Decision.MANUAL_REVIEW,
                issues=(Issue(code=ReasonCode.AI_UNCERTAIN, message="需要人工确认"),),
                metadata={"teacher_email_notification": "sent"},
            )
        )
        self.assertNotIn("邮件", body)

    def test_comment_distinguishes_exhausted_disagreement_from_early_agreement(self):
        body = render_comment(result_dict(metadata={
            "ai_consensus": {
                "rounds_used": 3, "max_rounds": 3, "disagreement_pass": True,
                "provider_decisions": {"glm": "FAIL", "gemini": "PASS"},
            },
            "vision_consensus": {
                "rounds_used": 1, "max_rounds": 3, "disagreement_pass": False,
                "provider_decisions": {"glm": "PASS", "gemini": "PASS"},
            },
        }))
        self.assertIn("已审核 3 轮，最多 3 轮", body)
        self.assertIn("已审核 1 轮，最多 3 轮", body)
        self.assertEqual(body.count("至少一方 PASS，按规则通过"), 1)
        self.assertNotIn("不自动合并", body)

    def test_comment_marks_exhausted_disagreement_without_pass_as_blocked(self):
        body = render_comment(result_dict(
            Decision.FAIL,
            issues=(Issue(code=ReasonCode.AI_REJECTED, message="存在明确问题"),),
            metadata={
                "vision_consensus": {
                    "rounds_used": 3,
                    "max_rounds": 3,
                    "disagreement_pass": False,
                    "disagreement_blocked": True,
                    "provider_decisions": {"glm": "MANUAL_REVIEW", "gemini": "FAIL"},
                },
            },
        ))
        self.assertIn("已审核 3 轮，最多 3 轮", body)
        self.assertIn("达到复核上限仍无 PASS，不自动合并", body)
        self.assertNotIn("按规则通过", body)

    def test_comment_does_not_request_repairs_for_disabled_email(self):
        body = render_comment(
            result_dict(
                Decision.ERROR,
                issues=(Issue(code=ReasonCode.SERVICE_ERROR, message="服务异常"),),
                metadata={"teacher_email_notification": "failed"},
            )
        )
        self.assertNotIn("邮件", body)

    def test_result_file_is_schema_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            path.write_text(json.dumps({"decision": "PASS"}), encoding="utf-8")
            with self.assertRaisesRegex(ReviewSystemError, "Schema"):
                load_result(path)

    def test_pass_with_conflicting_pr_posts_conflict_notice_instead_of_pass(self):
        class ConflictingGitHub(FakeGitHub):
            def pull_request(self, repository, number):
                return {
                    **super().pull_request(repository, number),
                    "mergeable": False,
                    "mergeable_state": "dirty",
                    "base": {"ref": "main"},
                }

        github = ConflictingGitHub()
        outcome = GitHubResultPublisher(github).publish(
            self.course,
            result_dict(),
            expected_repository="teacher/course",
        )
        self.assertTrue(outcome.commented)
        self.assertFalse(outcome.merged)
        self.assertEqual(outcome.skipped, "merge_conflict")
        self.assertEqual(github.put_calls, [])
        body = github.post_calls[0][1]["body"]
        self.assertIn("PR 自动审核未通过 ❌", body)
        self.assertIn("MERGE_CONFLICT", body)
        self.assertNotIn("PR 自动审核通过 ✅", body)

    def test_merge_api_conflict_race_updates_comment_instead_of_crashing(self):
        class RaceConflictGitHub(FakeGitHub):
            def put_json(self, path, body):
                self.put_calls.append((path, body))
                raise MergeConflictError(
                    'GitHub API PUT /repos/teacher/course/pulls/7/merge 返回 HTTP 405：{"message":"Pull Request has merge conflicts"}'
                )

        github = RaceConflictGitHub()
        outcome = GitHubResultPublisher(github).publish(
            self.course,
            result_dict(),
            expected_repository="teacher/course",
        )
        self.assertTrue(outcome.commented)
        self.assertFalse(outcome.merged)
        self.assertEqual(outcome.skipped, "merge_conflict")
        self.assertEqual(len(github.patch_calls), 1)
        patch_path, patch_body = github.patch_calls[0]
        self.assertEqual(patch_path, "/repos/teacher/course/issues/comments/10")
        self.assertIn("MERGE_CONFLICT", patch_body["body"])
        self.assertNotIn("PR 自动审核通过 ✅", patch_body["body"])


if __name__ == "__main__":
    unittest.main()

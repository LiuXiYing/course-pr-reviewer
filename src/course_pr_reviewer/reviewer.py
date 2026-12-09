"""Deterministic pull-request review rules."""

from __future__ import annotations

import datetime as dt
import io
import logging
import re
import string
import zipfile
from pathlib import PurePosixPath

from . import __version__
from .ai import BINARY_SUFFIXES, GlmAIReviewer
from .config import CourseConfiguration, Student, StudentRoster
from .exceptions import (
    ConfigurationError,
    ContentLimitExceeded,
    InvalidStudentImage,
    ReviewSystemError,
)
from .grading.runner import GradingContext, config_digest
from .models import Decision, Issue, ReasonCode, ReviewResult
from .path_utils import canonical_filename
from .report_checks import required_address_issues
from .review_time import review_time_context
from .snapshot import PullRequestSnapshot
from .template_metrics import check_template_metrics
from .vision import GlmVisionReviewer

TITLE_PATTERNS = {
    "student_id": r"(?P<student_id>[0-9]{10})",
    "student_name": r"(?P<student_name>.+?)",
    "student_identity": r"(?P<student_identity>.+?)",
    "assignment_id": r"(?P<assignment_id>[A-Za-z][A-Za-z0-9_-]{0,49})",
}

LOGGER = logging.getLogger(__name__)

# 从聊天工具或文档粘贴标题时，首尾可能带上肉眼不可见的字符。只清理这三个
# 已确认会造成“标题看起来一致却匹配失败”的字符，其他空白仍按精确匹配处理。
TITLE_EDGE_INVISIBLE_CHARS = "\u00a0\u200b\ufeff"


def _strip_invisible_title_edges(title: str) -> str:
    return title.strip(TITLE_EDGE_INVISIBLE_CHARS)


def _title_regex(template: str) -> re.Pattern[str]:
    parts: list[str] = []
    for literal, field_name, format_spec, conversion in string.Formatter().parse(
        template
    ):
        parts.append(re.escape(literal))
        if field_name:
            parts.append(TITLE_PATTERNS[field_name])
    return re.compile("^" + "".join(parts) + "$")


def _issue(code: ReasonCode, message: str, *, file: str | None = None) -> Issue:
    return Issue(code=code, message=message, file=file)


def _enabled_title_examples(course: CourseConfiguration, student: Student) -> str:
    enabled = [
        key for key, assignment in course.assignments.items()
        if assignment.get("enabled", True)
    ]
    if not enabled:
        return "当前没有已启用的作业，请联系教师确认。"
    examples = "、".join(
        f"`{course.expected_title(student, key)}`" for key in enabled[:3]
    )
    return f"已启用作业的标题示例：{examples}。请按本次实际提交的作业选择编号。"


def _configured_assignment_for_path(
    course: CourseConfiguration, student: Student, filename: str
) -> str | None:
    for assignment_id in course.assignments:
        prefix = course.expected_submission_dir(student, assignment_id) + "/"
        if canonical_filename(filename).startswith(canonical_filename(prefix)):
            return assignment_id
    return None


def _already_merged_issue(
    course: CourseConfiguration,
    student: Student,
    assignment_id: str,
    snapshot: PullRequestSnapshot,
    github,
) -> Issue | None:
    """标题里已确认的作业编号，是否已经在目标分支上合并过。

    只查这个学生这个作业的提交目录：目录存在就说明这份作业此前已经合并，本次
    PR 是重复提交。缺少 GitHub 客户端或基础分支 SHA、以及查询失败时都不下结论，
    交回正常审核——宁可多审一份重复提交，也不能误关学生的 PR。
    """
    if github is None or snapshot.base_sha is None:
        return None
    directory = course.expected_submission_dir(student, assignment_id)
    try:
        present = github.path_present(
            snapshot.repository, directory, snapshot.base_sha
        )
    except ReviewSystemError as exc:
        LOGGER.warning("重复提交检查未完成（%s）", type(exc).__name__)
        return None
    if present is not True:
        # 只有明确的“存在”才算已合并：其他返回值都当作无法确认，交回正常审核，
        # 宁可多审一份重复提交，也不能误关学生的 PR。
        return None
    return _issue(
        ReasonCode.ALREADY_MERGED_CLOSE_REQUIRED,
        f"目标分支（`{snapshot.base_sha[:12]}`）上已经有 {directory}/ 这个目录："
        f"本次 {assignment_id} 作业此前已经合并，本 PR 是重复提交，不再重复审核。"
        "如需修改或补交，请先联系教师确认。",
    )


def _required_file_issues(assignment: dict, submitted: set[str]) -> list[Issue]:
    issues: list[Issue] = []
    allowed: set[str] = set()
    canonical_submitted = {canonical_filename(path) for path in submitted}
    for requirement in assignment["required_files"]:
        alternatives = (
            [requirement] if isinstance(requirement, str) else requirement["one_of"]
        )
        allowed.update(alternatives)
        canonical_alternatives = {
            canonical_filename(path) for path in alternatives
        }
        if not canonical_submitted.intersection(canonical_alternatives):
            label = " 或 ".join(f"`{name}`" for name in alternatives)
            issues.append(
                _issue(ReasonCode.REQUIRED_FILE_MISSING, f"缺少必交文件：{label}")
            )

    if not assignment.get("allow_extra_files", False):
        canonical_allowed = {canonical_filename(path) for path in allowed}
        for extra in sorted(
            path
            for path in submitted
            if canonical_filename(path) not in canonical_allowed
        ):
            issues.append(
                _issue(
                    ReasonCode.EXTRA_FILE,
                    f"文件不在本次作业的允许列表中：`{extra}`",
                    file=extra,
                )
            )
    return issues


def _report_content_issues(
    course: CourseConfiguration,
    assignment: dict,
    snapshot: PullRequestSnapshot,
    expected_prefix: str,
    github,
) -> list[Issue]:
    minimum = assignment.get("min_nonempty_lines", 0)
    address_requirements = assignment.get("required_address_cells", [])
    if minimum <= 0 and not address_requirements:
        return []
    max_bytes = course.ai.get("max_file_bytes", 200_000)
    issues: list[Issue] = []
    for changed in snapshot.files:
        if changed.status == "removed" or not changed.filename.startswith(
            expected_prefix
        ):
            continue
        relative = changed.filename[len(expected_prefix):]
        required_addresses = [
            entry for entry in address_requirements
            if canonical_filename(entry["file"]) == canonical_filename(relative)
        ]
        if minimum <= 0 and not required_addresses:
            continue
        content = changed.content
        if content is None:
            # Content is loaded lazily; fetch it here only for text files so the
            # preflight can judge them. Binary files stay with the vision stage.
            if (
                github is None
                or changed.blob_sha is None
                or PurePosixPath(changed.filename).suffix.casefold()
                in BINARY_SUFFIXES
            ):
                if required_addresses:
                    raise ReviewSystemError(f"无法读取必填地址检查文件：{changed.filename}")
                continue
            try:
                content = github.text_blob(
                    snapshot.repository,
                    changed.blob_sha,
                    max_bytes=max_bytes,
                )
            except (ContentLimitExceeded, ReviewSystemError):
                if required_addresses:
                    raise
                # Load failures are surfaced by the AI stage with proper messages.
                continue
        if content is None:
            if required_addresses:
                raise ReviewSystemError(f"无法读取必填地址检查文件：{changed.filename}")
            continue
        if required_addresses:
            issues.extend(required_address_issues(
                content, required_addresses, changed.filename,
            ))
        nonempty_lines = sum(
            1 for line in content.splitlines() if line.strip()
        )
        if nonempty_lines >= minimum:
            continue
        if not content.strip():
            detail = (
                f"`{relative}` 是空文件（0 字节），没有可审核的实验内容；"
                "请确认报告已保存并完整提交。"
            )
        else:
            detail = (
                f"`{relative}` 的非空内容仅 {nonempty_lines} 行，"
                f"少于要求的 {minimum} 行，报告明显不完整。"
            )
        issues.append(
            _issue(ReasonCode.CONTENT_TOO_SHORT, detail, file=changed.filename)
        )
    return issues


def _format_byte_limit(limit: int) -> str:
    if limit % (1024 * 1024) == 0:
        return f"{limit // (1024 * 1024)} MiB"
    if limit >= 1024 * 1024:
        return f"{limit / (1024 * 1024):.2f} MiB（{limit} 字节）"
    if limit % 1024 == 0:
        return f"{limit // 1024} KiB"
    return f"{limit} 字节"


def _file_size_and_archive_issues(
    assignment: dict,
    snapshot: PullRequestSnapshot,
    expected_prefix: str,
    github,
) -> list[Issue]:
    max_file_bytes = assignment.get("max_file_bytes")
    issues: list[Issue] = []
    canonical_prefix = canonical_filename(expected_prefix)
    for changed in snapshot.files:
        if changed.status == "removed" or not canonical_filename(
            changed.filename
        ).startswith(canonical_prefix):
            continue
        relative = changed.filename[len(expected_prefix) :]
        is_zip = PurePosixPath(changed.filename).suffix.casefold() == ".zip"
        if max_file_bytes is None and not is_zip:
            continue
        limit = int(max_file_bytes) if max_file_bytes is not None else 104_857_600
        raw: bytes | None = None
        if changed.content is not None and not is_zip:
            raw = changed.content.encode("utf-8")
        elif github is not None:
            if changed.blob_sha is None:
                raise ReviewSystemError(
                    f"无法获取 `{changed.filename}` 的 blob SHA，无法校验文件大小与格式"
                )
            try:
                raw = github.blob_bytes(
                    snapshot.repository, changed.blob_sha, max_bytes=limit
                )
            except ContentLimitExceeded:
                issues.append(
                    _issue(
                        ReasonCode.INVALID_FILE,
                        f"`{relative}` 文件大小超过本次作业上限（最大 {_format_byte_limit(limit)}），"
                        "请压缩文件或移除无关内容后重新提交。",
                        file=changed.filename,
                    )
                )
                continue
        elif changed.content is not None:
            raw = changed.content.encode("utf-8")
        if raw is None:
            continue
        if len(raw) > limit:
            issues.append(
                _issue(
                    ReasonCode.INVALID_FILE,
                    f"`{relative}` 文件大小超过本次作业上限（最大 {_format_byte_limit(limit)}），"
                    "请压缩文件或移除无关内容后重新提交。",
                    file=changed.filename,
                )
            )
            continue
        if len(raw) == 0:
            issues.append(
                _issue(
                    ReasonCode.INVALID_FILE,
                    f"`{relative}` 是空文件（0 字节），请确认文件完整后重新提交。",
                    file=changed.filename,
                )
            )
            continue
        if is_zip:
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                    has_file = any(not info.is_dir() for info in archive.infolist())
            except (zipfile.BadZipFile, zipfile.LargeZipFile):
                issues.append(
                    _issue(
                        ReasonCode.INVALID_FILE,
                        f"`{relative}` 不是有效的 ZIP 压缩包（文件损坏或并非标准 `.zip` 格式），"
                        "请重新打包后提交。",
                        file=changed.filename,
                    )
                )
                continue
            if not has_file:
                issues.append(
                    _issue(
                        ReasonCode.INVALID_FILE,
                        f"`{relative}` 是空压缩包（不包含任何文件），"
                        "请确认已将所需文件打入压缩包后重新提交。",
                        file=changed.filename,
                    )
                )
    return issues


def _with_defaults(course: CourseConfiguration, assignment: dict) -> dict:
    merged = dict(course.data.get("defaults", {}))
    merged.update(assignment)
    return merged


def _late_deadline_issues(
    course: CourseConfiguration,
    assignment: dict,
    snapshot: PullRequestSnapshot,
    *,
    close_allowed: bool,
    metadata: dict,
) -> list[Issue]:
    """截止时间判定：整条流水线的最后一步。

    只负责把超时描述清楚，并写入 ``late_seconds`` / ``close_pr`` 元数据；
    内容结论由调用方保留，超时只作为补充说明追加在后面。

    ``close_allowed`` 为假时不产出 ``LATE_PR_CLOSE_REQUIRED``：该原因代码会驱动
    发布环节关闭 PR，只有最终决策确定是 FAIL 时才能给出，否则发布环节会因
    决策与原因代码不匹配而报错。
    """
    deadline = dt.datetime.fromisoformat(assignment["deadline"])
    if snapshot.event_at <= deadline:
        return []
    late_by = snapshot.event_at - deadline
    metadata["late_seconds"] = int(late_by.total_seconds())
    hours = int(late_by.total_seconds() // 3600)
    close_after_days = assignment.get("late_close_after_days", 7)
    close_required = (
        close_allowed
        and course.feature_enabled("close_late_pr")
        and late_by >= dt.timedelta(days=close_after_days)
    )
    message = f"本次 PR 最后一次推送时间晚于截止时间 {hours} 小时"
    if close_required:
        metadata["close_pr"] = True
        message += f"；超过 {close_after_days} 天关闭阈值"
    return [
        _issue(
            (
                ReasonCode.LATE_PR_CLOSE_REQUIRED
                if close_required
                else ReasonCode.DEADLINE_EXCEEDED
            ),
            message,
        )
    ]


def _attach_late(
    result: ReviewResult, late_issues: list[Issue]
) -> ReviewResult:
    """把超时结论追加到内容结论之后，内容结论本身保持不变。"""
    if not late_issues:
        return result
    return ReviewResult(
        decision=result.decision,
        summary=result.summary,
        issues=result.issues + tuple(late_issues),
        confidence=result.confidence,
        metadata=result.metadata,
    )


def review_pull_request(
    course: CourseConfiguration,
    roster: StudentRoster,
    snapshot: PullRequestSnapshot,
    ai_reviewer: GlmAIReviewer | None = None,
    vision_reviewer: GlmVisionReviewer | None = None,
    github=None,
    grade_store=None,
    workflow_run_id: int | None = None,
) -> ReviewResult:
    metadata = {
        "course": course.name,
        "repository": snapshot.repository,
        "pr_number": snapshot.number,
        "head_sha": snapshot.current_head_sha,
        "reviewer_version": __version__,
        "review_time": review_time_context(course, snapshot),
    }

    if snapshot.captured_head_sha != snapshot.current_head_sha:
        return ReviewResult(
            decision=Decision.ERROR,
            summary="PR 在信息收集后又发生了更新，本次审核作废。",
            issues=(
                _issue(
                    ReasonCode.STALE_HEAD_SHA,
                    f"采集 SHA {snapshot.captured_head_sha} 与当前 SHA {snapshot.current_head_sha} 不一致",
                ),
            ),
            metadata=metadata,
        )

    student = roster.find_by_github(snapshot.author_login)
    if student is None:
        return ReviewResult(
            decision=Decision.MANUAL_REVIEW,
            summary="PR 作者尚未登记在学生名单中。",
            issues=(
                _issue(
                    ReasonCode.UNKNOWN_GITHUB_USER,
                    f"未登记 GitHub 账号：{snapshot.author_login}",
                ),
            ),
            metadata=metadata,
        )
    if not student.active:
        return ReviewResult(
            decision=Decision.MANUAL_REVIEW,
            summary="PR 作者的学生记录已停用。",
            issues=(
                _issue(
                    ReasonCode.INACTIVE_STUDENT,
                    f"学生 {student.identity} 的账号映射已停用",
                ),
            ),
            metadata=metadata,
        )

    title_template = course.data["course"].get(
        "title_template", "[{student_id}{student_name}]{assignment_id}作业提交"
    )
    title = _strip_invisible_title_edges(snapshot.title)
    match = _title_regex(title_template).fullmatch(title)
    if not match:
        missing_assignment = title == course.expected_title(student, "")
        detail = "标题缺少作业编号。" if missing_assignment else ""
        return ReviewResult(
            decision=Decision.FAIL,
            summary="PR 标题不符合课程规范。",
            issues=(
                _issue(
                    ReasonCode.TITLE_MISMATCH,
                    f"{detail}当前标题：`{title}`；要求格式：`{title_template}`。"
                    + _enabled_title_examples(course, student),
                ),
            ),
            metadata=metadata,
        )

    fields = match.groupdict()
    identity_matches = (
        fields.get("student_identity") == student.identity
        if fields.get("student_identity") is not None
        else fields.get("student_id") == student.student_id
        and fields.get("student_name") == student.name
    )
    if not identity_matches:
        return ReviewResult(
            decision=Decision.FAIL,
            summary="PR 标题中的学生身份与 GitHub 账号映射不一致。",
            issues=(
                _issue(
                    ReasonCode.IDENTITY_MISMATCH,
                    f"账号 {snapshot.author_login} 应使用身份 {student.identity}",
                ),
            ),
            metadata=metadata,
        )

    assignment_id = fields["assignment_id"]
    assignment = course.assignment(assignment_id)
    if assignment is None:
        case_matches = [
            key for key in course.assignments
            if key.casefold() == assignment_id.casefold()
        ]
        if len(case_matches) == 1:
            canonical_id = case_matches[0]
            if course.assignments[canonical_id].get("enabled", True):
                expected_title = course.expected_title(student, canonical_id)
                return ReviewResult(
                    decision=Decision.FAIL,
                    summary="PR 标题中的作业编号大小写不正确。",
                    issues=(
                        _issue(
                            ReasonCode.TITLE_MISMATCH,
                            f"作业编号区分大小写：当前为 `{assignment_id}`，"
                            f"应为 `{canonical_id}`。正确标题应为：`{expected_title}`",
                        ),
                    ),
                    metadata=metadata,
                )
            message = (
                f"标题中的 `{assignment_id}` 与配置的 `{canonical_id}` 大小写不同，"
                f"且作业 `{canonical_id}` 尚未启用，请联系教师确认开放时间。"
            )
        elif case_matches:
            message = (
                f"作业 `{assignment_id}` 未配置，且存在多个仅大小写不同的候选编号。"
                + _enabled_title_examples(course, student)
            )
        else:
            message = (
                f"作业 `{assignment_id}` 未配置。"
                + _enabled_title_examples(course, student)
            )
        return ReviewResult(
            decision=Decision.FAIL,
            summary="PR 标题中的作业未配置或未启用。",
            issues=(
                _issue(ReasonCode.ASSIGNMENT_NOT_CONFIGURED, message),
            ),
            metadata=metadata,
        )
    if not assignment.get("enabled", True):
        return ReviewResult(
            decision=Decision.FAIL,
            summary="PR 标题中的作业尚未启用。",
            issues=(
                _issue(
                    ReasonCode.ASSIGNMENT_NOT_CONFIGURED,
                    f"作业 `{assignment_id}` 已配置但未启用，请联系教师确认开放时间。",
                ),
            ),
            metadata=metadata,
        )
    metadata["assignment_id"] = assignment_id
    metadata["student_id"] = student.student_id
    metadata["github_login"] = student.github
    metadata["review_time"] = review_time_context(course, snapshot, assignment_id)
    expected_title = course.expected_title(student, assignment_id)
    if title != expected_title:
        return ReviewResult(
            decision=Decision.FAIL,
            summary="PR 标题不是根据学生名单生成的精确标题。",
            issues=(
                _issue(ReasonCode.TITLE_MISMATCH, f"正确标题应为：`{expected_title}`"),
            ),
            metadata=metadata,
        )

    assignment = _with_defaults(course, assignment)

    # 评分上下文：内容审核决定 review_decision，这里只决定 grade_decision。
    # 有它的作业，迟交不再是 FAIL 条件；没有它的旧配置完全保持原语义。
    grading_context: GradingContext | None = None
    if course.grading_enabled and course.grade_mode(assignment_id):
        grading_context = GradingContext(
            course=course,
            assignment_id=assignment_id,
            assignment=assignment,
            student=student,
            snapshot=snapshot,
            github=github,
            store=grade_store,
            workflow_run_id=workflow_run_id,
        )
        try:
            metadata["grading"] = grading_context.preliminary().decision.to_dict()
        except (ReviewSystemError, ValueError) as exc:
            return ReviewResult(
                decision=Decision.ERROR,
                summary="评分配置无法执行，已暂停自动合并与记分。",
                issues=(_issue(ReasonCode.CONFIG_ERROR, str(exc)),),
                metadata=metadata,
            )

    def _deadline_issues(close_allowed: bool) -> list[Issue]:
        """截止时间结论：legacy/tiered 模式只在成绩里体现；strict 或未启用评分时超时即拒绝。"""
        if grading_context is not None and grading_context.mode != "strict":
            return []
        return _late_deadline_issues(
            course, assignment, snapshot, close_allowed=close_allowed, metadata=metadata
        )

    if not snapshot.files:
        return _attach_late(
            ReviewResult(
                decision=Decision.FAIL,
                summary="PR 不包含任何文件变更。",
                issues=(_issue(ReasonCode.NO_FILES_CHANGED, "未检测到变更文件"),),
                metadata=metadata,
            ),
            _deadline_issues(True),
        )

    # 标题里的作业编号已经确认，先查这份作业是不是已经合并过：是的话没有审核的
    # 必要，直接说明是重复提交并关闭 PR（不需要再看文件和截止时间）。
    merged_issue = _already_merged_issue(
        course, student, assignment_id, snapshot, github
    )
    if merged_issue is not None:
        metadata["close_pr"] = True
        return ReviewResult(
            decision=Decision.FAIL,
            summary=(
                f"标题中的 {assignment_id} 作业已经合并到目标分支，"
                "本 PR 属于重复提交，不再审核，已自动关闭。"
            ),
            issues=(merged_issue,),
            metadata=metadata,
        )

    if snapshot.has_merge_conflict:
        target_branch = snapshot.base_ref or "main"
        return _attach_late(
            ReviewResult(
                decision=Decision.FAIL,
                summary=(
                    f"当前 PR 与目标分支 `{target_branch}` 存在合并冲突，无法自动合并；"
                    "已暂停后续内容审核。"
                ),
                issues=(
                    _issue(
                        ReasonCode.MERGE_CONFLICT,
                        f"当前 PR 与目标分支 `{target_branch}` 存在合并冲突"
                        "（常见原因：未基于最新主分支创建分支，或此前提交历史中删改过同名文件）。"
                        f"请先在本地同步最新的 `{target_branch}` 分支并解决冲突，"
                        "确认保留本次作业文件后重新提交推送。",
                    ),
                ),
                metadata=metadata,
            ),
            _deadline_issues(True),
        )

    expected_dir = course.expected_submission_dir(student, assignment_id)
    expected_prefix = expected_dir + "/"
    canonical_expected_prefix = canonical_filename(expected_prefix)
    assignment_order = list(course.assignments)
    current_index = assignment_order.index(assignment_id)
    submitted: set[str] = set()
    issues: list[Issue] = []

    for changed in snapshot.files:
        if changed.status == "removed":
            issues.append(
                _issue(ReasonCode.FILE_DELETED, "不允许删除文件", file=changed.filename)
            )
        if changed.status == "renamed" or changed.previous_filename:
            issues.append(
                _issue(
                    ReasonCode.FILE_RENAMED, "不允许重命名文件", file=changed.filename
                )
            )

        if not canonical_filename(changed.filename).startswith(
            canonical_expected_prefix
        ):
            path_assignment = _configured_assignment_for_path(
                course, student, changed.filename
            )
            if (
                path_assignment
                and assignment_order.index(path_assignment) < current_index
            ):
                issues.append(
                    _issue(
                        ReasonCode.OLD_ASSIGNMENT_MODIFIED,
                        "不允许在新作业 PR 中修改旧作业",
                        file=changed.filename,
                    )
                )
            else:
                issues.append(
                    _issue(
                        ReasonCode.PATH_OUT_OF_SCOPE,
                        f"只允许修改 `{expected_prefix}` 下的文件",
                        file=changed.filename,
                    )
                )
            continue

        if changed.status != "removed":
            relative = changed.filename[len(expected_prefix) :]
            submitted.add(relative)

    issues.extend(_required_file_issues(assignment, submitted))
    issues.extend(
        _report_content_issues(course, assignment, snapshot, expected_prefix, github)
    )
    try:
        issues.extend(
            _file_size_and_archive_issues(assignment, snapshot, expected_prefix, github)
        )
    except ReviewSystemError as exc:
        return ReviewResult(
            decision=Decision.ERROR,
            summary="文件大小或压缩包完整性检查未能完成，已暂停自动合并。",
            issues=(_issue(ReasonCode.SERVICE_ERROR, str(exc)),),
            metadata=metadata,
        )

    if issues:
        return _attach_late(
            ReviewResult(
                decision=Decision.FAIL,
                summary=f"确定性审核发现 {len(issues)} 个问题。",
                issues=tuple(issues),
                metadata=metadata,
            ),
            _deadline_issues(True),
        )

    # Only explicitly opted-in assignments execute this gate. Never inherit it
    # from defaults or change existing AI/consensus policies for other courses.
    try:
        metric_issues, metric_metadata = check_template_metrics(
            course.assignments[assignment_id], snapshot, expected_prefix, github,
        )
    except (ConfigurationError, ReviewSystemError) as exc:
        return ReviewResult(
            decision=Decision.ERROR,
            summary="模板数量检查未能完成，已暂停自动合并。",
            issues=(_issue(
                ReasonCode.CONFIG_ERROR if isinstance(exc, ConfigurationError) else ReasonCode.SERVICE_ERROR,
                str(exc),
            ),),
            metadata=metadata,
        )
    if metric_metadata:
        metadata["template_metrics"] = metric_metadata
    if metric_issues:
        return _attach_late(
            ReviewResult(
                decision=Decision.FAIL,
                summary="模板数量检查未通过；后续 AI 文本和图片审核未执行。",
                issues=tuple(metric_issues), metadata=metadata,
            ),
            _deadline_issues(True),
        )

    # 内容审核（AI 文本、图片）的结论先记录，不在这里返回：截止时间判定排在最后，
    # 超时只作为附加结论附到最终结论上，不参与内容判定。
    content_result: ReviewResult | None = None

    if course.assignment_feature_enabled(assignment_id, "ai_review"):
        if ai_reviewer is None:
            content_result = ReviewResult(
                decision=Decision.ERROR,
                summary="已启用 AI 审核，但所选 AI 审核器未正确配置。",
                issues=(
                    _issue(
                        ReasonCode.SERVICE_ERROR,
                        "缺少 "
                        + "、".join(
                            provider["provider"]
                            for provider in course.ai_providers
                        )
                        + " 所需 API Key 或审核器初始化失败",
                    ),
                ),
                metadata=metadata,
            )
        else:
            try:
                ai_outcome = ai_reviewer.review(course, assignment_id, snapshot)
            except ReviewSystemError as exc:
                content_result = ReviewResult(
                    decision=Decision.ERROR,
                    summary="AI 内容审核无法可靠完成。",
                    issues=(_issue(ReasonCode.SERVICE_ERROR, str(exc)),),
                    metadata=metadata,
                )
            else:
                metadata["ai_provider"] = course.ai["provider"]
                metadata["ai_model"] = course.ai["model"]
                metadata["ai_providers"] = [
                    settings["provider"] for settings in course.ai_providers
                ]
                metadata["ai_models"] = {
                    settings["provider"]: settings["model"]
                    for settings in course.ai_providers
                }
                metadata.update(
                    {f"ai_{key}": value for key, value in ai_outcome.metadata.items()}
                )
                if ai_outcome.confidence is not None:
                    metadata["ai_confidence"] = ai_outcome.confidence
                if ai_outcome.decision is not Decision.PASS:
                    content_result = ReviewResult(
                        decision=ai_outcome.decision,
                        summary=ai_outcome.summary,
                        issues=ai_outcome.issues,
                        confidence=ai_outcome.confidence,
                        metadata=metadata,
                    )

    if content_result is None and course.assignment_feature_enabled(
        assignment_id, "vision_review"
    ):
        if vision_reviewer is None:
            content_result = ReviewResult(
                decision=Decision.ERROR,
                summary="已启用图片审核，但所选图片审核器未正确配置。",
                issues=(
                    _issue(
                        ReasonCode.SERVICE_ERROR,
                        "缺少 "
                        + "、".join(
                            provider["provider"]
                            for provider in course.vision_providers
                        )
                        + " 所需 API Key、GitHub Token "
                        "或图片审核器初始化失败",
                    ),
                ),
                metadata=metadata,
            )
        else:
            try:
                vision_outcome = vision_reviewer.review(
                    course, assignment_id, snapshot, expected_dir
                )
            except InvalidStudentImage as exc:
                content_result = ReviewResult(
                    decision=Decision.FAIL,
                    summary="提交的图片文件无效或超过安全限制。",
                    issues=(_issue(ReasonCode.INVALID_FILE, str(exc)),),
                    metadata=metadata,
                )
            except ReviewSystemError as exc:
                content_result = ReviewResult(
                    decision=Decision.ERROR,
                    summary="OCR 或 AI 图片审核无法可靠完成。",
                    issues=(_issue(ReasonCode.SERVICE_ERROR, str(exc)),),
                    metadata=metadata,
                )
            else:
                metadata["vision_provider"] = course.vision["provider"]
                metadata["vision_model"] = course.vision["model"]
                metadata["vision_providers"] = [
                    settings["provider"] for settings in course.vision_providers
                ]
                metadata["vision_models"] = {
                    settings["provider"]: settings["model"]
                    for settings in course.vision_providers
                }
                metadata.update(
                    {
                        f"vision_{key}": value
                        for key, value in vision_outcome.metadata.items()
                    }
                )
                if vision_outcome.confidence is not None:
                    metadata["vision_confidence"] = vision_outcome.confidence
                if vision_outcome.decision is not Decision.PASS:
                    content_result = ReviewResult(
                        decision=vision_outcome.decision,
                        summary=vision_outcome.summary,
                        issues=vision_outcome.issues,
                        confidence=vision_outcome.confidence,
                        metadata=metadata,
                    )

    # 截止时间判定放在最后一步：内容已经审完，超时不再是短路条件。
    if content_result is not None:
        return _attach_late(
            content_result,
            _deadline_issues(content_result.decision is Decision.FAIL),
        )

    late_issues = _deadline_issues(True)
    if late_issues:
        # 内容没有任何问题，只因为超时才未通过：必须说清楚，避免学生以为作业内容不合格。
        return ReviewResult(
            decision=Decision.FAIL,
            summary=(
                "作业内容审核已全部通过，本次提交的唯一问题是晚于截止时间。"
                if late_issues[0].code is ReasonCode.DEADLINE_EXCEEDED
                else "作业内容审核已全部通过，但提交时间已超过截止时间与关闭阈值，"
                "将按课程规则关闭该 PR。"
            ),
            issues=tuple(late_issues),
            metadata=metadata,
        )

    if grading_context is not None:
        try:
            outcome = grading_context.finalise()
        except (ReviewSystemError, ValueError) as exc:
            return ReviewResult(
                decision=Decision.ERROR,
                summary="成绩记录未能完成，已暂停自动合并；系统可重试。",
                issues=(_issue(ReasonCode.SERVICE_ERROR, str(exc)),),
                metadata=metadata,
            )
        grading_metadata = outcome.decision.to_dict()
        if outcome.claim_status:
            grading_metadata["claim_status"] = outcome.claim_status
        if outcome.claim_written:
            grading_metadata["claim_written"] = True
        if outcome.claim_event_at:
            grading_metadata["claim_event_at"] = outcome.claim_event_at
        metadata["grading"] = grading_metadata
        grading_metadata["config_sha256"] = config_digest(course)
        if workflow_run_id is not None:
            grading_metadata["workflow_run_id"] = workflow_run_id
        if outcome.blocking_issue is not None:
            code, message = outcome.blocking_issue
            summary = (
                "作业内容审核已全部通过，本次提交的唯一问题是晚于截止时间。"
                if code == ReasonCode.DEADLINE_EXCEEDED.value
                else "本次提交晚于课程最终收件截止时间，不再计分。"
            )
            return ReviewResult(
                decision=Decision.FAIL,
                summary=summary,
                issues=(_issue(ReasonCode(code), message),),
                metadata=metadata,
            )
        return ReviewResult(
            decision=Decision.PASS,
            summary=(
                "账号、标题、文件范围、必交文件、head SHA 和已启用的内容审核均已通过。"
                f"{outcome.decision.explanation}"
            ),
            metadata=metadata,
        )

    return ReviewResult(
        decision=Decision.PASS,
        summary=(
            "账号、标题、文件范围、必交文件、截止时间、head SHA 和已启用的内容审核均已通过。"
        ),
        metadata=metadata,
    )

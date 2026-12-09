"""Load and semantically validate course and student YAML files."""

from __future__ import annotations

import datetime as dt
import string
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from jsonschema import Draft202012Validator, FormatChecker

from .exceptions import ConfigurationError
from .grading.schema import validate_grading


@dataclass(frozen=True)
class Student:
    student_id: str
    name: str
    github: str
    class_name: str | None = None
    active: bool = True

    @property
    def identity(self) -> str:
        return f"{self.student_id}{self.name}"


@dataclass(frozen=True)
class StudentRoster:
    by_student_id: dict[str, Student]
    by_github: dict[str, Student]

    def find_by_github(self, login: str) -> Student | None:
        return self.by_github.get(login.casefold())


@dataclass(frozen=True)
class CourseConfiguration:
    data: dict[str, Any]
    grading_settings: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        # A configuration built directly from a dict (tests, tools) must behave
        # like one loaded from disk, otherwise grading silently switches off.
        if self.grading_settings is None:
            settings = validate_grading(self.data)
            if settings is not None:
                object.__setattr__(self, "grading_settings", settings)

    @property
    def name(self) -> str:
        return self.data["course"]["name"]

    @property
    def timezone(self) -> str:
        return self.data["course"]["timezone"]

    @property
    def assignments(self) -> dict[str, dict[str, Any]]:
        return self.data["assignments"]

    @property
    def ai(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "provider": "glm",
            "model": "glm-4.7-flash",
            "min_confidence": 0.8,
            "timeout_seconds": 60,
            "max_attempts": 3,
            "max_file_bytes": 200_000,
            "max_total_bytes": 500_000,
            "max_output_tokens": 2048,
        }
        configured = self.data.get("ai", {})
        defaults.update(
            {
                key: value
                for key, value in configured.items()
                if key not in {"providers", "consensus_rounds"}
            }
        )
        providers = configured.get("providers")
        if providers:
            defaults.update(providers[0])
        return defaults

    @property
    def ai_providers(self) -> tuple[dict[str, Any], ...]:
        configured = self.data.get("ai", {})
        providers = configured.get("providers")
        if not providers:
            return (self.ai,)
        common = {
            key: value
            for key, value in self.ai.items()
            if key not in {"provider", "model"}
        }
        return tuple({**common, **provider} for provider in providers)

    @property
    def ai_consensus_rounds(self) -> int:
        default = 3 if len(self.ai_providers) == 2 else 1
        return int(self.data.get("ai", {}).get("consensus_rounds", default))

    @property
    def feedback(self) -> dict[str, Any]:
        defaults = {
            "timeout_seconds": 20,
            "max_input_bytes": 100_000,
            "max_output_tokens": 2048,
        }
        defaults.update(self.data.get("feedback", {}))
        return defaults

    @property
    def ocr(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "detection_model": "PP-OCRv6_small_det",
            "recognition_model": "PP-OCRv6_small_rec",
            "min_line_confidence": 0.65,
            "max_text_chars": 20_000,
        }
        defaults.update(self.data.get("ocr", {}))
        return defaults

    @property
    def vision(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "provider": "glm",
            "model": "glm-4.6v-flash",
            "min_confidence": 0.85,
            "fail_confidence": 0.9,
            "timeout_seconds": 90,
            "max_attempts": 3,
            "max_images": 6,
            "max_image_bytes": 5_000_000,
            "max_total_bytes": 12_000_000,
            "max_pixels": 25_000_000,
            "max_side": 4096,
            "max_output_tokens": 2048,
        }
        configured = self.data.get("vision", {})
        defaults.update(
            {
                key: value
                for key, value in configured.items()
                if key not in {"providers", "consensus_rounds"}
            }
        )
        providers = configured.get("providers")
        if providers:
            defaults.update(providers[0])
        return defaults

    @property
    def vision_providers(self) -> tuple[dict[str, Any], ...]:
        configured = self.data.get("vision", {})
        providers = configured.get("providers")
        if not providers:
            return (self.vision,)
        common = {
            key: value
            for key, value in self.vision.items()
            if key not in {"provider", "model"}
        }
        return tuple({**common, **provider} for provider in providers)

    @property
    def vision_consensus_rounds(self) -> int:
        default = 3 if len(self.vision_providers) == 2 else 1
        return int(self.data.get("vision", {}).get("consensus_rounds", default))

    def assignment(self, assignment_id: str) -> dict[str, Any] | None:
        return self.assignments.get(assignment_id)

    def feature_enabled(self, name: str) -> bool:
        return bool(self.data.get("features", {}).get(name, False))

    def assignment_feature_enabled(self, assignment_id: str, name: str) -> bool:
        assignment = self.assignments[assignment_id]
        return bool(assignment.get(name, self.feature_enabled(name)))

    def expected_title(self, student: Student, assignment_id: str) -> str:
        template = self.data["course"].get(
            "title_template", "[{student_id}{student_name}]{assignment_id}作业提交"
        )
        return template.format(
            student_id=student.student_id,
            student_name=student.name,
            student_identity=student.identity,
            assignment_id=assignment_id,
        )

    def expected_submission_dir(self, student: Student, assignment_id: str) -> str:
        template = self.data["course"].get(
            "submission_path_template", "{student_id}{student_name}/{assignment_id}"
        )
        return template.format(
            student_id=student.student_id,
            student_name=student.name,
            student_identity=student.identity,
            assignment_id=assignment_id,
        ).strip("/")

    @property
    def grading_enabled(self) -> bool:
        return self.grading is not None

    @property
    def grading(self) -> dict[str, Any] | None:
        return self.grading_settings

    @property
    def grading_branch(self) -> str:
        settings = self.grading or {}
        return str(settings.get("storage", {}).get("branch", "grades"))

    @property
    def grading_policy_version(self) -> str:
        settings = self.grading or {}
        return str(settings.get("policy_version", ""))

    @property
    def final_accept_at(self) -> dt.datetime | None:
        raw = self.data["course"].get("final_accept_at")
        if not raw:
            return None
        return dt.datetime.fromisoformat(raw)

    def grade_mode(self, assignment_id: str) -> str | None:
        assignment = self.assignment(assignment_id) or {}
        block = assignment.get("grading")
        if not isinstance(block, dict):
            return None
        mode = block.get("mode")
        return mode if isinstance(mode, str) else None

    def assignment_grade_config(self, assignment_id: str) -> dict[str, Any]:
        """Everything ``compute_grade`` needs for one assignment."""
        settings = self.grading or {}
        defaults = settings.get("defaults", {})
        tiered = defaults.get("tiered", {})
        grace = tiered.get("grace", {})
        block = (self.assignment(assignment_id) or {}).get("grading") or {}
        mode = block.get("mode")
        max_points = (
            block.get("max_points")
            if mode == "strict"
            else block.get("max_points", defaults.get("max_points"))
        )
        return {
            "mode": mode,
            "max_points": max_points,
            "grace_hours": int(grace.get("hours", 0)) if grace.get("enabled") else 0,
            "grace_enabled": bool(grace.get("enabled", False)),
            "require_substantive_snapshot": bool(
                grace.get("require_substantive_snapshot", True)
            ),
            "policy": {
                "policy_version": settings.get("policy_version"),
                "timezone": self.timezone,
                "bands": tiered.get("bands"),
                "legacy": defaults.get("legacy", {}),
                "after_final_accept": tiered.get("after_final_accept"),
            },
        }


def _schema(name: str) -> dict[str, Any]:
    schema_path = files("course_pr_reviewer").joinpath("schemas", name)
    return yaml.safe_load(schema_path.read_text(encoding="utf-8"))


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses duplicate mapping keys.

    ``yaml.safe_load`` silently keeps the last duplicate assignment, which turns
    a copy-paste accident into a silently different deadline or grading mode.
    """


def _construct_mapping(loader, node, deep=False):
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:  # unhashable YAML key
            raise yaml.constructor.ConstructorError(
                None, None, "配置中出现无法用作键的值", key_node.start_mark
            ) from exc
        if duplicate:
            raise yaml.constructor.ConstructorError(
                None, None, f"配置中出现重复的键：{key}", key_node.start_mark
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


def _load_yaml(path: str | Path) -> dict[str, Any]:
    yaml_path = Path(path)
    try:
        data = yaml.load(
            yaml_path.read_text(encoding="utf-8"), Loader=_StrictLoader
        )
    except FileNotFoundError as exc:
        raise ConfigurationError(f"配置文件不存在：{yaml_path}") from exc
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigurationError(f"无法读取 YAML：{yaml_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigurationError(f"YAML 顶层必须是对象：{yaml_path}")
    return data


def _validate_schema(data: dict[str, Any], schema_name: str, label: str) -> None:
    validator = Draft202012Validator(
        _schema(schema_name), format_checker=FormatChecker()
    )
    errors = sorted(
        validator.iter_errors(data), key=lambda error: list(error.absolute_path)
    )
    if not errors:
        return
    messages = []
    for error in errors:
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        messages.append(f"{location}: {error.message}")
    raise ConfigurationError(f"{label}格式无效：\n- " + "\n- ".join(messages))


def _safe_relative_path(value: str) -> bool:
    path = PurePosixPath(value)
    return (
        bool(value)
        and value != "."
        and not path.is_absolute()
        and ".." not in path.parts
        and "\\" not in value
    )


def load_course_config(path: str | Path) -> CourseConfiguration:
    data = _load_yaml(path)
    _validate_schema(data, "course-review.schema.json", "课程配置")

    timezone = data["course"]["timezone"]
    try:
        ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ConfigurationError(
            f"course.timezone 不是有效的 IANA 时区：{timezone}"
        ) from exc

    allowed_fields = {"student_id", "student_name", "student_identity", "assignment_id"}
    for key in ("title_template", "submission_path_template"):
        template = data["course"].get(key, "")
        if not template:
            continue
        try:
            parsed_template = tuple(string.Formatter().parse(template))
        except ValueError as exc:
            raise ConfigurationError(f"course.{key} 不是有效模板") from exc
        fields = [field for _, field, _, _ in parsed_template if field is not None]
        if any(
            format_spec or conversion
            for _, _, format_spec, conversion in parsed_template
        ):
            raise ConfigurationError(f"course.{key} 不允许格式化选项或类型转换")
        if set(fields) - allowed_fields:
            unknown = ", ".join(sorted(set(fields) - allowed_fields))
            raise ConfigurationError(f"course.{key} 包含未知字段：{unknown}")
        has_identity = "student_identity" in fields or {
            "student_id",
            "student_name",
        }.issubset(fields)
        if "assignment_id" not in fields or not has_identity:
            raise ConfigurationError(
                f"course.{key} 必须包含 assignment_id，并包含 student_identity "
                "或 student_id + student_name"
            )
        if len(fields) != len(set(fields)):
            raise ConfigurationError(f"course.{key} 中的占位符不能重复")

    submission_template = data["course"].get(
        "submission_path_template", "{student_id}{student_name}/{assignment_id}"
    )
    sample_path = submission_template.format(
        student_id="2023000000",
        student_name="张三",
        student_identity="2023000000张三",
        assignment_id="Lab1",
    )
    if not _safe_relative_path(sample_path) or sample_path.endswith("/"):
        raise ConfigurationError(
            "course.submission_path_template 必须生成安全的相对目录"
        )

    for assignment_id, assignment in data["assignments"].items():
        ai_enabled = assignment.get("ai_review", data["features"]["ai_review"])
        vision_enabled = assignment.get(
            "vision_review", data["features"]["vision_review"]
        )
        ocr_enabled = assignment.get("ocr_review", data["features"]["ocr_review"])
        if (ai_enabled or vision_enabled) and not assignment.get("review_points"):
            raise ConfigurationError(
                f"{assignment_id} 已启用 AI 或图片审核，必须配置至少一条 review_points"
            )
        if ocr_enabled and not vision_enabled:
            raise ConfigurationError(
                f"{assignment_id} 启用 ocr_review 时也必须启用 vision_review"
            )
        deadline = assignment["deadline"]
        try:
            parsed = dt.datetime.fromisoformat(deadline)
        except ValueError as exc:
            raise ConfigurationError(f"{assignment_id}.deadline 不是有效时间") from exc
        if parsed.tzinfo is None:
            raise ConfigurationError(f"{assignment_id}.deadline 必须包含时区")

        for entry in assignment["required_files"]:
            values = [entry] if isinstance(entry, str) else entry["one_of"]
            for value in values:
                if not _safe_relative_path(value):
                    raise ConfigurationError(
                        f"{assignment_id} 包含不安全文件路径：{value}"
                    )
        for pattern in assignment.get("vision_files", []):
            if not _safe_relative_path(pattern):
                raise ConfigurationError(
                    f"{assignment_id} 包含不安全图片模式：{pattern}"
                )
        template = assignment.get("report_template")
        if template is not None and (
            not _safe_relative_path(template) or template.endswith("/")
        ):
            raise ConfigurationError(f"{assignment_id} 包含不安全报告模板路径：{template}")
        for entry in assignment.get("required_address_cells", []):
            filename = entry["file"]
            if not _safe_relative_path(filename) or PurePosixPath(filename).suffix.casefold() != ".md":
                raise ConfigurationError(f"{assignment_id} 必填地址检查文件必须是安全的 Markdown 路径：{filename}")
            if filename not in assignment["required_files"]:
                raise ConfigurationError(f"{assignment_id} 必填地址检查文件必须列入 required_files：{filename}")
        metrics = assignment.get("template_metrics", {})
        filename = metrics.get("report_file")
        if filename is not None and (
            not _safe_relative_path(filename)
            or PurePosixPath(filename).suffix.casefold() != ".md"
            or filename not in assignment["required_files"]
        ):
            raise ConfigurationError(
                f"{assignment_id}.template_metrics.report_file 必须是 required_files 中的精确 Markdown 路径"
            )
        if metrics.get("enabled", False):
            if not filename or not template or PurePosixPath(template).suffix.casefold() != ".md":
                raise ConfigurationError(
                    f"{assignment_id} 启用 template_metrics 必须配置 report_file 和 Markdown report_template"
                )
    settings = validate_grading(data)
    course = CourseConfiguration(data, grading_settings=settings)
    for section_name, providers in (
        ("ai", course.ai_providers),
        ("vision", course.vision_providers),
    ):
        names = [provider["provider"] for provider in providers]
        if len(names) != len(set(names)):
            raise ConfigurationError(
                f"{section_name}.providers 不能重复配置同一个提供商"
            )
        configured = data.get(section_name, {})
        if "providers" in configured and any(
            key in configured for key in ("provider", "model")
        ):
            raise ConfigurationError(
                f"{section_name} 使用 providers 时不能同时配置 provider 或 model"
            )
        rounds = configured.get("consensus_rounds", 1)
        if len(providers) == 1 and rounds != 1:
            raise ConfigurationError(
                f"{section_name}.consensus_rounds 大于 1 时必须配置两个提供商"
            )
    vision = course.vision
    if vision["fail_confidence"] < vision["min_confidence"]:
        raise ConfigurationError(
            "vision.fail_confidence 不能低于 vision.min_confidence"
        )
    return course


def load_student_roster(path: str | Path) -> StudentRoster:
    data = _load_yaml(path)
    _validate_schema(data, "students.schema.json", "学生名单")
    by_student_id: dict[str, Student] = {}
    by_github: dict[str, Student] = {}
    for student_id, entry in data["students"].items():
        student = Student(
            student_id=student_id,
            name=entry["name"].strip(),
            github=entry["github"].strip(),
            class_name=entry.get("class"),
            active=entry.get("active", True),
        )
        if student.name != entry["name"]:
            raise ConfigurationError(f"学生 {student_id} 的姓名首尾不能包含空白")
        if student.github != entry["github"]:
            raise ConfigurationError(
                f"学生 {student_id} 的 GitHub 账号首尾不能包含空白"
            )
        login_key = student.github.casefold()
        if login_key in by_github:
            other = by_github[login_key]
            raise ConfigurationError(
                f"GitHub 用户名 {student.github} 同时绑定了 {other.student_id} 和 {student_id}"
            )
        by_student_id[student_id] = student
        by_github[login_key] = student
    return StudentRoster(by_student_id=by_student_id, by_github=by_github)

"""Trusted pull-request metadata and GitHub API loading."""

from __future__ import annotations

import datetime as dt
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .exceptions import (
    ContentConflict,
    ContentLimitExceeded,
    MergeConflictError,
    ReviewSystemError,
    TransientGitHubError,
)

SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ALLOWED_FILE_STATUSES = {"added", "modified", "removed", "renamed", "copied", "changed"}


@dataclass(frozen=True)
class ChangedFile:
    filename: str
    status: str
    previous_filename: str | None = None
    blob_sha: str | None = None
    content: str | None = None


@dataclass(frozen=True)
class PullRequestSnapshot:
    repository: str
    number: int
    title: str
    author_login: str
    captured_head_sha: str
    current_head_sha: str
    event_at: dt.datetime
    files: tuple[ChangedFile, ...]
    # Capture once for all providers, stages and corrections in this review.
    # Never load this clock from student files or the serialized PR metadata.
    reviewed_at: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.UTC))
    base_sha: str | None = None
    base_ref: str | None = None
    mergeable: bool | None = None
    mergeable_state: str | None = None

    @property
    def has_merge_conflict(self) -> bool:
        return self.mergeable is False or (
            isinstance(self.mergeable_state, str)
            and self.mergeable_state.casefold() == "dirty"
        )


def _aware_datetime(value: str, field: str) -> dt.datetime:
    if not isinstance(value, str):
        raise ReviewSystemError(f"{field} 不是有效时间")
    try:
        parsed = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ReviewSystemError(f"{field} 不是有效时间") from exc
    if parsed.tzinfo is None:
        raise ReviewSystemError(f"{field} 必须包含时区")
    return parsed


def _safe_file_path(value: str) -> bool:
    path = PurePosixPath(value)
    return (
        bool(value)
        and value != "."
        and not path.is_absolute()
        and ".." not in path.parts
        and "\\" not in value
        and not any(character in value for character in ("\n", "\r", "\0"))
    )


def _changed_file(data: dict[str, Any]) -> ChangedFile:
    filename = data.get("filename")
    status = data.get("status")
    previous = data.get("previous_filename")
    blob_sha = data.get("blob_sha", data.get("sha"))
    content = data.get("content")
    if not isinstance(filename, str) or not _safe_file_path(filename):
        raise ReviewSystemError("变更文件包含不安全路径")
    if status not in ALLOWED_FILE_STATUSES:
        raise ReviewSystemError(f"未知文件状态：{status}")
    if previous is not None and (
        not isinstance(previous, str) or not _safe_file_path(previous)
    ):
        raise ReviewSystemError("重命名文件包含不安全原路径")
    if blob_sha is not None and (
        not isinstance(blob_sha, str) or not SHA_RE.fullmatch(blob_sha)
    ):
        raise ReviewSystemError("变更文件包含无效 blob SHA")
    if content is not None and not isinstance(content, str):
        raise ReviewSystemError("变更文件的 content 必须是文本")
    return ChangedFile(
        filename=filename,
        status=status,
        previous_filename=previous,
        blob_sha=blob_sha.lower() if blob_sha else None,
        content=content,
    )


def snapshot_from_dict(data: dict[str, Any]) -> PullRequestSnapshot:
    required_strings = (
        "repository",
        "title",
        "author_login",
        "captured_head_sha",
        "current_head_sha",
    )
    for field in required_strings:
        if not isinstance(data.get(field), str) or not data[field].strip():
            raise ReviewSystemError(f"PR 快照缺少 {field}")
    if not REPOSITORY_RE.fullmatch(data["repository"]):
        raise ReviewSystemError("PR 快照中的 repository 无效")
    if not SHA_RE.fullmatch(data["captured_head_sha"]) or not SHA_RE.fullmatch(
        data["current_head_sha"]
    ):
        raise ReviewSystemError("PR 快照中的 head SHA 无效")
    base_sha = data.get("base_sha")
    if base_sha is not None and (
        not isinstance(base_sha, str) or not SHA_RE.fullmatch(base_sha)
    ):
        raise ReviewSystemError("PR 快照中的 base SHA 无效")
    base_ref = data.get("base_ref")
    if base_ref is not None and (not isinstance(base_ref, str) or not base_ref.strip()):
        raise ReviewSystemError("PR 快照中的 base_ref 无效")
    mergeable = data.get("mergeable")
    if mergeable is not None and not isinstance(mergeable, bool):
        raise ReviewSystemError("PR 快照中的 mergeable 必须是布尔值")
    mergeable_state = data.get("mergeable_state")
    if mergeable_state is not None and (
        not isinstance(mergeable_state, str) or not mergeable_state.strip()
    ):
        raise ReviewSystemError("PR 快照中的 mergeable_state 无效")
    number = data.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise ReviewSystemError("PR 快照中的 number 无效")
    raw_files = data.get("files")
    if not isinstance(raw_files, list) or not all(
        isinstance(item, dict) for item in raw_files
    ):
        raise ReviewSystemError("PR 快照中的 files 无效")
    return PullRequestSnapshot(
        repository=data["repository"],
        number=number,
        title=data["title"],
        author_login=data["author_login"],
        captured_head_sha=data["captured_head_sha"].lower(),
        current_head_sha=data["current_head_sha"].lower(),
        event_at=_aware_datetime(data.get("event_at"), "event_at"),
        files=tuple(_changed_file(item) for item in raw_files),
        base_sha=base_sha.lower() if base_sha else None,
        base_ref=base_ref.strip() if base_ref else None,
        mergeable=mergeable,
        mergeable_state=mergeable_state.strip().lower() if mergeable_state else None,
    )


class GitHubClient:
    def __init__(self, token: str, api_url: str = "https://api.github.com") -> None:
        if not token:
            raise ReviewSystemError("缺少 GitHub Token，无法获取 PR 当前状态")
        self.token = token
        self.api_url = api_url.rstrip("/")

    def request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        expected: tuple[int, ...] = (200,),
        allow_missing: bool = False,
    ) -> Any:
        encoded_body = (
            json.dumps(body, ensure_ascii=False).encode("utf-8")
            if body is not None
            else None
        )
        request = urllib.request.Request(
            f"{self.api_url}{path}",
            data=encoded_body,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "course-pr-reviewer",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                if response.status not in expected:
                    raise ReviewSystemError(
                        f"GitHub API {method} {path} 返回 HTTP {response.status}"
                    )
                raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ReviewSystemError("GitHub API 响应超过 2 MB 安全上限")
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if allow_missing and exc.code == 404:
                return None
            try:
                detail = exc.read(501).decode("utf-8", errors="replace")
            except OSError:
                detail = ""
            detail = detail.replace("\n", " ")[:500]
            suffix = f"：{detail}" if detail else ""
            # 409/422 from the Contents API means the file moved under us; the
            # grade writer retries with a fresh blob SHA instead of forcing.
            # 405/409 from the PR merge endpoint with conflict wording means
            # GitHub refused to merge because the PR conflicts with base.
            error_type = ReviewSystemError
            detail_lower = detail.casefold()
            if (
                exc.code in (405, 409)
                and method == "PUT"
                and path.endswith("/merge")
                and (
                    "merge conflict" in detail_lower
                    or "not mergeable" in detail_lower
                    or "mergeable" in detail_lower
                )
            ):
                error_type = MergeConflictError
            elif exc.code in (409, 422) and method in {"PUT", "DELETE"}:
                error_type = ContentConflict
            elif exc.code in (500, 502, 503, 504):
                error_type = TransientGitHubError
            raise error_type(
                f"GitHub API {method} {path} 返回 HTTP {exc.code}{suffix}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise ReviewSystemError(f"GitHub API 请求失败：{exc}") from exc

    def get_json(self, path: str, *, allow_missing: bool = False) -> Any:
        return self.request_json("GET", path, allow_missing=allow_missing)

    def post_json(self, path: str, body: dict[str, Any]) -> Any:
        return self.request_json("POST", path, body=body, expected=(200, 201))

    def patch_json(self, path: str, body: dict[str, Any]) -> Any:
        return self.request_json("PATCH", path, body=body, expected=(200,))

    def put_json(self, path: str, body: dict[str, Any]) -> Any:
        return self.request_json("PUT", path, body=body, expected=(200, 201))

    def get_bytes(
        self,
        path: str,
        *,
        max_bytes: int,
        accept: str = "application/octet-stream",
    ) -> bytes:
        request = urllib.request.Request(
            f"{self.api_url}{path}",
            method="GET",
            headers={
                "Accept": accept,
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "course-pr-reviewer",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                if response.status != 200:
                    raise ReviewSystemError(
                        f"GitHub API GET {path} 返回 HTTP {response.status}"
                    )
                raw = response.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ContentLimitExceeded(
                        f"文件大小超过 AI 审核上限 {max_bytes} 字节"
                    )
                return raw
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read(501).decode("utf-8", errors="replace")
            except OSError:
                detail = ""
            detail = detail.replace("\n", " ")[:500]
            suffix = f"：{detail}" if detail else ""
            raise ReviewSystemError(
                f"GitHub API GET {path} 返回 HTTP {exc.code}{suffix}"
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ReviewSystemError(f"GitHub API 请求失败：{exc}") from exc

    def pull_request(self, repository: str, number: int) -> dict[str, Any]:
        repo = urllib.parse.quote(repository, safe="/")
        result = self.get_json(f"/repos/{repo}/pulls/{number}")
        if not isinstance(result, dict):
            raise ReviewSystemError("GitHub API 返回了无效的 PR 数据")
        return result

    def changed_files(self, repository: str, number: int) -> list[dict[str, Any]]:
        repo = urllib.parse.quote(repository, safe="/")
        files: list[dict[str, Any]] = []
        for page in range(1, 31):
            batch = self.get_json(
                f"/repos/{repo}/pulls/{number}/files?per_page=100&page={page}"
            )
            if not isinstance(batch, list) or not all(
                isinstance(item, dict) for item in batch
            ):
                raise ReviewSystemError("GitHub API 返回了无效的文件列表")
            files.extend(batch)
            if len(batch) < 100:
                return files
        raise ReviewSystemError("PR 变更文件超过 3000 个自动审核上限")

    def blob_bytes(self, repository: str, sha: str, *, max_bytes: int) -> bytes:
        if not SHA_RE.fullmatch(sha):
            raise ReviewSystemError("GitHub blob SHA 无效")
        repo = urllib.parse.quote(repository, safe="/")
        return self.get_bytes(
            f"/repos/{repo}/git/blobs/{sha}",
            max_bytes=max_bytes,
            accept="application/vnd.github.raw+json",
        )

    def text_blob(self, repository: str, sha: str, *, max_bytes: int) -> str | None:
        raw = self.blob_bytes(repository, sha, max_bytes=max_bytes)
        if b"\0" in raw:
            return None
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None

    def text_file(
        self, repository: str, path: str, ref: str, *, max_bytes: int
    ) -> str | None:
        if not _safe_file_path(path) or path.endswith("/") or not SHA_RE.fullmatch(ref):
            raise ReviewSystemError("官方模板路径或基础分支 SHA 无效")
        repo = urllib.parse.quote(repository, safe="/")
        filename = urllib.parse.quote(path, safe="/")
        entry = self.get_json(f"/repos/{repo}/contents/{filename}?ref={ref}")
        if (
            not isinstance(entry, dict)
            or entry.get("type") != "file"
            or not isinstance(entry.get("sha"), str)
            or not SHA_RE.fullmatch(entry["sha"])
        ):
            raise ReviewSystemError("官方报告模板必须指向 GitHub 中的普通文件")
        return self.text_blob(repository, entry["sha"], max_bytes=max_bytes)

    def path_present(self, repository: str, path: str, ref: str) -> bool:
        """目标分支的某个提交上是否已有这个路径（404 视为不存在）。

        用 contents API 单次查询：返回目录列表或文件对象都算存在。空目录在 Git
        里不存在，所以"路径存在"等价于"里面已经有文件"。
        """
        if not _safe_file_path(path) or not SHA_RE.fullmatch(ref):
            raise ReviewSystemError("提交目录路径或目标分支 SHA 无效")
        repo = urllib.parse.quote(repository, safe="/")
        filename = urllib.parse.quote(path, safe="/")
        entry = self.get_json(
            f"/repos/{repo}/contents/{filename}?ref={ref}", allow_missing=True
        )
        return entry is not None

    def list_dir(self, repository: str, path: str, ref: str) -> list[str]:
        """列出目录下的名字（404 或空目录返回空列表）。

        只取一层，用于补录历史完成情况：先列根目录得到学生目录，再逐个人列一次
        作业目录，几十次请求就能覆盖整门课，不需要递归遍历上千个文件。
        """
        if path and not _safe_file_path(path):
            raise ReviewSystemError("目录路径无效")
        if not SHA_RE.fullmatch(ref):
            raise ReviewSystemError("目标分支 SHA 无效")
        repo = urllib.parse.quote(repository, safe="/")
        suffix = f"/{urllib.parse.quote(path, safe='/')}" if path else ""
        entry = self.get_json(
            f"/repos/{repo}/contents{suffix}?ref={ref}", allow_missing=True
        )
        if entry is None:
            return []
        if isinstance(entry, dict):
            name = entry.get("name")
            return [name] if isinstance(name, str) else []
        if not isinstance(entry, list):
            raise ReviewSystemError("GitHub 返回了无效的目录列表")
        return sorted(
            item["name"]
            for item in entry
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        )

    def default_branch(self, repository: str) -> str:
        repo = urllib.parse.quote(repository, safe="/")
        data = self.get_json(f"/repos/{repo}")
        if not isinstance(data, dict) or not isinstance(
            data.get("default_branch"), str
        ):
            raise ReviewSystemError("无法确定仓库默认分支")
        return data["default_branch"]


def _refresh_pr_mergeability(
    client: GitHubClient,
    repository: str,
    number: int,
    pr: dict[str, Any],
    *,
    max_attempts: int = 4,
    delay_seconds: float = 1.5,
) -> dict[str, Any]:
    """Poll briefly when GitHub is still computing PR mergeability after a push."""
    if (
        pr.get("state") != "open"
        or pr.get("merged") is True
        or "mergeable" not in pr
        or pr.get("mergeable") is not None
        or str(pr.get("mergeable_state") or "").casefold() == "dirty"
    ):
        return pr
    head_sha = (
        pr.get("head", {}).get("sha") if isinstance(pr.get("head"), dict) else None
    )
    latest = pr
    for _ in range(max_attempts - 1):
        time.sleep(delay_seconds)
        latest = client.pull_request(repository, number)
        latest_head = (
            latest.get("head", {}).get("sha")
            if isinstance(latest.get("head"), dict)
            else None
        )
        if (
            latest.get("state") != "open"
            or latest.get("merged") is True
            or latest.get("mergeable") is not None
            or str(latest.get("mergeable_state") or "").casefold() == "dirty"
            or (head_sha and latest_head != head_sha)
        ):
            break
    return latest


def load_snapshot(
    metadata_dir: str | Path,
    *,
    github_token: str | None = None,
    repository: str | None = None,
    api_url: str = "https://api.github.com",
) -> PullRequestSnapshot:
    directory = Path(metadata_dir)
    snapshot_path = directory / "snapshot.json"
    if snapshot_path.is_file():
        try:
            data = json.loads(snapshot_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ReviewSystemError(f"无法读取 PR 快照：{exc}") from exc
        if not isinstance(data, dict):
            raise ReviewSystemError("snapshot.json 顶层必须是对象")
        return snapshot_from_dict(data)

    event_path = directory / "event.json"
    try:
        event = json.loads(event_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ReviewSystemError(f"缺少 PR 元数据：{event_path}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReviewSystemError(f"无法读取 PR 元数据：{exc}") from exc
    if not isinstance(event, dict):
        raise ReviewSystemError("event.json 顶层必须是对象")

    event_repository = event.get("repository")
    if not isinstance(event_repository, str) or event_repository != repository:
        raise ReviewSystemError("PR 元数据的仓库与当前运行仓库不一致")
    number = event.get("number")
    captured_title = event.get("title")
    captured_sha = event.get("head_sha")
    event_at = event.get("event_at")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise ReviewSystemError("event.json 中的 PR 编号无效")
    if not isinstance(captured_sha, str) or not SHA_RE.fullmatch(captured_sha):
        raise ReviewSystemError("event.json 中的 head SHA 无效")
    if not isinstance(captured_title, str) or not captured_title:
        raise ReviewSystemError("event.json 中的 PR 标题无效")

    client = GitHubClient(github_token or "", api_url=api_url)
    pr = client.pull_request(event_repository, number)
    pr = _refresh_pr_mergeability(client, event_repository, number, pr)
    files = client.changed_files(event_repository, number)
    if pr.get("title") != captured_title:
        raise ReviewSystemError("PR 标题在信息收集后又发生了更新")
    try:
        snapshot_data = {
            "repository": event_repository,
            "number": number,
            "title": pr["title"],
            "author_login": pr["user"]["login"],
            "captured_head_sha": captured_sha,
            "current_head_sha": pr["head"]["sha"],
            "base_sha": pr["base"]["sha"],
            "event_at": event_at,
            "files": files,
        }
        base_ref = pr["base"].get("ref")
        if isinstance(base_ref, str) and base_ref.strip():
            snapshot_data["base_ref"] = base_ref
        if isinstance(pr.get("mergeable"), bool):
            snapshot_data["mergeable"] = pr["mergeable"]
        mergeable_state = pr.get("mergeable_state")
        if isinstance(mergeable_state, str) and mergeable_state.strip():
            snapshot_data["mergeable_state"] = mergeable_state
    except (KeyError, TypeError) as exc:
        raise ReviewSystemError("GitHub API PR 数据缺少必要字段") from exc
    return snapshot_from_dict(snapshot_data)

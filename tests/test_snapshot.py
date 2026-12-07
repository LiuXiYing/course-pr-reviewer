from __future__ import annotations

import datetime as dt
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from course_pr_reviewer.exceptions import (
    ContentConflict,
    ContentLimitExceeded,
    MergeConflictError,
    ReviewSystemError,
)
from course_pr_reviewer.snapshot import GitHubClient, load_snapshot, snapshot_from_dict


def valid_snapshot():
    return {
        "repository": "teacher/course",
        "number": 1,
        "title": "[2023010102刘西莹]Lab1作业提交",
        "author_login": "example-user",
        "captured_head_sha": "a" * 40,
        "current_head_sha": "a" * 40,
        "event_at": "2026-09-01T12:00:00+08:00",
        "files": [{"filename": "2023010102刘西莹/Lab1/Lab1.md", "status": "added"}],
    }


class SnapshotTests(unittest.TestCase):
    def test_snapshot_json_loads_without_network(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text(
                json.dumps(valid_snapshot(), ensure_ascii=False), encoding="utf-8"
            )
            snapshot = load_snapshot(directory)
        self.assertEqual(snapshot.number, 1)
        self.assertEqual(snapshot.event_at.utcoffset(), dt.timedelta(hours=8))

    def test_unsafe_changed_path_is_rejected(self):
        data = valid_snapshot()
        data["files"][0]["filename"] = "../secret"
        with self.assertRaisesRegex(ReviewSystemError, "不安全"):
            snapshot_from_dict(data)

    def test_invalid_sha_is_rejected(self):
        data = valid_snapshot()
        data["current_head_sha"] = "main"
        with self.assertRaisesRegex(ReviewSystemError, "SHA"):
            snapshot_from_dict(data)

    def test_optional_base_sha_must_be_an_immutable_commit(self):
        data = valid_snapshot()
        self.assertIsNone(snapshot_from_dict(data).base_sha)
        for value in ("main", "../head", 123):
            data["base_sha"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ReviewSystemError, "base SHA"):
                snapshot_from_dict(data)

    def test_github_blob_is_decoded_as_utf8_text(self):
        client = GitHubClient("token")
        raw = "作业内容\n".encode()
        client.get_bytes = lambda *args, **kwargs: raw
        self.assertEqual(
            client.text_blob("teacher/course", "a" * 40, max_bytes=1000),
            "作业内容\n",
        )

    def test_github_blob_bytes_returns_exact_binary(self):
        client = GitHubClient("token")
        raw = b"\x89PNG\r\n\x1a\n"
        calls = []

        def get_bytes(path, *, max_bytes, accept):
            calls.append((path, max_bytes, accept))
            return raw

        client.get_bytes = get_bytes
        self.assertEqual(
            client.blob_bytes("teacher/course", "a" * 40, max_bytes=1000), raw
        )
        self.assertEqual(
            calls,
            [
                (
                    "/repos/teacher/course/git/blobs/" + "a" * 40,
                    1000,
                    "application/vnd.github.raw+json",
                )
            ],
        )

    @patch("course_pr_reviewer.snapshot.urllib.request.urlopen")
    def test_raw_response_larger_than_limit_is_rejected(self, urlopen):
        response = urlopen.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b"x" * 1001

        client = GitHubClient("token")
        with self.assertRaisesRegex(ContentLimitExceeded, "1000"):
            client.get_bytes("/blob", max_bytes=1000)

        response.read.assert_called_once_with(1001)

    def test_binary_blob_is_skipped(self):
        client = GitHubClient("token")
        raw = b"image\0data"
        client.get_bytes = lambda *args, **kwargs: raw
        self.assertIsNone(client.text_blob("teacher/course", "a" * 40, max_bytes=1000))

    def test_template_file_reads_the_exact_base_commit_with_byte_limit(self):
        client = GitHubClient("token")
        with (
            patch.object(client, "get_json", return_value={"type": "file", "sha": "d" * 40}) as metadata,
            patch.object(client, "get_bytes", return_value="官方模板\n".encode()) as read,
        ):
            result = client.text_file(
                "teacher/course", "homework/Lab2/Lab2.md", "c" * 40, max_bytes=1000
            )
        self.assertEqual(result, "官方模板\n")
        metadata.assert_called_once_with(
            "/repos/teacher/course/contents/homework/Lab2/Lab2.md?ref=" + "c" * 40
        )
        read.assert_called_once_with(
            "/repos/teacher/course/git/blobs/" + "d" * 40,
            max_bytes=1000, accept="application/vnd.github.raw+json",
        )
        with self.assertRaises(ReviewSystemError):
            client.text_file("teacher/course", "../secret", "c" * 40, max_bytes=1000)
        with self.assertRaises(ReviewSystemError):
            client.text_file("teacher/course", "Lab2.md", "main", max_bytes=1000)

    def test_template_contents_api_must_return_a_file_not_a_directory_listing(self):
        client = GitHubClient("token")
        for entry in ([], {"type": "dir", "sha": "d" * 40}, {"type": "file", "sha": "main"}):
            with self.subTest(entry=entry), patch.object(client, "get_json", return_value=entry):
                with self.assertRaisesRegex(ReviewSystemError, "普通文件"):
                    client.text_file("teacher/course", "homework/Lab1", "c" * 40, max_bytes=1000)
        with self.assertRaises(ReviewSystemError):
            client.text_file("teacher/course", "homework/Lab1/", "c" * 40, max_bytes=1000)

    def test_path_present_queries_the_base_commit_and_treats_404_as_absent(self):
        client = GitHubClient("token")
        with patch.object(client, "get_json", return_value=None) as call:
            self.assertFalse(
                client.path_present(
                    "teacher/course", "2023010102刘西莹/Lab1", "c" * 40
                )
            )
        call.assert_called_once_with(
            "/repos/teacher/course/contents/"
            "2023010102%E5%88%98%E8%A5%BF%E8%8E%B9/Lab1?ref=" + "c" * 40,
            allow_missing=True,
        )
        with patch.object(client, "get_json", return_value=[{"name": "Lab1.md"}]):
            self.assertTrue(
                client.path_present(
                    "teacher/course", "2023010102刘西莹/Lab1", "c" * 40
                )
            )
        for path, ref in (("../secret", "c" * 40), ("2023010102刘西莹/Lab1", "main")):
            with self.subTest(path=path, ref=ref), self.assertRaises(ReviewSystemError):
                client.path_present("teacher/course", path, ref)

    @patch("course_pr_reviewer.snapshot.urllib.request.urlopen")
    def test_404_is_swallowed_only_when_explicitly_allowed(self, urlopen):
        urlopen.side_effect = urllib.error.HTTPError(
            "https://api.github.com/x", 404, "Not Found", {}, io.BytesIO(b"{}")
        )
        client = GitHubClient("token")
        self.assertIsNone(client.get_json("/x", allow_missing=True))
        with self.assertRaisesRegex(ReviewSystemError, "HTTP 404"):
            client.get_json("/x")

    @patch("course_pr_reviewer.snapshot.GitHubClient.changed_files")
    @patch("course_pr_reviewer.snapshot.GitHubClient.pull_request")
    def test_event_metadata_is_refreshed_from_github(self, pull_request, changed_files):
        pull_request.return_value = {
            "title": "[2023010102刘西莹]Lab1作业提交",
            "user": {"login": "example-user"},
            "head": {"sha": "b" * 40},
            "base": {"sha": "c" * 40},
        }
        changed_files.return_value = [
            {"filename": "2023010102刘西莹/Lab1/Lab1.md", "status": "added"}
        ]
        with tempfile.TemporaryDirectory() as directory:
            event = {
                "repository": "teacher/course",
                "number": 7,
                "title": "[2023010102刘西莹]Lab1作业提交",
                "head_sha": "a" * 40,
                "base_sha": "d" * 40,
                "event_at": "2026-09-01T12:00:00+08:00",
            }
            (Path(directory) / "event.json").write_text(
                json.dumps(event), encoding="utf-8"
            )
            snapshot = load_snapshot(
                directory, github_token="token", repository="teacher/course"
            )
        self.assertEqual(snapshot.captured_head_sha, "a" * 40)
        self.assertEqual(snapshot.current_head_sha, "b" * 40)
        self.assertEqual(snapshot.base_sha, "c" * 40)
        pull_request.assert_called_once_with("teacher/course", 7)

    @patch("course_pr_reviewer.snapshot.GitHubClient.changed_files", return_value=[])
    @patch("course_pr_reviewer.snapshot.GitHubClient.pull_request")
    def test_title_change_after_collection_is_rejected(
        self, pull_request, changed_files
    ):
        pull_request.return_value = {
            "title": "新标题",
            "user": {"login": "example-user"},
            "head": {"sha": "a" * 40},
        }
        with tempfile.TemporaryDirectory() as directory:
            event = {
                "repository": "teacher/course",
                "number": 7,
                "title": "旧标题",
                "head_sha": "a" * 40,
                "event_at": "2026-09-01T12:00:00+08:00",
            }
            (Path(directory) / "event.json").write_text(
                json.dumps(event), encoding="utf-8"
            )
            with self.assertRaisesRegex(ReviewSystemError, "标题"):
                load_snapshot(
                    directory, github_token="token", repository="teacher/course"
                )

    def test_snapshot_parses_mergeability_and_detects_conflict(self):
        data = valid_snapshot()
        self.assertFalse(snapshot_from_dict(data).has_merge_conflict)

        dirty = {
            **data,
            "base_ref": "main",
            "mergeable": False,
            "mergeable_state": "dirty",
        }
        snapshot = snapshot_from_dict(dirty)
        self.assertEqual(snapshot.base_ref, "main")
        self.assertFalse(snapshot.mergeable)
        self.assertEqual(snapshot.mergeable_state, "dirty")
        self.assertTrue(snapshot.has_merge_conflict)

        dirty_state_only = {**data, "mergeable_state": "DIRTY"}
        self.assertTrue(snapshot_from_dict(dirty_state_only).has_merge_conflict)

        for invalid in ("yes", 1):
            with self.subTest(mergeable=invalid), self.assertRaisesRegex(
                ReviewSystemError, "mergeable"
            ):
                snapshot_from_dict({**data, "mergeable": invalid})

    @patch("course_pr_reviewer.snapshot.time.sleep")
    @patch("course_pr_reviewer.snapshot.GitHubClient.changed_files", return_value=[])
    @patch("course_pr_reviewer.snapshot.GitHubClient.pull_request")
    def test_load_snapshot_polls_briefly_until_mergeable_is_computed(
        self, pull_request, changed_files, sleep
    ):
        pull_request.side_effect = [
            {
                "title": "[2023010102刘西莹]Lab1作业提交",
                "state": "open",
                "merged": False,
                "mergeable": None,
                "mergeable_state": "unknown",
                "user": {"login": "example-user"},
                "head": {"sha": "a" * 40},
                "base": {"sha": "c" * 40, "ref": "main"},
            },
            {
                "title": "[2023010102刘西莹]Lab1作业提交",
                "state": "open",
                "merged": False,
                "mergeable": False,
                "mergeable_state": "dirty",
                "user": {"login": "example-user"},
                "head": {"sha": "a" * 40},
                "base": {"sha": "c" * 40, "ref": "main"},
            },
        ]
        with tempfile.TemporaryDirectory() as directory:
            event = {
                "repository": "teacher/course",
                "number": 7,
                "title": "[2023010102刘西莹]Lab1作业提交",
                "head_sha": "a" * 40,
                "event_at": "2026-09-01T12:00:00+08:00",
            }
            (Path(directory) / "event.json").write_text(
                json.dumps(event), encoding="utf-8"
            )
            snapshot = load_snapshot(
                directory, github_token="token", repository="teacher/course"
            )
        self.assertTrue(snapshot.has_merge_conflict)
        self.assertEqual(snapshot.base_ref, "main")
        self.assertEqual(pull_request.call_count, 2)
        sleep.assert_called_once()

    @patch("course_pr_reviewer.snapshot.urllib.request.urlopen")
    def test_merge_endpoint_405_conflict_raises_merge_conflict_error(self, urlopen):
        urlopen.side_effect = urllib.error.HTTPError(
            "https://api.github.com/repos/teacher/course/pulls/7/merge",
            405,
            "Method Not Allowed",
            {},
            io.BytesIO(b'{"message":"Pull Request has merge conflicts","status":"405"}'),
        )
        client = GitHubClient("token")
        with self.assertRaises(MergeConflictError):
            client.put_json(
                "/repos/teacher/course/pulls/7/merge",
                {"sha": "a" * 40, "merge_method": "merge"},
            )

        urlopen.side_effect = urllib.error.HTTPError(
            "https://api.github.com/repos/teacher/course/contents/receipts/Lab1.json",
            409,
            "Conflict",
            {},
            io.BytesIO(b'{"message":"sha does not match"}'),
        )
        with self.assertRaises(ContentConflict):
            client.put_json(
                "/repos/teacher/course/contents/receipts/Lab1.json",
                {"message": "update", "content": ""},
            )


if __name__ == "__main__":
    unittest.main()

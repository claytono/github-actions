"""Tests for machine-readable Renovate PR inventory."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from datetime import UTC, datetime

import pytest
import renovate_eval
from lib import inventory as inventory_module
from lib.common import compute_fingerprint_bytes
from lib.inventory import build_inventory


@pytest.fixture(autouse=True)
def _diff_api_fingerprints(monkeypatch):
    """Fingerprint through the fake runner's diffs instead of a real clone.

    The git fingerprinter has its own tests against a real repository; these
    tests keep counting diff fetches to check when fingerprints are computed.
    """

    def make(repository, run):
        def fingerprint(pr):
            result = run(["gh", "pr", "diff", str(pr["number"])], capture_output=True)
            if result.returncode != 0 or not isinstance(result.stdout, bytes):
                return None
            return compute_fingerprint_bytes(result.stdout)

        return fingerprint

    monkeypatch.setattr(inventory_module, "make_fingerprinter", make)


NOW = datetime(2026, 8, 26, 16, 0, tzinfo=UTC)
DIFF = b"--- a/file\n+++ b/file\n-old\n+new\n"
FINGERPRINT = hashlib.sha256(b"-old\n+new\n").hexdigest()


def sentinel(
    *,
    label: str = "renovate:safe",
    fingerprint: str = FINGERPRINT,
    evaluated_at: str = "2026-08-26T15:00:00Z",
    version: int = 4,
) -> str:
    payload = {
        "version": version,
        "label": label,
        "rounds": 1,
        "ci_status": "passing",
        "eval_count": 1,
        "fingerprint": fingerprint,
        "evaluated_at": evaluated_at,
    }
    return f"<!-- renovate-eval-skill:{json.dumps(payload)} -->"


def pr_data(**overrides):
    data = {
        "number": 123,
        "title": "Update example to 2.0.0",
        "url": "https://github.com/claytono/infra/pull/123",
        "author": {"login": "renovate[bot]"},
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "baseRefOid": "0" * 40,
        "headRefOid": "a" * 40,
        "changedFiles": 1,
        "files": [{"path": "kubernetes/example/values.yaml"}],
        "labels": [
            {"name": "renovate"},
            {"name": "renovate:evaluated"},
            {"name": "renovate:safe"},
        ],
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "autoMergeRequest": None,
        "comments": [
            {
                "author": {"login": "github-actions"},
                "body": sentinel(),
                "createdAt": "2026-08-26T15:00:01Z",
            }
        ],
    }
    data.update(overrides)
    return data


class FakeGh:
    def __init__(
        self,
        prs,
        *,
        checks=None,
        diffs=None,
        api_files=None,
        api_comments=None,
    ):
        self.prs = prs
        self.checks = checks or {
            pr["number"]: [{"name": "test", "bucket": "pass", "state": "SUCCESS"}]
            for pr in prs
        }
        self.diffs = diffs or {pr["number"]: DIFF for pr in prs}
        self.api_files = api_files or {}
        self.api_comments = api_comments or {}
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        if command[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(
                command, 0, stdout="claytono/infra\n", stderr=""
            )
        if command[:3] == ["gh", "pr", "view"]:
            number = int(command[3])
            pr = next((pr for pr in self.prs if pr["number"] == number), None)
            if pr is None:
                return subprocess.CompletedProcess(
                    command, 1, stdout="", stderr="pull request not found"
                )
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(pr), stderr=""
            )
        if command[:3] == ["gh", "pr", "list"]:
            fields = command[command.index("--json") + 1].split(",")
            listed = [
                {key: value for key, value in pr.items() if key in fields}
                for pr in self.prs
            ]
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(listed), stderr=""
            )
        if command[:3] == ["gh", "pr", "checks"]:
            checks = self.checks[int(command[3])]
            if isinstance(checks, subprocess.CompletedProcess):
                return checks
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(checks), stderr=""
            )
        if command[:3] == ["gh", "pr", "diff"]:
            diff = self.diffs[int(command[3])]
            if isinstance(diff, subprocess.CompletedProcess):
                return diff
            return subprocess.CompletedProcess(command, 0, stdout=diff, stderr=b"")
        if command[:2] == ["gh", "api"]:
            endpoint = command[2]
            number = int(endpoint.split("/")[-2])
            source = (
                self.api_files if endpoint.endswith("/files") else self.api_comments
            )
            response = source[number]
            if isinstance(response, subprocess.CompletedProcess):
                return response
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps([response]), stderr=""
            )
        raise AssertionError(f"unexpected command: {command}")


class SettlingGh(FakeGh):
    """Serve sequenced lightweight observations before full classifications."""

    def __init__(self, observations, classifications, *, classification_checks=None):
        super().__init__(classifications)
        self.observations = list(observations)
        self.classifications = list(classifications)
        self.classification_checks = list(classification_checks or [])
        self._active_checks = None
        self._active_observation = None

    def __call__(self, command, **kwargs):
        if command[:3] == ["gh", "pr", "view"]:
            fields = command[command.index("--json") + 1]
            if fields in {
                "number,state,headRefOid",
                "number,state,baseRefName,baseRefOid,headRefOid",
            }:
                if self._active_observation is None:
                    observation = self.observations.pop(0)
                    self._active_observation = observation
                    self._active_checks = observation["checks"]
                    head_sha = observation["head_sha"]
                    state = observation.get("state", "OPEN")
                    base_ref = observation.get("base_ref", "main")
                    base_sha = observation.get("base_sha", "0" * 40)
                else:
                    observation = self._active_observation
                    self._active_observation = None
                    head_sha = observation.get(
                        "head_after_sha", observation["head_sha"]
                    )
                    state = observation.get(
                        "state_after", observation.get("state", "OPEN")
                    )
                    base_ref = observation.get(
                        "base_after_ref", observation.get("base_ref", "main")
                    )
                    base_sha = observation.get(
                        "base_after_sha", observation.get("base_sha", "0" * 40)
                    )
                self.commands.append(command)
                data = {
                    "number": int(command[3]),
                    "state": state,
                    "baseRefName": base_ref,
                    "baseRefOid": base_sha,
                    "headRefOid": head_sha,
                }
                return subprocess.CompletedProcess(
                    command, 0, stdout=json.dumps(data), stderr=""
                )
            self.prs = [self.classifications.pop(0)]
        if command[:3] == ["gh", "pr", "checks"] and self._active_checks is not None:
            checks = self._active_checks
            self._active_checks = None
            self.commands.append(command)
            if isinstance(checks, subprocess.CompletedProcess):
                return checks
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(checks), stderr=""
            )
        if command[:3] == ["gh", "pr", "checks"] and self.classification_checks:
            checks = self.classification_checks.pop(0)
            self.commands.append(command)
            if isinstance(checks, subprocess.CompletedProcess):
                return checks
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(checks), stderr=""
            )
        return super().__call__(command, **kwargs)


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def inventory_for(pr, *, checks=None, diff=DIFF):
    check_map = None if checks is None else {pr["number"]: checks}
    fake_gh = FakeGh([pr], checks=check_map, diffs={pr["number"]: diff})
    result = build_inventory(pr_number=pr["number"], now=NOW, run=fake_gh)
    return result["prs"][0], fake_gh


def test_inventory_includes_all_prs_and_qualifies_current_safe_head():
    managed = pr_data(autoMergeRequest={"mergeMethod": "REBASE"})
    unevaluated = pr_data(
        number=124,
        title="Update another example",
        headRefOid="b" * 40,
        comments=[],
        labels=[{"name": "renovate"}],
    )
    fake_gh = FakeGh([managed, unevaluated])

    result = build_inventory(now=NOW, run=fake_gh)

    assert result["repository"] == "claytono/infra"
    assert result["evaluation_max_age_seconds"] == 604800
    assert [pr["number"] for pr in result["prs"]] == [123, 124]
    assert result["prs"][0]["automerge"] is True
    assert result["prs"][0]["safety_qualified"] is True
    assert result["prs"][0]["reasons"] == []
    assert result["prs"][0]["evaluation"] == {
        "state": "current",
        "label": "renovate:safe",
        "version": 4,
        "fingerprint": FINGERPRINT,
        "current_fingerprint": FINGERPRINT,
        "evaluated_at": "2026-08-26T15:00:00Z",
    }
    assert result["prs"][1]["safety_qualified"] is False
    assert "evaluation is missing" in result["prs"][1]["reasons"]

    list_command = next(
        command for command in fake_gh.commands if command[:3] == ["gh", "pr", "list"]
    )
    assert list_command[:5] == [
        "gh",
        "pr",
        "list",
        "--state",
        "open",
    ]
    assert "--app" not in list_command
    assert list_command[-2:] == ["--limit", "9999"]


def test_inventory_returns_only_aggregate_required_check_state():
    checks = [
        {
            "name": "Lint",
            "bucket": "pass",
            "state": "SUCCESS",
            "workflow": "CI",
            "link": "https://example.test/check",
        }
    ]

    record, _ = inventory_for(pr_data(), checks=checks)

    assert record["required_checks"] == {"state": "passing"}


@pytest.mark.parametrize(
    ("checks", "reason"),
    [
        (
            subprocess.CompletedProcess(
                ["gh", "pr", "checks"],
                1,
                stdout="",
                stderr="GraphQL: Resource not accessible by integration\n",
            ),
            "GraphQL: Resource not accessible by integration",
        ),
        (
            subprocess.CompletedProcess(
                ["gh", "pr", "checks"], 1, stdout="", stderr=""
            ),
            "gh exited 1",
        ),
        # Whitespace alone says nothing; the exit status still does.
        (
            subprocess.CompletedProcess(
                ["gh", "pr", "checks"], 1, stdout="", stderr="\n"
            ),
            "gh exited 1",
        ),
        (
            subprocess.CompletedProcess(
                ["gh", "pr", "checks"], 0, stdout="{}", stderr=""
            ),
            "gh returned dict",
        ),
    ],
)
def test_inventory_reports_why_required_checks_are_unknown(checks, reason, capsys):
    record, _ = inventory_for(pr_data(), checks=checks)

    assert record["required_checks"] == {"state": "unknown"}
    assert capsys.readouterr().err == (f"PR #123: required checks unknown: {reason}\n")


def test_inventory_reports_a_gh_that_cannot_run(capsys):
    def fail(command, **kwargs):
        if command[:3] == ["gh", "pr", "checks"]:
            raise subprocess.TimeoutExpired(command, 30)
        return fake_gh(command, **kwargs)

    fake_gh = FakeGh([pr_data()])
    inventory_module.build_inventory(pr_number=123, now=NOW, run=fail)

    assert "PR #123: required checks unknown: Command" in capsys.readouterr().err


def test_inventory_lists_without_merge_state_and_reads_it_per_pr():
    fake_gh = FakeGh([pr_data(mergeStateStatus="BEHIND")])

    result = build_inventory(now=NOW, run=fake_gh)

    list_command = next(
        command for command in fake_gh.commands if command[:3] == ["gh", "pr", "list"]
    )
    list_fields = list_command[list_command.index("--json") + 1].split(",")
    assert "mergeStateStatus" not in list_fields
    assert ["gh", "pr", "view", "123", "--json", "mergeStateStatus"] in (
        fake_gh.commands
    )
    assert result["prs"][0]["merge_state_status"] == "BEHIND"
    assert "merge state is not clean (BEHIND)" in result["prs"][0]["reasons"]


class FailingMergeStateGh(FakeGh):
    def __init__(self, prs, *, response):
        super().__init__(prs)
        self.response = response

    def __call__(self, command, **kwargs):
        if command[:3] == ["gh", "pr", "view"] and command[-1] == "mergeStateStatus":
            self.commands.append(command)
            return self.response
        return super().__call__(command, **kwargs)


@pytest.mark.parametrize(
    "response",
    [
        subprocess.CompletedProcess([], 1, stdout="", stderr="HTTP 404: Not Found"),
        subprocess.CompletedProcess([], 0, stdout="[]", stderr=""),
    ],
)
def test_inventory_leaves_merge_state_unknown_when_it_cannot_be_read(response, capsys):
    fake_gh = FailingMergeStateGh([pr_data()], response=response)

    result = build_inventory(now=NOW, run=fake_gh)

    record = result["prs"][0]
    assert record["merge_state_status"] == "UNKNOWN"
    assert record["safety_qualified"] is False
    assert "merge state is not clean (UNKNOWN)" in record["reasons"]
    if response.returncode:
        assert "PR #123: merge state unknown" in capsys.readouterr().err


class FlakyListGh(FakeGh):
    def __init__(self, prs, *, failures, error):
        super().__init__(prs)
        self.failures = failures
        self.error = error
        self.list_attempts = 0

    def __call__(self, command, **kwargs):
        if command[:3] == ["gh", "pr", "list"]:
            self.list_attempts += 1
            if self.list_attempts <= self.failures:
                self.commands.append(command)
                return subprocess.CompletedProcess(
                    command, 1, stdout="", stderr=self.error
                )
        return super().__call__(command, **kwargs)


@pytest.fixture
def sleeps(monkeypatch):
    delays = []
    monkeypatch.setattr(inventory_module, "_sleep", delays.append)
    return delays


@pytest.mark.parametrize(
    "error",
    [
        "HTTP 502: 502 Bad Gateway (https://api.github.com/graphql)",
        (
            "GraphQL: Something went wrong while executing your query. This may "
            "be the result of a timeout, or it could be a GitHub bug."
        ),
    ],
)
def test_inventory_retries_transient_github_errors(error, sleeps, capsys):
    fake_gh = FlakyListGh([pr_data()], failures=2, error=error)

    result = build_inventory(now=NOW, run=fake_gh)

    assert [pr["number"] for pr in result["prs"]] == [123]
    assert fake_gh.list_attempts == 3
    assert sleeps == [10, 30]
    assert "retrying in 10 seconds" in capsys.readouterr().err


class FlakyChecksGh(FakeGh):
    def __init__(self, prs):
        super().__init__(prs)
        self.checks_attempts = 0

    def __call__(self, command, **kwargs):
        if command[:3] == ["gh", "pr", "checks"]:
            self.checks_attempts += 1
            if self.checks_attempts == 1:
                self.commands.append(command)
                return subprocess.CompletedProcess(
                    command, 1, stdout="", stderr="HTTP 502: 502 Bad Gateway"
                )
        return super().__call__(command, **kwargs)


def test_inventory_retries_a_transient_required_checks_error(sleeps):
    fake_gh = FlakyChecksGh([pr_data()])

    result = build_inventory(now=NOW, run=fake_gh)

    assert fake_gh.checks_attempts == 2
    assert sleeps == [10]
    assert result["prs"][0]["required_checks"] == {"state": "passing"}
    assert result["prs"][0]["safety_qualified"] is True


def test_inventory_gives_up_after_three_transient_github_errors(sleeps):
    fake_gh = FlakyListGh(
        [pr_data()], failures=3, error="HTTP 503: Service Unavailable"
    )

    with pytest.raises(RuntimeError, match="HTTP 503"):
        build_inventory(now=NOW, run=fake_gh)

    assert fake_gh.list_attempts == 3
    assert sleeps == [10, 30]


def test_inventory_does_not_retry_other_github_errors(sleeps):
    fake_gh = FlakyListGh([pr_data()], failures=1, error="HTTP 401: Bad credentials")

    with pytest.raises(RuntimeError, match="HTTP 401"):
        build_inventory(now=NOW, run=fake_gh)

    assert fake_gh.list_attempts == 1
    assert sleeps == []


def test_inventory_filters_non_renovate_prs_before_per_pr_reads():
    renovate_pr = pr_data()
    human_pr = pr_data(
        number=124,
        author={"login": "octocat"},
        headRefOid="b" * 40,
    )
    fake_gh = FakeGh([renovate_pr, human_pr])

    result = build_inventory(now=NOW, run=fake_gh)

    assert [pr["number"] for pr in result["prs"]] == [123]
    per_pr_commands = [
        command
        for command in fake_gh.commands
        if command[:3] in (["gh", "pr", "checks"], ["gh", "pr", "diff"])
    ]
    assert {int(command[3]) for command in per_pr_commands} == {123}


def test_inventory_filters_user_named_renovate_and_fork_prs():
    renovate_pr = pr_data()
    user_pr = pr_data(number=124, author={"login": "renovate"})
    fork_pr = pr_data(number=125, isCrossRepository=True)
    fake_gh = FakeGh([renovate_pr, user_pr, fork_pr])

    result = build_inventory(now=NOW, run=fake_gh)

    assert [pr["number"] for pr in result["prs"]] == [123]


def test_targeted_inventory_disqualifies_fork_pr():
    record, _ = inventory_for(pr_data(isCrossRepository=True))

    assert record["cross_repository"] is True
    assert record["safety_qualified"] is False
    assert record["reasons"] == ["PR is from a fork"]


def test_targeted_inventory_fetches_and_classifies_only_requested_pr():
    first = pr_data()
    selected = pr_data(number=124, headRefOid="b" * 40)
    fake_gh = FakeGh([first, selected])

    result = build_inventory(pr_number=124, now=NOW, run=fake_gh)

    assert [pr["number"] for pr in result["prs"]] == [124]
    assert any(
        command[:4] == ["gh", "pr", "view", "124"] for command in fake_gh.commands
    )
    assert not any(command[:3] == ["gh", "pr", "list"] for command in fake_gh.commands)
    assert {
        int(command[3])
        for command in fake_gh.commands
        if command[:3] in (["gh", "pr", "checks"], ["gh", "pr", "diff"])
    } == {124}


def test_inventory_fetches_every_changed_path_when_graphql_files_are_truncated():
    graphql_files = [
        {"path": f"kubernetes/example/{index}.yaml"} for index in range(100)
    ]
    api_files = [
        {"filename": f"kubernetes/example/{index}.yaml"} for index in range(100)
    ] + [{"filename": "opentofu/example/main.tf"}]
    selected = pr_data(changedFiles=101, files=graphql_files)
    fake_gh = FakeGh([selected], api_files={123: api_files})

    record = build_inventory(pr_number=123, now=NOW, run=fake_gh)["prs"][0]

    assert len(record["files"]) == 101
    assert record["files"][-1] == "opentofu/example/main.tf"
    assert record["files_complete"] is True
    assert [
        command for command in fake_gh.commands if command[:2] == ["gh", "api"]
    ] == [
        [
            "gh",
            "api",
            "repos/claytono/infra/pulls/123/files",
            "--paginate",
            "--slurp",
        ]
    ]


def test_inventory_disqualifies_pr_when_changed_paths_cannot_be_completed():
    graphql_files = [
        {"path": f"kubernetes/example/{index}.yaml"} for index in range(100)
    ]
    failed_api = subprocess.CompletedProcess(
        ["gh", "api"], 1, stdout="", stderr="rate limited"
    )
    selected = pr_data(changedFiles=101, files=graphql_files)
    fake_gh = FakeGh([selected], api_files={123: failed_api})

    record = build_inventory(pr_number=123, now=NOW, run=fake_gh)["prs"][0]

    assert record["files_complete"] is False
    assert record["safety_qualified"] is False
    assert "changed paths are incomplete" in record["reasons"]


@pytest.mark.parametrize("changed_files", [None, -1, 0])
def test_inventory_disqualifies_inconsistent_changed_file_metadata(changed_files):
    selected = pr_data(changedFiles=changed_files)
    fake_gh = FakeGh([selected])

    record = build_inventory(pr_number=123, now=NOW, run=fake_gh)["prs"][0]

    assert record["files_complete"] is False
    assert record["safety_qualified"] is False
    assert "changed paths are incomplete" in record["reasons"]
    assert not any(command[:2] == ["gh", "api"] for command in fake_gh.commands)


def test_inventory_disqualifies_malformed_paginated_file_response():
    graphql_files = [
        {"path": f"kubernetes/example/{index}.yaml"} for index in range(100)
    ]
    malformed_api = subprocess.CompletedProcess(
        ["gh", "api"], 0, stdout="not JSON", stderr=""
    )
    selected = pr_data(changedFiles=101, files=graphql_files)
    fake_gh = FakeGh([selected], api_files={123: malformed_api})

    record = build_inventory(pr_number=123, now=NOW, run=fake_gh)["prs"][0]

    assert record["files_complete"] is False
    assert record["safety_qualified"] is False
    assert "changed paths are incomplete" in record["reasons"]


def test_inventory_disqualifies_non_list_paginated_file_response():
    graphql_files = [
        {"path": f"kubernetes/example/{index}.yaml"} for index in range(100)
    ]
    malformed_api = subprocess.CompletedProcess(
        ["gh", "api"], 0, stdout=json.dumps({"unexpected": "shape"}), stderr=""
    )
    selected = pr_data(changedFiles=101, files=graphql_files)
    fake_gh = FakeGh([selected], api_files={123: malformed_api})

    record = build_inventory(pr_number=123, now=NOW, run=fake_gh)["prs"][0]

    assert record["files_complete"] is False
    assert record["safety_qualified"] is False
    assert "changed paths are incomplete" in record["reasons"]


def test_inventory_fetches_all_comments_at_the_graphql_page_boundary():
    graphql_comments = [
        {
            "author": {"login": f"user-{index}"},
            "authorAssociation": "NONE",
            "body": "not an evaluation",
            "createdAt": f"2026-08-25T12:{index % 60:02d}:00Z",
        }
        for index in range(100)
    ]
    api_comments = [
        {
            "user": {"login": f"user-{index}"},
            "author_association": "NONE",
            "body": "not an evaluation",
            "created_at": f"2026-08-25T12:{index % 60:02d}:00Z",
        }
        for index in range(100)
    ] + [
        {
            "user": {"login": "claytono"},
            "author_association": "OWNER",
            "body": sentinel(),
            "created_at": "2026-08-26T15:00:01Z",
        }
    ]
    selected = pr_data(comments=graphql_comments)
    fake_gh = FakeGh([selected], api_comments={123: api_comments})

    record = build_inventory(pr_number=123, now=NOW, run=fake_gh)["prs"][0]

    assert record["evaluation"]["state"] == "current"
    assert record["safety_qualified"] is True
    assert [
        command for command in fake_gh.commands if command[:2] == ["gh", "api"]
    ] == [
        [
            "gh",
            "api",
            "repos/claytono/infra/issues/123/comments",
            "--paginate",
            "--slurp",
        ]
    ]


def test_inventory_treats_truncated_unavailable_comments_as_unknown():
    comments = [
        {
            "author": {"login": "github-actions"},
            "authorAssociation": "NONE",
            "body": sentinel(),
            "createdAt": "2026-08-26T15:00:01Z",
        }
        for _ in range(100)
    ]
    failed_api = subprocess.CompletedProcess(
        ["gh", "api"], 1, stdout="", stderr="rate limited"
    )
    fake_gh = FakeGh([pr_data(comments=comments)], api_comments={123: failed_api})

    record = build_inventory(pr_number=123, now=NOW, run=fake_gh)["prs"][0]

    assert record["evaluation"]["state"] == "unknown"
    assert record["safety_qualified"] is False
    assert "evaluation comments are incomplete" in record["reasons"]


def test_inventory_treats_non_list_paginated_comments_as_unknown():
    comments = [
        {
            "author": {"login": "github-actions"},
            "authorAssociation": "NONE",
            "body": sentinel(),
            "createdAt": "2026-08-26T15:00:01Z",
        }
        for _ in range(100)
    ]
    malformed_api = subprocess.CompletedProcess(
        ["gh", "api"], 0, stdout=json.dumps({"unexpected": "shape"}), stderr=""
    )
    fake_gh = FakeGh([pr_data(comments=comments)], api_comments={123: malformed_api})

    record = build_inventory(pr_number=123, now=NOW, run=fake_gh)["prs"][0]

    assert record["evaluation"]["state"] == "unknown"
    assert record["safety_qualified"] is False
    assert "evaluation comments are incomplete" in record["reasons"]


def test_observe_pr_reads_only_head_and_required_checks():
    selected = pr_data(number=124, headRefOid="b" * 40)
    fake_gh = FakeGh([selected])

    result = inventory_module.observe_pr(124, run=fake_gh)

    assert result == {
        "number": 124,
        "state": "OPEN",
        "base_ref": "main",
        "base_sha": "0" * 40,
        "head_sha": "b" * 40,
        "stable": True,
        "required_checks": {
            "state": "passing",
            "checks": [{"name": "test", "bucket": "pass", "state": "SUCCESS"}],
        },
    }
    view_commands = [
        command for command in fake_gh.commands if command[:3] == ["gh", "pr", "view"]
    ]
    assert view_commands == 2 * [
        [
            "gh",
            "pr",
            "view",
            "124",
            "--json",
            "number,state,baseRefName,baseRefOid,headRefOid",
        ]
    ]
    assert not any(
        command[:3] in (["gh", "pr", "list"], ["gh", "pr", "diff"])
        for command in fake_gh.commands
    )


def test_observe_pr_marks_checks_unstable_when_head_changes_during_read():
    old_head = "a" * 40
    new_head = "b" * 40
    passing = [{"name": "Lint", "bucket": "pass", "state": "SUCCESS"}]
    fake_gh = SettlingGh(
        observations=[
            {
                "head_sha": old_head,
                "head_after_sha": new_head,
                "checks": passing,
            }
        ],
        classifications=[],
    )

    result = inventory_module.observe_pr(123, run=fake_gh)

    assert result == {
        "number": 123,
        "state": "OPEN",
        "base_ref": "main",
        "base_sha": "0" * 40,
        "head_sha": new_head,
        "stable": False,
        "required_checks": {"state": "unknown", "checks": []},
    }


def test_observe_pr_marks_checks_unstable_when_base_name_changes_during_read():
    head = "a" * 40
    base_sha = "0" * 40
    passing = [{"name": "Lint", "bucket": "pass", "state": "SUCCESS"}]
    fake_gh = SettlingGh(
        observations=[
            {
                "head_sha": head,
                "base_ref": "main",
                "base_after_ref": "release",
                "base_sha": base_sha,
                "checks": passing,
            }
        ],
        classifications=[],
    )

    result = inventory_module.observe_pr(123, run=fake_gh)

    assert result == {
        "number": 123,
        "state": "OPEN",
        "base_ref": "release",
        "base_sha": base_sha,
        "head_sha": head,
        "stable": False,
        "required_checks": {"state": "unknown", "checks": []},
    }


def test_targeted_inventory_retries_when_base_sha_changes_between_reads():
    head = "a" * 40
    old_base = "0" * 40
    new_base = "1" * 40
    passing = [{"name": "Lint", "bucket": "pass", "state": "SUCCESS"}]
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": head, "base_sha": old_base, "checks": passing},
            {"head_sha": head, "base_sha": new_base, "checks": passing},
            {"head_sha": head, "base_sha": new_base, "checks": passing},
            {"head_sha": head, "base_sha": new_base, "checks": passing},
        ],
        classifications=[
            pr_data(headRefOid=head, baseRefOid=old_base),
            pr_data(headRefOid=head, baseRefOid=new_base),
        ],
    )
    messages = []

    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=lambda _seconds: None,
        progress=messages.append,
    )

    assert result["prs"][0]["base_sha"] == new_base
    assert result["prs"][0]["safety_qualified"] is True
    assert messages == [
        (
            "PR #123 base changed while safety evidence was read; "
            "discarding it and restarting"
        )
    ]
    assert sum(command[:3] == ["gh", "pr", "diff"] for command in fake_gh.commands) == 2


def test_targeted_inventory_retries_an_observation_that_mixes_heads():
    old_head = "a" * 40
    new_head = "b" * 40
    passing = [{"name": "Lint", "bucket": "pass", "state": "SUCCESS"}]
    fake_gh = SettlingGh(
        observations=[
            {
                "head_sha": old_head,
                "head_after_sha": new_head,
                "checks": passing,
            },
            {"head_sha": new_head, "checks": passing},
            {"head_sha": new_head, "checks": passing},
        ],
        classifications=[pr_data(headRefOid=new_head)],
    )
    sleeps = []
    messages = []

    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=sleeps.append,
        progress=messages.append,
    )

    assert result["prs"][0]["head_sha"] == new_head
    assert result["prs"][0]["safety_qualified"] is True
    assert sleeps == [30]
    assert messages == [
        "PR #123 changed while required checks were read; retrying in 30 seconds"
    ]
    assert sum(command[:3] == ["gh", "pr", "diff"] for command in fake_gh.commands) == 1


def test_targeted_inventory_waits_for_a_settled_head_before_fingerprinting():
    pending = [{"name": "Render Helm Charts", "bucket": "pending", "state": "PENDING"}]
    passing = [{"name": "Render Helm Charts", "bucket": "pass", "state": "SUCCESS"}]
    settled_head = "b" * 40
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": "a" * 40, "checks": pending},
            {"head_sha": settled_head, "checks": pending},
            {"head_sha": settled_head, "checks": passing},
            {"head_sha": settled_head, "checks": passing},
        ],
        classifications=[pr_data(headRefOid=settled_head)],
    )
    sleeps = []

    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=sleeps.append,
    )

    assert result["prs"][0]["head_sha"] == settled_head
    assert result["prs"][0]["evaluation"]["current_fingerprint"] == FINGERPRINT
    assert result["prs"][0]["safety_qualified"] is True
    assert sleeps == [30, 30]
    diff_positions = [
        index
        for index, command in enumerate(fake_gh.commands)
        if command[:3] == ["gh", "pr", "diff"]
    ]
    check_positions = [
        index
        for index, command in enumerate(fake_gh.commands)
        if command[:3] == ["gh", "pr", "checks"]
    ]
    assert len(diff_positions) == 1
    assert diff_positions[0] > check_positions[2]


def test_targeted_inventory_discards_classification_when_head_changes_mid_read():
    pending = [{"name": "Render Helm Charts", "bucket": "pending", "state": "PENDING"}]
    passing = [{"name": "Render Helm Charts", "bucket": "pass", "state": "SUCCESS"}]
    old_head = "b" * 40
    settled_head = "c" * 40
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": old_head, "checks": passing},
            {"head_sha": settled_head, "checks": pending},
            {"head_sha": settled_head, "checks": passing},
            {"head_sha": settled_head, "checks": passing},
        ],
        classifications=[
            pr_data(headRefOid=old_head),
            pr_data(headRefOid=settled_head),
        ],
    )
    sleeps = []

    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=sleeps.append,
    )

    assert result["prs"][0]["head_sha"] == settled_head
    assert result["prs"][0]["safety_qualified"] is True
    assert sleeps == [30]
    assert sum(command[:3] == ["gh", "pr", "diff"] for command in fake_gh.commands) == 2


def test_targeted_inventory_times_out_as_unverified_when_checks_stay_unknown():
    unknown = subprocess.CompletedProcess(
        ["gh", "pr", "checks"], 1, stdout="not json", stderr="rate limited"
    )
    head = "a" * 40
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": head, "checks": unknown},
            {"head_sha": head, "checks": unknown},
            {"head_sha": head, "checks": unknown},
        ],
        classifications=[pr_data(headRefOid=head)],
    )
    clock = FakeClock()

    with pytest.raises(
        TimeoutError,
        match="PR #123 did not settle within 60 seconds; safety is unverified",
    ):
        inventory_module.build_settled_inventory(
            pr_number=123,
            now=NOW,
            run=fake_gh,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            timeout_seconds=60,
        )

    assert clock.sleeps == [30, 30]
    assert not any(command[:3] == ["gh", "pr", "diff"] for command in fake_gh.commands)


def test_targeted_inventory_backs_off_repeated_unknown_observations():
    unknown = subprocess.CompletedProcess(
        ["gh", "pr", "checks"], 1, stdout="not json", stderr="rate limited"
    )
    passing = [{"name": "Lint", "bucket": "pass", "state": "SUCCESS"}]
    head = "a" * 40
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": head, "checks": unknown},
            {"head_sha": head, "checks": unknown},
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
        ],
        classifications=[pr_data(headRefOid=head)],
    )
    clock = FakeClock()

    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["prs"][0]["safety_qualified"] is True
    assert clock.sleeps == [30, 60]


def test_targeted_inventory_waits_for_github_to_calculate_mergeability():
    passing = [{"name": "Lint", "bucket": "pass", "state": "SUCCESS"}]
    head = "a" * 40
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
        ],
        classifications=[
            pr_data(
                headRefOid=head,
                mergeable="UNKNOWN",
                mergeStateStatus="UNKNOWN",
            ),
            pr_data(headRefOid=head),
        ],
    )
    sleeps = []
    messages = []

    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=sleeps.append,
        progress=messages.append,
    )

    assert result["prs"][0]["safety_qualified"] is True
    assert sleeps == [30]
    assert messages == [
        (
            "PR #123 OPEN head aaaaaaaaaaaa has unknown mergeability; retrying in 30 seconds"
        )
    ]


def test_targeted_inventory_times_out_when_mergeability_stays_unknown():
    passing = [{"name": "Lint", "bucket": "pass", "state": "SUCCESS"}]
    head = "a" * 40
    unknown = pr_data(
        headRefOid=head,
        mergeable="UNKNOWN",
        mergeStateStatus="UNKNOWN",
    )
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
        ],
        classifications=[unknown, unknown],
    )
    clock = FakeClock()

    with pytest.raises(
        TimeoutError,
        match="PR #123 did not settle within 60 seconds; safety is unverified",
    ):
        inventory_module.build_settled_inventory(
            pr_number=123,
            now=NOW,
            run=fake_gh,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            timeout_seconds=60,
        )

    assert clock.sleeps == [30, 30]


def test_targeted_inventory_retries_when_classification_sees_pending_checks():
    pending = [{"name": "Render Helm Charts", "bucket": "pending", "state": "PENDING"}]
    passing = [{"name": "Render Helm Charts", "bucket": "pass", "state": "SUCCESS"}]
    head = "a" * 40
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
        ],
        classifications=[pr_data(headRefOid=head), pr_data(headRefOid=head)],
        classification_checks=[pending, passing],
    )
    sleeps = []

    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=sleeps.append,
    )

    assert result["prs"][0]["safety_qualified"] is True
    assert sleeps == []
    assert sum(command[:3] == ["gh", "pr", "diff"] for command in fake_gh.commands) == 1


def test_targeted_inventory_retries_when_final_checks_change_to_failing():
    passing = [{"name": "Lint", "bucket": "pass", "state": "SUCCESS"}]
    failing = [{"name": "Lint", "bucket": "fail", "state": "FAILURE"}]
    head = "a" * 40
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": failing},
            {"head_sha": head, "checks": failing},
            {"head_sha": head, "checks": failing},
        ],
        classifications=[pr_data(headRefOid=head), pr_data(headRefOid=head)],
        classification_checks=[passing, failing],
    )

    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=lambda _seconds: None,
    )

    record = result["prs"][0]
    assert record["required_checks"]["state"] == "failing"
    assert record["safety_qualified"] is False
    assert "required checks are failing" in record["reasons"]


def test_complete_inventory_settles_candidates_with_one_shared_deadline(monkeypatch):
    settled = {
        "number": 123,
        "state": "OPEN",
        "base_ref": "main",
        "base_sha": "0" * 40,
        "head_sha": "a" * 40,
        "required_checks": {"state": "passing"},
        "evaluation": {"state": "current", "label": "renovate:safe"},
        "safety_qualified": True,
        "reasons": [],
    }
    hung = {
        "number": 124,
        "state": "OPEN",
        "is_draft": False,
        "base_ref": "main",
        "author": "renovate[bot]",
        "files_complete": True,
        "labels": ["renovate", "renovate:evaluated", "renovate:safe"],
        "required_checks": {"state": "pending"},
        "evaluation": {
            "state": "unknown",
            "label": "renovate:safe",
            "version": 4,
            "fingerprint": FINGERPRINT,
            "evaluated_at": "2026-08-26T15:00:00Z",
        },
        "safety_qualified": False,
        "reasons": [
            "evaluation is unknown",
            "required checks are pending",
            "merge state is not clean (BLOCKED)",
        ],
    }
    initial = {
        "repository": "claytono/infra",
        "evaluation_max_age_seconds": 60,
        "prs": [dict(hung, number=123), hung],
    }
    clock = FakeClock()
    calls = []

    def fake_build_inventory(**kwargs):
        calls.append(kwargs)
        if kwargs["pr_number"] is None:
            return initial
        if kwargs["pr_number"] == 124:
            return {
                "repository": "claytono/infra",
                "evaluation_max_age_seconds": 60,
                "prs": [
                    {
                        **hung,
                        "base_sha": "0" * 40,
                        "head_sha": "b" * 40,
                    }
                ],
            }
        assert kwargs["pr_number"] == 123
        return {
            "repository": "claytono/infra",
            "evaluation_max_age_seconds": 60,
            "prs": [settled],
        }

    def fake_observe(pr_number, *, run=None):
        del run
        if pr_number == 123:
            return {
                "state": "OPEN",
                "base_ref": "main",
                "base_sha": "0" * 40,
                "head_sha": "a" * 40,
                "stable": True,
                "required_checks": {"state": "passing"},
            }
        return {
            "state": "OPEN",
            "base_ref": "main",
            "base_sha": "0" * 40,
            "head_sha": "b" * 40,
            "stable": True,
            "required_checks": {"state": "pending"},
        }

    monkeypatch.setattr(inventory_module, "build_inventory", fake_build_inventory)
    monkeypatch.setattr(inventory_module, "observe_pr", fake_observe)

    result = inventory_module.build_settling_inventory(
        evaluation_max_age_seconds=60,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        poll_interval_seconds=30,
        timeout_seconds=60,
    )

    assert result["settling"] == {
        "timeout_seconds": 60,
        "candidate_count": 2,
        "settled_count": 1,
        "timed_out_count": 1,
    }
    assert result["prs"][0] == {**settled, "settling_timed_out": False}
    assert result["prs"][1]["settling_timed_out"] is True
    assert result["prs"][1]["safety_qualified"] is False
    assert clock.sleeps == [30, 30]
    assert calls[0] == {
        "pr_number": None,
        "evaluation_max_age_seconds": 60,
        "now": None,
        "run": None,
        "fingerprint_only_terminal_checks": True,
    }


def test_complete_inventory_refreshes_qualified_prs_after_waiting(monkeypatch):
    pending = {
        "number": 123,
        "state": "OPEN",
        "is_draft": False,
        "base_ref": "main",
        "author": "renovate[bot]",
        "files_complete": True,
        "labels": ["renovate", "renovate:evaluated", "renovate:safe"],
        "required_checks": {"state": "pending"},
        "evaluation": {
            "state": "unknown",
            "label": "renovate:safe",
            "version": 4,
            "fingerprint": FINGERPRINT,
            "evaluated_at": "2026-08-26T15:00:00Z",
        },
        "safety_qualified": False,
        "reasons": ["required checks are pending"],
    }
    qualified = {
        **pending,
        "number": 124,
        "head_sha": "a" * 40,
        "required_checks": {"state": "passing"},
        "evaluation": {
            **pending["evaluation"],
            "state": "current",
            "current_fingerprint": FINGERPRINT,
        },
        "safety_qualified": True,
        "reasons": [],
    }
    rebased = {
        **qualified,
        "head_sha": "b" * 40,
        "required_checks": {"state": "pending"},
        "evaluation": {
            **qualified["evaluation"],
            "state": "stale",
            "current_fingerprint": None,
        },
        "safety_qualified": False,
        "reasons": ["required checks are pending"],
    }
    initial = {
        "repository": "claytono/infra",
        "evaluation_max_age_seconds": 60,
        "prs": [pending, qualified],
    }
    clock = FakeClock()

    def fake_build_inventory(**kwargs):
        if kwargs["pr_number"] is None:
            return initial
        record = pending if kwargs["pr_number"] == 123 else rebased
        return {
            "repository": "claytono/infra",
            "evaluation_max_age_seconds": 60,
            "prs": [dict(record)],
        }

    def fake_observe(_pr_number, *, run=None):
        del run
        return {
            "state": "OPEN",
            "base_ref": "main",
            "base_sha": "0" * 40,
            "head_sha": "a" * 40,
            "stable": True,
            "required_checks": {"state": "pending"},
        }

    monkeypatch.setattr(inventory_module, "build_inventory", fake_build_inventory)
    monkeypatch.setattr(inventory_module, "observe_pr", fake_observe)

    result = inventory_module.build_settling_inventory(
        evaluation_max_age_seconds=60,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        poll_interval_seconds=30,
        timeout_seconds=30,
    )

    assert result["prs"][1] == {**rebased, "settling_timed_out": False}


def test_complete_inventory_settles_closed_pr_with_pending_checks(monkeypatch):
    pending = {
        "number": 123,
        "state": "OPEN",
        "is_draft": False,
        "base_ref": "main",
        "base_sha": "0" * 40,
        "head_sha": "a" * 40,
        "author": "renovate[bot]",
        "files_complete": True,
        "labels": ["renovate", "renovate:evaluated", "renovate:safe"],
        "required_checks": {"state": "pending"},
        "mergeable": "UNKNOWN",
        "merge_state_status": "BLOCKED",
        "evaluation": {
            "state": "unknown",
            "label": "renovate:safe",
            "version": 4,
            "fingerprint": FINGERPRINT,
            "current_fingerprint": None,
            "evaluated_at": "2026-08-26T15:00:00Z",
        },
        "safety_qualified": False,
        "reasons": [
            "evaluation is unknown",
            "required checks are pending",
            "PR is not mergeable (UNKNOWN)",
            "merge state is not clean (BLOCKED)",
        ],
    }
    closed = {
        **pending,
        "state": "CLOSED",
        "reasons": [
            "PR is not open",
            *pending["reasons"],
        ],
    }
    clock = FakeClock()

    def fake_build_inventory(**kwargs):
        record = pending if kwargs["pr_number"] is None else closed
        return {
            "repository": "claytono/infra",
            "evaluation_max_age_seconds": 60,
            "prs": [dict(record)],
        }

    def fake_observe(_pr_number, *, run=None):
        del run
        return {
            "state": "CLOSED",
            "base_ref": "main",
            "base_sha": "0" * 40,
            "head_sha": "a" * 40,
            "stable": True,
            "required_checks": {"state": "pending"},
        }

    monkeypatch.setattr(inventory_module, "build_inventory", fake_build_inventory)
    monkeypatch.setattr(inventory_module, "observe_pr", fake_observe)

    result = inventory_module.build_settling_inventory(
        evaluation_max_age_seconds=60,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        poll_interval_seconds=30,
        timeout_seconds=60,
    )

    assert result["prs"][0] == {**closed, "settling_timed_out": False}
    assert result["settling"] == {
        "timeout_seconds": 60,
        "candidate_count": 1,
        "settled_count": 1,
        "timed_out_count": 0,
    }
    assert clock.sleeps == []


def test_complete_inventory_waits_for_github_to_calculate_mergeability(monkeypatch):
    unresolved = {
        "number": 123,
        "state": "OPEN",
        "is_draft": False,
        "base_ref": "main",
        "base_sha": "0" * 40,
        "head_sha": "a" * 40,
        "author": "renovate[bot]",
        "files_complete": True,
        "labels": ["renovate", "renovate:evaluated", "renovate:safe"],
        "required_checks": {"state": "passing"},
        "mergeable": "UNKNOWN",
        "merge_state_status": "UNKNOWN",
        "evaluation": {
            "state": "current",
            "label": "renovate:safe",
            "version": 4,
            "fingerprint": FINGERPRINT,
            "current_fingerprint": FINGERPRINT,
            "evaluated_at": "2026-08-26T15:00:00Z",
        },
        "safety_qualified": False,
        "reasons": [
            "PR is not mergeable (UNKNOWN)",
            "merge state is not clean (UNKNOWN)",
        ],
    }
    settled = {
        **unresolved,
        "mergeable": "MERGEABLE",
        "merge_state_status": "CLEAN",
        "safety_qualified": True,
        "reasons": [],
    }
    classifications = iter([unresolved, settled])
    clock = FakeClock()

    def fake_build_inventory(**kwargs):
        record = unresolved if kwargs["pr_number"] is None else next(classifications)
        return {
            "repository": "claytono/infra",
            "evaluation_max_age_seconds": 60,
            "prs": [dict(record)],
        }

    def fake_observe(_pr_number, *, run=None):
        del run
        return {
            "state": "OPEN",
            "base_ref": "main",
            "base_sha": "0" * 40,
            "head_sha": "a" * 40,
            "stable": True,
            "required_checks": {"state": "passing"},
        }

    monkeypatch.setattr(inventory_module, "build_inventory", fake_build_inventory)
    monkeypatch.setattr(inventory_module, "observe_pr", fake_observe)

    result = inventory_module.build_settling_inventory(
        evaluation_max_age_seconds=60,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        poll_interval_seconds=30,
        timeout_seconds=60,
    )

    assert result["settling"] == {
        "timeout_seconds": 60,
        "candidate_count": 1,
        "settled_count": 1,
        "timed_out_count": 0,
    }
    assert result["prs"][0] == {**settled, "settling_timed_out": False}
    assert clock.sleeps == [30]


def test_complete_inventory_times_out_when_mergeability_stays_unknown(monkeypatch):
    unresolved = {
        "number": 123,
        "state": "OPEN",
        "is_draft": False,
        "base_ref": "main",
        "base_sha": "0" * 40,
        "head_sha": "a" * 40,
        "author": "renovate[bot]",
        "files_complete": True,
        "labels": ["renovate", "renovate:evaluated", "renovate:safe"],
        "required_checks": {"state": "passing"},
        "mergeable": "UNKNOWN",
        "merge_state_status": "UNKNOWN",
        "evaluation": {
            "state": "current",
            "label": "renovate:safe",
            "version": 4,
            "fingerprint": FINGERPRINT,
            "current_fingerprint": FINGERPRINT,
            "evaluated_at": "2026-08-26T15:00:00Z",
        },
        "safety_qualified": False,
        "reasons": [
            "PR is not mergeable (UNKNOWN)",
            "merge state is not clean (UNKNOWN)",
        ],
    }
    clock = FakeClock()

    def fake_build_inventory(**kwargs):
        return {
            "repository": "claytono/infra",
            "evaluation_max_age_seconds": 60,
            "prs": [dict(unresolved)],
        }

    def fake_observe(_pr_number, *, run=None):
        del run
        return {
            "state": "OPEN",
            "base_ref": "main",
            "base_sha": "0" * 40,
            "head_sha": "a" * 40,
            "stable": True,
            "required_checks": {"state": "passing"},
        }

    monkeypatch.setattr(inventory_module, "build_inventory", fake_build_inventory)
    monkeypatch.setattr(inventory_module, "observe_pr", fake_observe)

    result = inventory_module.build_settling_inventory(
        evaluation_max_age_seconds=60,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        poll_interval_seconds=30,
        timeout_seconds=60,
    )

    assert result["settling"] == {
        "timeout_seconds": 60,
        "candidate_count": 1,
        "settled_count": 0,
        "timed_out_count": 1,
    }
    assert result["prs"][0] == {
        **unresolved,
        "reasons": [*unresolved["reasons"], "settling timed out"],
        "settling_timed_out": True,
    }
    assert clock.sleeps == [30, 30]


def test_complete_inventory_refreshes_rebased_candidate_after_timeout(monkeypatch):
    original_head = "a" * 40
    replacement_head = "b" * 40
    pending = {
        "number": 123,
        "state": "OPEN",
        "is_draft": False,
        "base_ref": "main",
        "base_sha": "0" * 40,
        "head_sha": original_head,
        "author": "renovate[bot]",
        "files_complete": True,
        "labels": ["renovate", "renovate:evaluated", "renovate:safe"],
        "required_checks": {"state": "pending"},
        "mergeable": "UNKNOWN",
        "merge_state_status": "BLOCKED",
        "evaluation": {
            "state": "unknown",
            "label": "renovate:safe",
            "version": 4,
            "fingerprint": FINGERPRINT,
            "current_fingerprint": None,
            "evaluated_at": "2026-08-26T15:00:00Z",
        },
        "safety_qualified": False,
        "reasons": [
            "evaluation is unknown",
            "required checks are pending",
            "PR is not mergeable (UNKNOWN)",
            "merge state is not clean (BLOCKED)",
        ],
    }
    refreshed = {
        **pending,
        "head_sha": replacement_head,
        "required_checks": {"state": "passing"},
        "mergeable": "MERGEABLE",
        "merge_state_status": "CLEAN",
        "evaluation": {
            **pending["evaluation"],
            "state": "current",
            "current_fingerprint": FINGERPRINT,
        },
        "safety_qualified": True,
        "reasons": [],
    }
    clock = FakeClock()

    def fake_build_inventory(**kwargs):
        record = pending if kwargs["pr_number"] is None else refreshed
        return {
            "repository": "claytono/infra",
            "evaluation_max_age_seconds": 60,
            "prs": [dict(record)],
        }

    def fake_observe(_pr_number, *, run=None):
        del run
        return {
            "state": "OPEN",
            "base_ref": "main",
            "base_sha": "0" * 40,
            "head_sha": replacement_head,
            "stable": True,
            "required_checks": {"state": "pending"},
        }

    monkeypatch.setattr(inventory_module, "build_inventory", fake_build_inventory)
    monkeypatch.setattr(inventory_module, "observe_pr", fake_observe)

    result = inventory_module.build_settling_inventory(
        evaluation_max_age_seconds=60,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        poll_interval_seconds=30,
        timeout_seconds=60,
    )

    assert result["prs"][0] == {
        **refreshed,
        "safety_qualified": False,
        "reasons": ["settling timed out"],
        "settling_timed_out": True,
    }
    assert result["settling"]["timed_out_count"] == 1


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
@pytest.mark.parametrize(
    ("check_bucket", "check_state"),
    [("pass", "SUCCESS"), ("pending", "PENDING"), ("unknown", "UNKNOWN")],
)
def test_targeted_inventory_returns_terminal_pr_without_waiting(
    state, check_bucket, check_state
):
    checks = [{"name": "Lint", "bucket": check_bucket, "state": check_state}]
    if check_bucket == "unknown":
        checks = subprocess.CompletedProcess(
            ["gh", "pr", "checks"], 1, stdout="", stderr="request failed"
        )
    fake_gh = FakeGh(
        [pr_data(state=state, mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")],
        checks={123: checks},
    )
    clock = FakeClock()
    messages = []

    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        timeout_seconds=60,
        progress=messages.append,
    )

    record = result["prs"][0]
    assert record["state"] == state
    assert record["safety_qualified"] is False
    assert "PR is not open" in record["reasons"]
    assert clock.sleeps == []
    assert messages == [f"PR #123 is {state}; returning terminal classification"]


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_targeted_inventory_retries_unstable_terminal_observation(state):
    head = "a" * 40
    unknown = subprocess.CompletedProcess(
        ["gh", "pr", "checks"], 1, stdout="", stderr="request failed"
    )
    terminal = {"head_sha": head, "checks": unknown, "state": state}
    classification = pr_data(
        state=state, mergeable="UNKNOWN", mergeStateStatus="UNKNOWN"
    )
    fake_gh = SettlingGh(
        observations=[
            terminal,
            {**terminal, "state": "OPEN", "state_after": state},
            terminal,
            terminal,
        ],
        classifications=[classification, classification],
        classification_checks=[unknown, unknown],
    )
    clock = FakeClock()

    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        timeout_seconds=60,
    )

    assert result["prs"][0]["state"] == state
    assert result["prs"][0]["safety_qualified"] is False
    assert clock.sleeps == [30]
    assert fake_gh.observations == []
    assert fake_gh.classifications == []


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_targeted_inventory_retries_when_final_pr_state_becomes_terminal(state):
    passing = [{"name": "Lint", "bucket": "pass", "state": "SUCCESS"}]
    head = "a" * 40
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing, "state": state},
            {"head_sha": head, "checks": passing, "state": state},
            {"head_sha": head, "checks": passing, "state": state},
        ],
        classifications=[
            pr_data(headRefOid=head),
            pr_data(
                headRefOid=head,
                state=state,
                mergeable="UNKNOWN",
                mergeStateStatus="UNKNOWN",
            ),
        ],
        classification_checks=[passing, passing],
    )

    clock = FakeClock()
    result = inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        timeout_seconds=30,
    )

    record = result["prs"][0]
    assert record["state"] == state
    assert record["safety_qualified"] is False
    assert "PR is not open" in record["reasons"]
    assert clock.sleeps == []


def test_targeted_inventory_times_out_if_evidence_read_crosses_deadline():
    passing = [{"name": "Lint", "bucket": "pass", "state": "SUCCESS"}]
    head = "a" * 40
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
        ],
        classifications=[pr_data(headRefOid=head)],
    )
    clock = FakeClock()

    def slow_gh(command, **kwargs):
        result = fake_gh(command, **kwargs)
        if command[:3] == ["gh", "pr", "diff"]:
            clock.now = 31
        return result

    with pytest.raises(
        TimeoutError,
        match="PR #123 did not settle within 30 seconds; safety is unverified",
    ):
        inventory_module.build_settled_inventory(
            pr_number=123,
            now=NOW,
            run=slow_gh,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            timeout_seconds=30,
        )


def test_targeted_inventory_reports_why_it_is_waiting():
    pending = [{"name": "Render Helm Charts", "bucket": "pending", "state": "PENDING"}]
    passing = [{"name": "Render Helm Charts", "bucket": "pass", "state": "SUCCESS"}]
    head = "a" * 40
    fake_gh = SettlingGh(
        observations=[
            {"head_sha": head, "checks": pending},
            {"head_sha": head, "checks": passing},
            {"head_sha": head, "checks": passing},
        ],
        classifications=[pr_data(headRefOid=head)],
    )
    messages = []

    inventory_module.build_settled_inventory(
        pr_number=123,
        now=NOW,
        run=fake_gh,
        sleep=lambda _seconds: None,
        progress=messages.append,
    )

    assert messages == [
        "PR #123 OPEN head aaaaaaaaaaaa has pending required checks; retrying in 30 seconds"
    ]


def test_inventory_handles_an_empty_queue():
    assert build_inventory(now=NOW, run=FakeGh([]))["prs"] == []


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_inventory_trusts_evaluations_posted_by_repository_members(association):
    record, _ = inventory_for(
        pr_data(
            comments=[
                {
                    "author": {"login": "claytono"},
                    "authorAssociation": association,
                    "body": sentinel(),
                    "createdAt": "2026-08-26T15:00:01Z",
                }
            ]
        )
    )

    assert record["evaluation"]["state"] == "current"
    assert record["safety_qualified"] is True


def test_inventory_rejects_evaluation_posted_by_contributor():
    record, _ = inventory_for(
        pr_data(
            comments=[
                {
                    "author": {"login": "octocat"},
                    "authorAssociation": "CONTRIBUTOR",
                    "body": sentinel(),
                    "createdAt": "2026-08-26T15:00:01Z",
                }
            ]
        )
    )

    assert record["evaluation"]["state"] == "missing"
    assert record["safety_qualified"] is False


@pytest.mark.parametrize(
    ("mutation", "expected_state", "expected_reason"),
    [
        (
            {"comments": []},
            "missing",
            "evaluation is missing",
        ),
        (
            {
                "comments": [
                    {
                        "author": {"login": "octocat"},
                        "body": sentinel(),
                        "createdAt": "2026-08-26T15:30:00Z",
                    }
                ]
            },
            "missing",
            "evaluation is missing",
        ),
        (
            {
                "comments": [
                    {
                        "author": {"login": "github-actions[bot]"},
                        "body": sentinel(version=3),
                        "createdAt": "2026-08-26T15:00:01Z",
                    }
                ]
            },
            "invalid",
            "evaluation is invalid",
        ),
        (
            {
                "comments": [
                    {
                        "author": {"login": "github-actions"},
                        "body": sentinel(evaluated_at="not-a-timestamp"),
                        "createdAt": "2026-08-26T15:00:01Z",
                    }
                ]
            },
            "invalid",
            "evaluation is invalid",
        ),
        (
            {
                "comments": [
                    {
                        "author": {"login": "github-actions"},
                        "body": sentinel(evaluated_at="2026-08-26T15:00:00"),
                        "createdAt": "2026-08-26T15:00:01Z",
                    }
                ]
            },
            "invalid",
            "evaluation is invalid",
        ),
        (
            {
                "comments": [
                    {
                        "author": {"login": "github-actions"},
                        "body": sentinel(fingerprint="wrong"),
                        "createdAt": "2026-08-26T15:00:01Z",
                    }
                ]
            },
            "mismatched",
            "evaluation is mismatched",
        ),
        (
            {
                "comments": [
                    {
                        "author": {"login": "github-actions"},
                        "body": sentinel(evaluated_at="2026-08-18T15:00:00Z"),
                        "createdAt": "2026-08-18T15:00:01Z",
                    }
                ]
            },
            "stale",
            "evaluation is stale",
        ),
        (
            {
                "comments": [
                    {
                        "author": {"login": "github-actions"},
                        "body": sentinel(evaluated_at="2026-08-26T17:00:00Z"),
                        "createdAt": "2026-08-26T17:00:01Z",
                    }
                ]
            },
            "invalid",
            "evaluation is invalid",
        ),
    ],
)
def test_inventory_rejects_untrusted_or_noncurrent_evaluations(
    mutation, expected_state, expected_reason
):
    record, _ = inventory_for(pr_data(**mutation))

    assert record["evaluation"]["state"] == expected_state
    assert record["safety_qualified"] is False
    assert expected_reason in record["reasons"]


@pytest.mark.parametrize(
    ("checks", "expected_state", "expected_reason"),
    [
        ([], "none", "required checks are missing"),
        (
            [{"name": "test", "bucket": "fail", "state": "FAILURE"}],
            "failing",
            "required checks are failing",
        ),
        (
            [{"name": "test", "bucket": "pending", "state": "PENDING"}],
            "pending",
            "required checks are pending",
        ),
        (
            subprocess.CompletedProcess(
                ["gh", "pr", "checks"],
                8,
                stdout=json.dumps(
                    [{"name": "test", "bucket": "pending", "state": "PENDING"}]
                ),
                stderr="",
            ),
            "pending",
            "required checks are pending",
        ),
        (
            subprocess.CompletedProcess(
                ["gh", "pr", "checks"],
                1,
                stdout=json.dumps(
                    [{"name": "test", "bucket": "fail", "state": "FAILURE"}]
                ),
                stderr="",
            ),
            "failing",
            "required checks are failing",
        ),
        (
            subprocess.CompletedProcess(
                ["gh", "pr", "checks"], 1, stdout="not json", stderr="boom"
            ),
            "unknown",
            "required checks are unknown",
        ),
        (
            subprocess.CompletedProcess(
                ["gh", "pr", "checks"], 1, stdout="[]", stderr="no checks"
            ),
            "none",
            "required checks are missing",
        ),
    ],
)
def test_inventory_requires_nonempty_passing_required_checks(
    checks, expected_state, expected_reason
):
    record, _ = inventory_for(pr_data(), checks=checks)

    assert record["required_checks"]["state"] == expected_state
    assert record["safety_qualified"] is False
    assert expected_reason in record["reasons"]


def test_inventory_reports_generic_gate_failures_and_hides_comment_body():
    record, _ = inventory_for(
        pr_data(
            author={"login": "octocat"},
            state="CLOSED",
            isDraft=True,
            baseRefName="develop",
            labels=[
                {"name": "renovate:evaluated"},
                {"name": "renovate:caution"},
            ],
            mergeable="CONFLICTING",
            mergeStateStatus="DIRTY",
        )
    )

    assert record["safety_qualified"] is False
    assert record["reasons"] == [
        "author is not Renovate",
        "PR is not open",
        "PR is a draft",
        "base branch is not main",
        "missing label: renovate",
        "missing label: renovate:safe",
        "disqualifying label: renovate:caution",
        "evaluation is invalid",
        "PR is not mergeable (CONFLICTING)",
        "merge state is not clean (DIRTY)",
    ]
    assert "comments" not in record
    assert "body" not in json.dumps(record)


def test_inventory_treats_unavailable_diff_as_unknown_evaluation():
    failed_diff = subprocess.CompletedProcess(
        ["gh", "pr", "diff"], 1, stdout=b"", stderr=b"boom"
    )
    record, _ = inventory_for(pr_data(), diff=failed_diff)

    assert record["evaluation"]["state"] == "unknown"
    assert record["evaluation"]["current_fingerprint"] is None
    assert "evaluation is unknown" in record["reasons"]


def test_inventory_treats_command_exceptions_as_unknown_evidence():
    fake_gh = FakeGh([pr_data()])

    def raising_gh(command, **kwargs):
        if command[:3] in (["gh", "pr", "checks"], ["gh", "pr", "diff"]):
            raise OSError("command unavailable")
        return fake_gh(command, **kwargs)

    record = build_inventory(now=NOW, run=raising_gh)["prs"][0]

    assert record["required_checks"] == {"state": "unknown"}
    assert record["evaluation"]["state"] == "unknown"


def test_inventory_rejects_negative_freshness_window():
    with pytest.raises(ValueError, match="must not be negative"):
        build_inventory(evaluation_max_age_seconds=-1, run=FakeGh([]))


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"pr_number": 0}, "PR number must be positive"),
        (
            {"pr_number": 123, "poll_interval_seconds": 0},
            "poll_interval_seconds must be positive",
        ),
    ],
)
def test_settled_inventory_rejects_nonpositive_inputs(kwargs, message):
    with pytest.raises(ValueError, match=message):
        inventory_module.build_settled_inventory(run=FakeGh([]), **kwargs)


@pytest.mark.parametrize("command", ["evaluate", "status", "inventory", "observe"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_cli_rejects_nonpositive_pr_numbers(monkeypatch, capsys, command, value):
    monkeypatch.setattr("sys.argv", ["renovate_eval.py", command, "--pr", value])

    with pytest.raises(SystemExit, match="2"):
        renovate_eval.main()

    assert "must be a positive integer" in capsys.readouterr().err


def test_cmd_inventory_prints_json(monkeypatch, capsys):
    expected = {
        "repository": "claytono/infra",
        "evaluation_max_age_seconds": 60,
        "prs": [],
    }
    monkeypatch.setattr(renovate_eval, "require_inventory_prerequisites", lambda: None)
    received = {}

    def fake_build_inventory(**kwargs):
        received.update(kwargs)
        return expected

    monkeypatch.setattr(renovate_eval, "build_inventory", fake_build_inventory)

    renovate_eval.cmd_inventory(
        argparse.Namespace(evaluation_max_age_seconds=60, pr=None)
    )

    assert json.loads(capsys.readouterr().out) == expected
    assert received == {"evaluation_max_age_seconds": 60, "pr_number": None}


def test_cmd_complete_inventory_uses_bounded_settling(monkeypatch, capsys):
    expected = {
        "repository": "claytono/infra",
        "evaluation_max_age_seconds": 60,
        "settling": {
            "timeout_seconds": 600,
            "candidate_count": 2,
            "settled_count": 1,
            "timed_out_count": 1,
        },
        "prs": [],
    }
    received = {}
    monkeypatch.setattr(renovate_eval, "require_inventory_prerequisites", lambda: None)
    monkeypatch.setattr(
        renovate_eval,
        "build_inventory",
        lambda **_kwargs: pytest.fail("settling CLI bypassed batch settling"),
    )

    def fake_build_settling_inventory(**kwargs):
        kwargs.pop("progress")("waiting for stable CI")
        received.update(kwargs)
        return expected

    monkeypatch.setattr(
        renovate_eval,
        "build_settling_inventory",
        fake_build_settling_inventory,
        raising=False,
    )

    renovate_eval.cmd_inventory(
        argparse.Namespace(
            evaluation_max_age_seconds=60,
            pr=None,
            settle_pending=True,
            settle_timeout_seconds=600,
            output=None,
        )
    )

    captured = capsys.readouterr()
    assert json.loads(captured.out) == expected
    assert captured.err == "waiting for stable CI\n"
    assert received == {
        "evaluation_max_age_seconds": 60,
        "timeout_seconds": 600,
    }


def test_inventory_cli_defaults_to_thirty_minute_settling(monkeypatch, capsys):
    received = {}
    monkeypatch.setattr(renovate_eval, "require_inventory_prerequisites", lambda: None)

    def fake_build_settling_inventory(**kwargs):
        kwargs.pop("progress")
        received.update(kwargs)
        return {
            "repository": "claytono/infra",
            "evaluation_max_age_seconds": 60,
            "prs": [],
        }

    monkeypatch.setattr(
        renovate_eval,
        "build_settling_inventory",
        fake_build_settling_inventory,
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "renovate_eval.py",
            "inventory",
            "--evaluation-max-age-seconds",
            "60",
            "--settle-pending",
        ],
    )

    renovate_eval.main()

    assert json.loads(capsys.readouterr().out)["prs"] == []
    assert received == {
        "evaluation_max_age_seconds": 60,
        "timeout_seconds": 30 * 60,
    }


def test_inventory_cli_writes_json_to_output_file(monkeypatch, capsys, tmp_path):
    expected = {
        "repository": "claytono/infra",
        "evaluation_max_age_seconds": 60,
        "prs": [],
    }
    output_path = tmp_path / "inventory.json"
    monkeypatch.setattr(renovate_eval, "require_inventory_prerequisites", lambda: None)
    monkeypatch.setattr(
        renovate_eval,
        "build_inventory",
        lambda **_kwargs: expected,
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "renovate_eval.py",
            "inventory",
            "--evaluation-max-age-seconds",
            "60",
            "--output",
            str(output_path),
        ],
    )

    renovate_eval.main()

    assert json.loads(output_path.read_text()) == expected
    assert capsys.readouterr().out == ""


def test_cmd_inventory_reports_output_write_failure(monkeypatch, tmp_path):
    expected = {
        "repository": "claytono/infra",
        "evaluation_max_age_seconds": 60,
        "prs": [],
    }
    output_path = tmp_path / "missing" / "inventory.json"
    monkeypatch.setattr(renovate_eval, "require_inventory_prerequisites", lambda: None)
    monkeypatch.setattr(
        renovate_eval,
        "build_inventory",
        lambda **_kwargs: expected,
    )

    with pytest.raises(
        SystemExit,
        match=f"Unable to write inventory JSON to {re.escape(str(output_path))}",
    ):
        renovate_eval.cmd_inventory(
            argparse.Namespace(
                evaluation_max_age_seconds=60,
                pr=None,
                output=str(output_path),
            )
        )


def test_cmd_targeted_inventory_uses_settled_classification(monkeypatch, capsys):
    expected = {
        "repository": "claytono/infra",
        "evaluation_max_age_seconds": 60,
        "prs": [{"number": 123, "head_sha": "b" * 40}],
    }
    monkeypatch.setattr(renovate_eval, "require_inventory_prerequisites", lambda: None)
    monkeypatch.setattr(
        renovate_eval,
        "build_inventory",
        lambda **kwargs: pytest.fail("targeted CLI bypassed settling"),
    )
    received = {}

    def fake_build_settled_inventory(**kwargs):
        kwargs.pop("progress")("waiting for stable CI")
        received.update(kwargs)
        return expected

    monkeypatch.setattr(
        renovate_eval,
        "build_settled_inventory",
        fake_build_settled_inventory,
        raising=False,
    )

    renovate_eval.cmd_inventory(
        argparse.Namespace(
            evaluation_max_age_seconds=60,
            pr=123,
            settle_timeout_seconds=90,
        )
    )

    captured = capsys.readouterr()
    assert json.loads(captured.out) == expected
    assert captured.err == "waiting for stable CI\n"
    assert received == {
        "evaluation_max_age_seconds": 60,
        "pr_number": 123,
        "timeout_seconds": 90,
    }


def test_cmd_targeted_inventory_reports_unverified_timeout_without_traceback(
    monkeypatch,
):
    monkeypatch.setattr(renovate_eval, "require_inventory_prerequisites", lambda: None)

    def time_out(**_kwargs):
        raise TimeoutError(
            "PR #123 did not settle within 1800 seconds; safety is unverified"
        )

    monkeypatch.setattr(renovate_eval, "build_settled_inventory", time_out)

    with pytest.raises(
        SystemExit,
        match="PR #123 did not settle within 1800 seconds; safety is unverified",
    ):
        renovate_eval.cmd_inventory(
            argparse.Namespace(
                evaluation_max_age_seconds=60,
                pr=123,
                settle_timeout_seconds=1800,
            )
        )


def test_cmd_observe_prints_compact_json(monkeypatch, capsys):
    expected = {
        "number": 123,
        "state": "OPEN",
        "head_sha": "a" * 40,
        "required_checks": {"state": "pending", "checks": []},
    }
    monkeypatch.setattr(renovate_eval, "require_inventory_prerequisites", lambda: None)
    monkeypatch.setattr(renovate_eval, "observe_pr", lambda pr_number: expected)

    renovate_eval.cmd_observe(argparse.Namespace(pr=123))

    assert json.loads(capsys.readouterr().out) == expected

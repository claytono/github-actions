"""Machine-readable inventory of open Renovate pull requests."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

from .common import (
    SENTINEL_VERSION,
    VALID_LABELS,
    gh_repo_view_command,
    is_trusted_comment_author,
    parse_sentinel,
)
from .git_fingerprint import GitFingerprinter

DEFAULT_EVALUATION_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
DISQUALIFYING_LABELS = {
    "renovate:caution",
    "renovate:breaking",
    "renovate:risk",
}

Run = Callable[..., subprocess.CompletedProcess]


# GitHub answers an overloaded or timed-out request with a 5xx status, or for
# GraphQL with this message. Both usually succeed when tried again.
_TRANSIENT_GH_ERROR = re.compile(
    r"HTTP 5\d\d\b|Something went wrong while executing your query"
)
_GH_RETRY_DELAYS_SECONDS = (10, 30)
_sleep = time.sleep


def run_gh(
    run: Run,
    command: list[str],
    *,
    timeout: int,
) -> tuple[subprocess.CompletedProcess, str]:
    """Run a read-only gh command, retrying GitHub's transient errors."""
    for delay in (*_GH_RETRY_DELAYS_SECONDS, None):
        result = run(command, capture_output=True, text=True, timeout=timeout)
        if result.returncode == 0:
            return result, ""
        detail = (
            (result.stderr or "").strip()
            or (result.stdout or "").strip()
            or "no output"
        )
        if delay is None or not _TRANSIENT_GH_ERROR.search(detail):
            return result, detail
        print(
            f"{' '.join(command)} failed: {detail}; retrying in {delay} seconds",
            file=sys.stderr,
        )
        _sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def _run_json(
    run: Run,
    command: list[str],
    *,
    timeout: int = 30,
) -> Any:
    result, detail = run_gh(run, command, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(command)} failed: {detail}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{' '.join(command)} returned invalid JSON") from exc


def _run_text(run: Run, command: list[str], *, timeout: int = 30) -> str:
    result, detail = run_gh(run, command, timeout=timeout)
    value = result.stdout.strip()
    if result.returncode != 0 or not value:
        raise RuntimeError(f"{' '.join(command)} failed: {detail or 'no output'}")
    return value


def _normalize_labels(pr: dict[str, Any]) -> list[str]:
    return [
        label["name"] if isinstance(label, dict) else str(label)
        for label in pr.get("labels") or []
    ]


def _normalize_files(pr: dict[str, Any]) -> list[str]:
    return [
        file["path"] if isinstance(file, dict) else str(file)
        for file in pr.get("files") or []
    ]


def _author_login(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("login") or "")
    return str(value or "")


def _comment_association(comment: dict[str, Any]) -> str:
    return str(
        comment.get("authorAssociation") or comment.get("author_association") or ""
    )


def _flatten_paginated_response(value: Any, *, endpoint: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise TypeError(f"gh api {endpoint} returned invalid paginated data")
    if not value:
        return []
    pages = value if all(isinstance(page, list) for page in value) else [value]
    items = [item for page in pages for item in page]
    if not all(isinstance(item, dict) for item in items):
        raise RuntimeError(f"gh api {endpoint} returned invalid paginated data")
    return items


def _fetch_paginated_items(run: Run, endpoint: str) -> list[dict[str, Any]]:
    response = _run_json(
        run,
        ["gh", "api", endpoint, "--paginate", "--slurp"],
        timeout=120,
    )
    return _flatten_paginated_response(response, endpoint=endpoint)


def _complete_changed_paths(
    run: Run,
    repository: str,
    pr: dict[str, Any],
) -> tuple[list[str], bool]:
    paths = _normalize_files(pr)
    try:
        changed_files = int(pr["changedFiles"])
    except (KeyError, TypeError, ValueError):
        return paths, False
    if changed_files < 0:
        return paths, False
    if len(paths) == changed_files:
        return paths, True
    if len(paths) > changed_files:
        return paths, False

    endpoint = f"repos/{repository}/pulls/{int(pr['number'])}/files"
    try:
        files = _fetch_paginated_items(run, endpoint)
    except (OSError, RuntimeError, TypeError, subprocess.TimeoutExpired):
        return paths, False
    complete_paths = [str(file.get("filename") or "") for file in files]
    if len(complete_paths) != changed_files or any(not path for path in complete_paths):
        return paths, False
    return complete_paths, True


def _complete_comments(
    run: Run,
    repository: str,
    pr: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    comments = pr.get("comments") or []
    if not isinstance(comments, list):
        return [], False
    if len(comments) != 100:
        return comments, True

    endpoint = f"repos/{repository}/issues/{int(pr['number'])}/comments"
    try:
        api_comments = _fetch_paginated_items(run, endpoint)
    except (OSError, RuntimeError, TypeError, subprocess.TimeoutExpired):
        return comments, False
    normalized = [
        {
            "author": comment.get("user") or comment.get("author"),
            "authorAssociation": comment.get("author_association")
            or comment.get("authorAssociation"),
            "body": comment.get("body") or "",
            "createdAt": comment.get("created_at") or comment.get("createdAt") or "",
        }
        for comment in api_comments
    ]
    return normalized, True


def _complete_bounded_collections(
    run: Run,
    repository: str,
    pr: dict[str, Any],
) -> dict[str, Any]:
    completed = dict(pr)
    paths, paths_complete = _complete_changed_paths(run, repository, pr)
    comments, comments_complete = _complete_comments(run, repository, pr)
    completed["files"] = paths
    completed["comments"] = comments
    completed["_files_complete"] = paths_complete
    completed["_comments_complete"] = comments_complete
    return completed


def is_renovate_author(author: str) -> bool:
    """Whether a PR author login belongs to the Renovate app.

    gh reports app authors as ``app/<slug>`` and the REST API as
    ``<slug>[bot]``. A plain ``renovate`` login is a user account.
    """
    return author in {"app/renovate", "renovate[bot]"}


def _is_renovate_pr(pr: dict[str, Any]) -> bool:
    """Whether a listed PR is Renovate's and comes from this repository."""
    return is_renovate_author(_author_login(pr.get("author"))) and not pr.get(
        "isCrossRepository"
    )


def _required_checks(run: Run, pr_number: int) -> dict[str, Any]:
    command = [
        "gh",
        "pr",
        "checks",
        str(pr_number),
        "--required",
        "--json",
        "name,bucket,state,workflow,link",
    ]
    try:
        result, _ = run_gh(run, command, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        _report_unknown_checks(pr_number, e)
        return {"state": "unknown", "checks": []}

    try:
        checks = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        _report_unknown_checks(
            pr_number,
            (result.stderr or "").strip() or f"gh exited {result.returncode}",
        )
        return {"state": "unknown", "checks": []}

    if not isinstance(checks, list):
        _report_unknown_checks(pr_number, f"gh returned {type(checks).__name__}")
        return {"state": "unknown", "checks": []}
    if not checks:
        return {"state": "none", "checks": []}

    buckets = {str(check.get("bucket") or "") for check in checks}
    if buckets & {"fail", "cancel"}:
        state = "failing"
    elif buckets <= {"pass", "skipping"}:
        state = "passing"
    else:
        state = "pending"
    return {"state": state, "checks": checks}


def _report_unknown_checks(pr_number: int, reason: object) -> None:
    # The pass logs only "checks unknown"; gh's reason is what tells a missing
    # token permission from a transient failure. stdout carries the JSON.
    detail = " ".join(str(reason).split()) or "no output"
    print(f"PR #{pr_number}: required checks unknown: {detail}", file=sys.stderr)


Fingerprinter = Callable[[dict[str, Any]], "str | None"]


def make_fingerprinter(repository: str, run: Run) -> GitFingerprinter:
    """Build the fingerprinter for one inventory; tests replace this."""
    return GitFingerprinter(repository, run=run)


def observe_pr(pr_number: int, *, run: Run | None = None) -> dict[str, Any]:
    """Fetch one PR's mutable head, base, and required-check state."""
    if pr_number <= 0:
        raise ValueError("PR number must be positive")
    run = run or subprocess.run
    command = [
        "gh",
        "pr",
        "view",
        str(pr_number),
        "--json",
        "number,state,baseRefName,baseRefOid,headRefOid",
    ]
    before = _run_json(run, command)
    if not isinstance(before, dict):
        raise TypeError("gh pr view returned invalid PR data")
    required_checks = _required_checks(run, pr_number)
    after = _run_json(run, command)
    if not isinstance(after, dict):
        raise TypeError("gh pr view returned invalid PR data")
    stable = (
        before.get("headRefOid") == after.get("headRefOid")
        and before.get("state") == after.get("state")
        and before.get("baseRefName") == after.get("baseRefName")
        and before.get("baseRefOid") == after.get("baseRefOid")
    )
    return {
        "number": int(after.get("number") or pr_number),
        "state": after.get("state") or "",
        "base_ref": after.get("baseRefName") or "",
        "base_sha": after.get("baseRefOid") or "",
        "head_sha": after.get("headRefOid") or "",
        "stable": stable,
        "required_checks": required_checks
        if stable
        else {"state": "unknown", "checks": []},
    }


def _latest_trusted_comment(pr: dict[str, Any]) -> str | None:
    comments = []
    for comment in pr.get("comments") or []:
        author = _author_login(comment.get("author"))
        body = comment.get("body") or ""
        if (
            is_trusted_comment_author(author, _comment_association(comment))
            and "<!-- renovate-eval-skill:" in body
        ):
            comments.append(comment)
    if not comments:
        return None
    latest = max(comments, key=lambda comment: comment.get("createdAt") or "")
    return str(latest.get("body") or "")


def _parse_evaluated_at(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _evaluation(
    pr: dict[str, Any],
    *,
    labels: list[str],
    current_fingerprint: str | None,
    now: datetime,
    max_age_seconds: int,
) -> dict[str, Any]:
    body = _latest_trusted_comment(pr)
    sentinel = parse_sentinel(body) if body else None
    result = {
        "state": "missing" if body is None else "invalid",
        "label": sentinel.get("label") if sentinel else None,
        "version": sentinel.get("version") if sentinel else None,
        "fingerprint": sentinel.get("fingerprint") if sentinel else None,
        "current_fingerprint": current_fingerprint,
        "evaluated_at": sentinel.get("evaluated_at") if sentinel else None,
    }
    if not pr.get("_comments_complete", True):
        result["state"] = "unknown"
        return result
    if sentinel is None:
        return result
    if current_fingerprint is None:
        result["state"] = "unknown"
        return result

    label = sentinel.get("label")
    evaluated_at = _parse_evaluated_at(sentinel.get("evaluated_at"))
    if (
        label not in VALID_LABELS
        or label not in labels
        or evaluated_at is None
        or evaluated_at > now
    ):
        return result
    if sentinel.get("fingerprint") != current_fingerprint:
        result["state"] = "mismatched"
    elif (now - evaluated_at).total_seconds() > max_age_seconds:
        result["state"] = "stale"
    else:
        result["state"] = "current"
    return result


def _qualification_reasons(
    pr: dict[str, Any],
    *,
    author: str,
    labels: list[str],
    required_checks: dict[str, Any],
    evaluation: dict[str, Any],
) -> list[str]:
    reasons = []
    if not pr.get("_files_complete", True):
        reasons.append("changed paths are incomplete")
    if not pr.get("_comments_complete", True):
        reasons.append("evaluation comments are incomplete")
    if not is_renovate_author(author):
        reasons.append("author is not Renovate")
    if pr.get("isCrossRepository"):
        reasons.append("PR is from a fork")
    if pr.get("state") != "OPEN":
        reasons.append("PR is not open")
    if pr.get("isDraft"):
        reasons.append("PR is a draft")
    if pr.get("baseRefName") != "main":
        reasons.append("base branch is not main")

    for required_label in ("renovate", "renovate:evaluated", "renovate:safe"):
        if required_label not in labels:
            reasons.append(f"missing label: {required_label}")
    for label in sorted(DISQUALIFYING_LABELS & set(labels)):
        reasons.append(f"disqualifying label: {label}")

    evaluation_state = evaluation["state"]
    if evaluation_state != "current":
        reasons.append(f"evaluation is {evaluation_state}")
    if evaluation.get("label") != "renovate:safe":
        reasons.append("evaluation verdict is not renovate:safe")

    checks_state = required_checks["state"]
    if checks_state != "passing":
        checks_reason = "missing" if checks_state == "none" else checks_state
        reasons.append(f"required checks are {checks_reason}")

    mergeable = str(pr.get("mergeable") or "UNKNOWN")
    if mergeable != "MERGEABLE":
        reasons.append(f"PR is not mergeable ({mergeable})")
    merge_state = str(pr.get("mergeStateStatus") or "UNKNOWN")
    if merge_state != "CLEAN":
        reasons.append(f"merge state is not clean ({merge_state})")
    return reasons


def _inventory_pr(
    run: Run,
    pr: dict[str, Any],
    *,
    now: datetime,
    max_age_seconds: int,
    fingerprint: Fingerprinter,
    fingerprint_only_terminal_checks: bool = False,
) -> dict[str, Any]:
    number = int(pr["number"])
    labels = _normalize_labels(pr)
    author = _author_login(pr.get("author"))
    required_checks = _required_checks(run, number)
    current_fingerprint = None
    if not fingerprint_only_terminal_checks or required_checks["state"] not in {
        "pending",
        "unknown",
    }:
        try:
            current_fingerprint = fingerprint(pr)
        except (OSError, subprocess.TimeoutExpired):
            current_fingerprint = None
    evaluation = _evaluation(
        pr,
        labels=labels,
        current_fingerprint=current_fingerprint,
        now=now,
        max_age_seconds=max_age_seconds,
    )
    reasons = _qualification_reasons(
        pr,
        author=author,
        labels=labels,
        required_checks=required_checks,
        evaluation=evaluation,
    )
    return {
        "number": number,
        "title": pr.get("title") or "",
        "url": pr.get("url") or "",
        "author": author,
        "state": pr.get("state") or "",
        "is_draft": bool(pr.get("isDraft")),
        "cross_repository": bool(pr.get("isCrossRepository")),
        "base_ref": pr.get("baseRefName") or "",
        "base_sha": pr.get("baseRefOid") or "",
        "head_sha": pr.get("headRefOid") or "",
        "files": _normalize_files(pr),
        "files_complete": bool(pr.get("_files_complete", True)),
        "labels": labels,
        "mergeable": pr.get("mergeable") or "UNKNOWN",
        "merge_state_status": pr.get("mergeStateStatus") or "UNKNOWN",
        "automerge": pr.get("autoMergeRequest") is not None,
        "required_checks": {"state": required_checks["state"]},
        "evaluation": evaluation,
        "safety_qualified": not reasons,
        "reasons": reasons,
    }


def _with_merge_state(run: Run, pr: dict[str, Any]) -> dict[str, Any]:
    """Add the PR's mergeStateStatus, or leave it unknown if GitHub fails."""
    number = int(pr["number"])
    try:
        view = _run_json(
            run, ["gh", "pr", "view", str(number), "--json", "mergeStateStatus"]
        )
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"PR #{number}: merge state unknown: {exc}", file=sys.stderr)
        return pr
    if not isinstance(view, dict):
        return pr
    return {**pr, "mergeStateStatus": view.get("mergeStateStatus")}


def build_inventory(
    *,
    pr_number: int | None = None,
    evaluation_max_age_seconds: int = DEFAULT_EVALUATION_MAX_AGE_SECONDS,
    now: datetime | None = None,
    run: Run | None = None,
    fingerprint_only_terminal_checks: bool = False,
) -> dict[str, Any]:
    """Fetch and classify every open Renovate PR or one selected PR."""
    if evaluation_max_age_seconds < 0:
        raise ValueError("evaluation_max_age_seconds must not be negative")
    if pr_number is not None and pr_number <= 0:
        raise ValueError("PR number must be positive")
    run = run or subprocess.run
    now = now or datetime.now(UTC)

    repository = _run_text(
        run,
        gh_repo_view_command("--json", "nameWithOwner", "-q", ".nameWithOwner"),
    )

    # GitHub works out mergeStateStatus for each PR while answering, which
    # makes it most of the cost of listing every open PR and can push the
    # list past GitHub's query time limit. The list leaves it out, and each
    # Renovate PR's is fetched on its own while classifying.
    list_fields = (
        "number,title,url,author,state,isDraft,isCrossRepository,"
        "baseRefName,baseRefOid,headRefOid,"
        "changedFiles,files,labels,"
        "mergeable,autoMergeRequest,comments"
    )
    if pr_number is not None:
        pr = _run_json(
            run,
            [
                "gh",
                "pr",
                "view",
                str(pr_number),
                "--json",
                f"{list_fields},mergeStateStatus",
            ],
        )
        if not isinstance(pr, dict):
            raise RuntimeError("gh pr view returned invalid PR data")
        prs = [pr]
    else:
        # Avoid gh's search filters here. Their cached schema feature-detection
        # response can replay a rate-limit error after the quota has reset.
        prs = _run_json(
            run,
            [
                "gh",
                "pr",
                "list",
                "--state",
                "open",
                "--json",
                list_fields,
                "--limit",
                "9999",
            ],
        )
        if not isinstance(prs, list):
            raise RuntimeError("gh pr list returned an invalid PR list")
        prs = [pr for pr in prs if _is_renovate_pr(pr)]

    fingerprint = make_fingerprinter(repository, run)
    if prs and hasattr(fingerprint, "prefetch"):
        # One fetch for every base branch and PR head instead of one per PR.
        fingerprint.prefetch(prs)

    def classify(pr: dict[str, Any]) -> dict[str, Any]:
        if "mergeStateStatus" not in pr:
            pr = _with_merge_state(run, pr)
        pr = _complete_bounded_collections(run, repository, pr)
        return _inventory_pr(
            run,
            pr,
            now=now,
            max_age_seconds=evaluation_max_age_seconds,
            fingerprint=fingerprint,
            fingerprint_only_terminal_checks=fingerprint_only_terminal_checks,
        )

    if prs:
        with ThreadPoolExecutor(max_workers=min(8, len(prs))) as executor:
            records = list(executor.map(classify, prs))
    else:
        records = []

    return {
        "repository": repository,
        "evaluation_max_age_seconds": evaluation_max_age_seconds,
        "prs": records,
    }


def _is_settling_candidate(record: dict[str, Any]) -> bool:
    """Return whether settling CI or mergeability could qualify this record."""
    labels = set(record.get("labels") or [])
    evaluation = record.get("evaluation") or {}
    checks_state = (record.get("required_checks") or {}).get("state")
    mergeability_reasons = {
        "PR is not mergeable (UNKNOWN)",
        "merge state is not clean (UNKNOWN)",
    }
    reasons = set(record.get("reasons") or [])
    mergeability_unresolved = (
        checks_state == "passing"
        and (
            record.get("mergeable") == "UNKNOWN"
            or record.get("merge_state_status") == "UNKNOWN"
        )
        and bool(reasons)
        and reasons <= mergeability_reasons
    )
    return (
        record.get("state") == "OPEN"
        and not record.get("is_draft")
        and record.get("base_ref") == "main"
        and is_renovate_author(str(record.get("author") or ""))
        and not record.get("cross_repository")
        and bool(record.get("files_complete"))
        and {"renovate", "renovate:evaluated", "renovate:safe"} <= labels
        and not DISQUALIFYING_LABELS & labels
        and evaluation.get("label") == "renovate:safe"
        and evaluation.get("version") == SENTINEL_VERSION
        and bool(evaluation.get("fingerprint"))
        and bool(evaluation.get("evaluated_at"))
        and (checks_state in {"pending", "unknown"} or mergeability_unresolved)
    )


def build_settling_inventory(
    *,
    evaluation_max_age_seconds: int = DEFAULT_EVALUATION_MAX_AGE_SECONDS,
    now: datetime | None = None,
    run: Run | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    poll_interval_seconds: float = 30,
    timeout_seconds: float = 30 * 60,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Settle potentially safe PRs under one deadline, then return the queue."""
    if poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")

    inventory = build_inventory(
        pr_number=None,
        evaluation_max_age_seconds=evaluation_max_age_seconds,
        now=now,
        run=run,
        fingerprint_only_terminal_checks=True,
    )
    records = inventory["prs"]
    candidates = {
        record["number"]: index
        for index, record in enumerate(records)
        if _is_settling_candidate(record)
    }
    qualified_non_candidates = {
        record["number"]: index
        for index, record in enumerate(records)
        if record["safety_qualified"] and record["number"] not in candidates
    }
    pending = set(candidates)
    deadline = monotonic() + timeout_seconds

    for record in records:
        record["settling_timed_out"] = False

    while pending and monotonic() < deadline:
        numbers = sorted(pending)
        with ThreadPoolExecutor(max_workers=min(8, len(numbers))) as executor:
            observations = dict(
                zip(
                    numbers,
                    executor.map(lambda number: observe_pr(number, run=run), numbers),
                )
            )

        terminal = [
            number
            for number, observation in observations.items()
            if observation["stable"]
            and (
                observation["state"] != "OPEN"
                or observation["required_checks"]["state"] not in {"pending", "unknown"}
            )
        ]

        def classify_settled_pr(
            number: int,
            current_observations: dict[int, dict[str, Any]] = observations,
        ) -> tuple[int, dict[str, Any] | None]:
            observation = current_observations[number]
            targeted = build_inventory(
                pr_number=number,
                evaluation_max_age_seconds=evaluation_max_age_seconds,
                now=now,
                run=run,
                fingerprint_only_terminal_checks=True,
            )
            final_observation = observe_pr(number, run=run)
            record = targeted["prs"][0]
            identity = (
                record["state"],
                record["base_ref"],
                record["base_sha"],
                record["head_sha"],
                record["required_checks"]["state"],
            )
            final_identity = (
                final_observation["state"],
                final_observation["base_ref"],
                final_observation["base_sha"],
                final_observation["head_sha"],
                final_observation["required_checks"]["state"],
            )
            observed_identity = (
                observation["state"],
                observation["base_ref"],
                observation["base_sha"],
                observation["head_sha"],
                observation["required_checks"]["state"],
            )
            if (
                not final_observation["stable"]
                or identity != observed_identity
                or identity != final_identity
                or (
                    record["state"] == "OPEN"
                    and record["required_checks"]["state"] in {"pending", "unknown"}
                )
                or _is_settling_candidate(record)
            ):
                return number, None
            record["settling_timed_out"] = False
            return number, record

        if terminal:
            with ThreadPoolExecutor(max_workers=min(8, len(terminal))) as executor:
                for number, record in executor.map(classify_settled_pr, terminal):
                    if record is not None:
                        records[candidates[number]] = record
                        pending.remove(number)

        if pending:
            remaining = deadline - monotonic()
            if remaining > 0:
                if progress is not None:
                    progress(
                        f"Waiting for {len(pending)} potentially safe Renovate "
                        "PR(s) to settle required checks and mergeability"
                    )
                sleep(min(poll_interval_seconds, remaining))

    def refresh_timed_out(number: int) -> tuple[int, dict[str, Any]]:
        refreshed = build_inventory(
            pr_number=number,
            evaluation_max_age_seconds=evaluation_max_age_seconds,
            now=now,
            run=run,
            fingerprint_only_terminal_checks=True,
        )["prs"][0]
        refreshed["safety_qualified"] = False
        reasons = list(refreshed.get("reasons") or [])
        if "settling timed out" not in reasons:
            reasons.append("settling timed out")
        refreshed["reasons"] = reasons
        refreshed["settling_timed_out"] = True
        return number, refreshed

    if pending:
        numbers = sorted(pending)
        with ThreadPoolExecutor(max_workers=min(8, len(numbers))) as executor:
            for number, record in executor.map(refresh_timed_out, numbers):
                records[candidates[number]] = record

    def refresh_qualified_non_candidate(number: int) -> tuple[int, dict[str, Any]]:
        refreshed = build_inventory(
            pr_number=number,
            evaluation_max_age_seconds=evaluation_max_age_seconds,
            now=now,
            run=run,
            fingerprint_only_terminal_checks=True,
        )["prs"][0]
        refreshed["settling_timed_out"] = False
        return number, refreshed

    if candidates and qualified_non_candidates:
        numbers = sorted(qualified_non_candidates)
        with ThreadPoolExecutor(max_workers=min(8, len(numbers))) as executor:
            for number, record in executor.map(
                refresh_qualified_non_candidate, numbers
            ):
                records[qualified_non_candidates[number]] = record

    candidate_count = len(candidates)
    timed_out_count = len(pending)
    inventory["settling"] = {
        "timeout_seconds": timeout_seconds,
        "candidate_count": candidate_count,
        "settled_count": candidate_count - timed_out_count,
        "timed_out_count": timed_out_count,
    }
    return inventory


def build_settled_inventory(
    *,
    pr_number: int,
    evaluation_max_age_seconds: int = DEFAULT_EVALUATION_MAX_AGE_SECONDS,
    now: datetime | None = None,
    run: Run | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    poll_interval_seconds: float = 30,
    timeout_seconds: float = 30 * 60,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Wait for one PR's checks and mergeability on a stable head and base."""
    if pr_number <= 0:
        raise ValueError("PR number must be positive")
    if poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    run = run or subprocess.run
    deadline = monotonic() + timeout_seconds
    last_observed_head: str | None = None
    unknown_delay = poll_interval_seconds

    def ensure_before_deadline() -> float:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"PR #{pr_number} did not settle within "
                f"{timeout_seconds:g} seconds; safety is unverified"
            )
        return remaining

    def wait(delay: float) -> None:
        remaining = ensure_before_deadline()
        sleep(min(delay, remaining))

    def wait_for_observation(observation: dict[str, Any]) -> bool:
        nonlocal last_observed_head, unknown_delay
        if not observation["stable"]:
            last_observed_head = observation["head_sha"]
            unknown_delay = poll_interval_seconds
            if progress is not None:
                progress(
                    f"PR #{pr_number} changed while required checks were read; "
                    f"retrying in {poll_interval_seconds:g} seconds"
                )
            wait(poll_interval_seconds)
            return True
        if observation["state"] != "OPEN":
            return False
        head_sha = observation["head_sha"]
        if head_sha != last_observed_head:
            last_observed_head = head_sha
            unknown_delay = poll_interval_seconds
        checks_state = observation["required_checks"]["state"]
        if checks_state == "unknown":
            if progress is not None:
                progress(
                    f"PR #{pr_number} OPEN head {head_sha[:12]} has unknown required-check "
                    f"state; retrying in {unknown_delay:g} seconds"
                )
            wait(unknown_delay)
            unknown_delay = min(unknown_delay * 2, 120)
            return True
        if checks_state == "pending":
            unknown_delay = poll_interval_seconds
            if progress is not None:
                progress(
                    f"PR #{pr_number} OPEN head {head_sha[:12]} has pending required "
                    f"checks; retrying in {poll_interval_seconds:g} seconds"
                )
            wait(poll_interval_seconds)
            return True
        unknown_delay = poll_interval_seconds
        return False

    while True:
        ensure_before_deadline()
        observation = observe_pr(pr_number, run=run)
        if wait_for_observation(observation):
            continue

        expected_head = observation["head_sha"]
        expected_base = (observation["base_ref"], observation["base_sha"])
        inventory = build_inventory(
            pr_number=pr_number,
            evaluation_max_age_seconds=evaluation_max_age_seconds,
            now=now,
            run=run,
            fingerprint_only_terminal_checks=True,
        )
        final_observation = observe_pr(pr_number, run=run)
        ensure_before_deadline()
        record = inventory["prs"][0]

        head_changed = (
            record["head_sha"] != expected_head
            or final_observation["head_sha"] != expected_head
        )
        base_changed = (record["base_ref"], record["base_sha"]) != expected_base or (
            final_observation["base_ref"],
            final_observation["base_sha"],
        ) != expected_base
        if head_changed or base_changed:
            if progress is not None:
                changed_identity = "head" if head_changed else "base"
                progress(
                    f"PR #{pr_number} {changed_identity} changed while safety "
                    "evidence was read; "
                    "discarding it and restarting"
                )
            wait_for_observation(final_observation)
            continue
        classification_observation = {
            "state": record["state"],
            "base_ref": record["base_ref"],
            "base_sha": record["base_sha"],
            "head_sha": record["head_sha"],
            "stable": True,
            "required_checks": record["required_checks"],
        }
        if (
            classification_observation["state"] != final_observation["state"]
            or classification_observation["required_checks"]["state"]
            != final_observation["required_checks"]["state"]
        ):
            if progress is not None:
                progress(
                    f"PR #{pr_number} state changed while safety evidence was read; "
                    "discarding it and restarting"
                )
            wait_for_observation(final_observation)
            continue
        if wait_for_observation(classification_observation):
            continue
        if wait_for_observation(final_observation):
            continue
        if record["state"] in {"CLOSED", "MERGED"}:
            if progress is not None:
                progress(
                    f"PR #{pr_number} is {record['state']}; "
                    "returning terminal classification"
                )
            return inventory
        if (
            record["mergeable"] == "UNKNOWN"
            or record["merge_state_status"] == "UNKNOWN"
        ):
            if progress is not None:
                progress(
                    f"PR #{pr_number} OPEN head {record['head_sha'][:12]} has unknown "
                    f"mergeability; retrying in {poll_interval_seconds:g} seconds"
                )
            wait(poll_interval_seconds)
            continue
        return inventory

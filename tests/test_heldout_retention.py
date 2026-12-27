"""Only synthetic captures and responses. No sample, suffix file, browser or network."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from benchmarks.heldout import run as run_module
from benchmarks.heldout.run import (
    Capture,
    CaptureRecord,
    Landing,
    Robots,
    RobotsUnreachable,
    RunFiles,
    Visit,
    WccRecord,
    key_of,
    load_index,
    load_wcc,
    visit_candidates,
)
from benchmarks.heldout.sample import Candidate

CANDIDATE = Candidate("top-1k", 1, "https://fixture.test", 1_000)
KEY = key_of(CANDIDATE)
HOP = "https://derived.test/first"
FINAL = "https://derived.test/last"
WCC_HOP = "https://derived.test/wcc-only-hop"
WCC = "https://derived.test/wcc"


async def _capture(url: str, shot: Path, text: Path, record: CaptureRecord) -> None:
    shot.write_bytes(b"derived image")
    text.write_text("derived text", encoding="utf-8")
    record.title = "derived title"
    record.http_status = 200
    record.final_url = FINAL
    record.documents.extend([url, HOP, HOP, FINAL])


async def _visit(url: str, record: WccRecord) -> None:
    record.documents = [url, WCC_HOP, HOP, WCC_HOP, WCC]
    record.final_url = WCC
    record.offered = [{"labels": ["derived label"], "names": ["derived name"]}]
    record.result_list = ["derived result"]
    record.result_list_names = ["derived accessible name"]
    record.unbound = ["derived reason"]
    record.forms_seen = record.interactive_elements = 2


async def _run(
    files: RunFiles,
    logs: list[str],
    *,
    robots: Robots = lambda _: None,
    take_capture: Capture = _capture,
    visit: Visit = _visit,
    landing: Landing = lambda url, kept: None,
    seconds: float = 10,
) -> int:
    counts = await visit_candidates(
        files,
        [CANDIDATE],
        robots=robots,
        take_capture=take_capture,
        visit=visit,
        landing=landing,
        per_stratum=1,
        candidate_timeout=seconds,
        pause_seconds=0,
        log=logs.append,
    )
    return counts[CANDIDATE.stratum]


def _assert_discarded(files: RunFiles, status: str, logs: list[str]) -> None:
    record = load_index(files)[KEY]
    assert record.reason and "derived" not in "".join(logs)
    assert record == CaptureRecord(
        KEY,
        CANDIDATE.stratum,
        CANDIDATE.position,
        CANDIDATE.origin,
        CANDIDATE.url,
        status=status,
        reason=record.reason,
    )
    assert load_wcc(files) == {}
    assert {p for p in files.out.rglob("*") if p.is_file()} <= {files.index, files.wcc}
    for path in (files.index, files.wcc):
        if path.exists():
            assert b"derived" not in path.read_bytes()


@pytest.mark.parametrize("where", [CANDIDATE.url, HOP, FINAL, WCC_HOP, WCC])
@pytest.mark.parametrize("problem", ["refused", "unreachable", "malformed"])
async def test_no_artifacts_when_permission_fails(tmp_path: Path, where: str, problem: str) -> None:
    files = RunFiles(tmp_path)
    logs: list[str] = []
    asked: list[str] = []
    visited: list[str] = []

    def robots(url: str) -> str | None:
        asked.append(url)
        if url != where:
            return None
        if problem == "unreachable":
            raise RobotsUnreachable("derived failure")
        if problem == "malformed":
            raise ValueError("derived redirect")
        return "derived refusal"

    async def visit(url: str, record: WccRecord) -> None:
        visited.append(url)
        await _visit(url, record)

    assert await _run(files, logs, robots=robots, visit=visit) == 0
    order = [CANDIDATE.url, HOP, FINAL, WCC_HOP, WCC]
    assert asked == order[: order.index(where) + 1]
    assert visited == ([CANDIDATE.url] if where in (WCC_HOP, WCC) else [])
    status = {
        "refused": "robots" if where == CANDIDATE.url else "landed_elsewhere",
        "unreachable": "unreachable",
        "malformed": "failed",
    }[problem]
    _assert_discarded(files, status, logs)


@pytest.mark.parametrize("where", [FINAL, WCC_HOP, WCC])
async def test_pending_files_are_not_published_on_timeout(tmp_path: Path, where: str) -> None:
    files = RunFiles(tmp_path)
    release = threading.Event()
    pending: list[list[Path]] = []
    logs: list[str] = []

    def robots(url: str) -> None:
        if url == where:
            pending.append(list(files.captures.rglob("*")))
            release.wait(5)

    try:
        assert await _run(files, logs, robots=robots, seconds=0.2) == 0
    finally:
        release.set()
    assert pending == [[]]
    _assert_discarded(files, "failed", logs)
    assert "timed out" in load_index(files)[KEY].reason


@pytest.mark.parametrize("where", [FINAL, WCC])
@pytest.mark.parametrize("rule", ["E2", "E4"])
async def test_excluded_hosts_and_partial_results_are_not_kept(
    tmp_path: Path, where: str, rule: str
) -> None:
    files = RunFiles(tmp_path)
    logs: list[str] = []
    await _run(files, logs, landing=lambda url, _: f"{rule}: {url}" if url == where else None)
    _assert_discarded(files, "landed_elsewhere", logs)
    assert rule in load_index(files)[KEY].reason


async def test_unchecked_wcc_failure_or_partial_capture_leaves_nothing(tmp_path: Path) -> None:
    async def partial(url: str, shot: Path, text: Path, record: CaptureRecord) -> None:
        await _capture(url, shot, text, record)
        raise RuntimeError("derived error")

    async def broken(url: str, record: WccRecord) -> None:
        await _visit(url, record)
        record.documents = [url]
        record.error = "derived error"

    for capture in (partial, _capture):
        files = RunFiles(tmp_path / capture.__name__)
        logs: list[str] = []
        await _run(files, logs, take_capture=capture, visit=broken)
        _assert_discarded(files, "failed", logs)


@pytest.mark.parametrize("failure", ["capture", "wcc", "navigation_blocked", "session_failed"])
async def test_unknown_address_or_blocked_navigation_discards_both_visits(
    tmp_path: Path, failure: str
) -> None:
    async def capture(url: str, shot: Path, text: Path, record: CaptureRecord) -> None:
        await _capture(url, shot, text, record)
        if failure == "capture":
            record.final_url = ""

    async def visit(url: str, record: WccRecord) -> None:
        await _visit(url, record)
        record.final_url = "" if failure == "wcc" else url
        record.documents = [url]
        if failure in ("navigation_blocked", "session_failed"):
            record.error = f"{failure}: derived driver message"

    files = RunFiles(tmp_path)
    logs: list[str] = []
    assert await _run(files, logs, take_capture=capture, visit=visit) == 0
    _assert_discarded(files, "failed", logs)


@pytest.mark.parametrize("failure", ["timeout", "swallowed", "raised", "unknown", "unchecked_hop"])
async def test_unconfirmed_wcc_failure_discards_both_visits(tmp_path: Path, failure: str) -> None:
    files = RunFiles(tmp_path)
    logs: list[str] = []
    asked: list[str] = []

    async def broken(url: str, record: WccRecord) -> None:
        await _visit(url, record)
        record.final_url = ""
        if failure != "unchecked_hop":
            record.documents = [url]
        if failure in ("timeout", "swallowed"):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if failure == "timeout":
                    raise
                record.final_url = FINAL
                return
        if failure == "raised":
            raise RuntimeError("derived error")
        if failure == "unchecked_hop":
            record.final_url = FINAL  # Both endpoints are permitted, but not the whole route.
        record.error = "limit_exceeded: derived error"

    assert await _run(files, logs, robots=asked.append, visit=broken, seconds=0.2) == 0
    assert asked == [CANDIDATE.url, HOP, FINAL]
    _assert_discarded(files, "failed", logs)
    if failure in ("timeout", "swallowed"):
        assert load_index(files)[KEY].reason == "timed out after 0.2 s during the WCC visit"


async def test_confirmed_route_failure_keeps_only_the_allowed_capture(tmp_path: Path) -> None:
    files = RunFiles(tmp_path)
    asked: list[str] = []

    async def broken(url: str, record: WccRecord) -> None:
        await _visit(url, record)
        record.documents = [url, FINAL, HOP, FINAL]
        record.final_url = FINAL
        record.error = "limit_exceeded: derived driver message"

    assert await _run(files, [], robots=asked.append, visit=broken) == 0
    assert asked == [CANDIDATE.url, HOP, FINAL]
    record = load_index(files)[KEY]
    assert record.status == "captured" and not record.wcc_complete
    assert (files.captures / record.screenshot).is_file()
    assert (files.captures / record.text).is_file()
    assert load_wcc(files)[KEY] == WccRecord(KEY, CANDIDATE.url, error="limit_exceeded")


@pytest.mark.parametrize("mode", ["allowed", "refused", "unobserved"])
async def test_wcc_visit_tracks_its_own_route_to_the_same_landing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # Exercise wcc_visit's actual driver wiring, without opening a session or a store.
    class Coordinator:
        def __init__(self, driver: run_module._VisibleTextDriver, *args: object, **kw: object):
            self.trace = driver.admission

        async def open_session(self, request: object) -> SimpleNamespace:
            if self.trace is not None and mode != "unobserved":
                for url in (CANDIDATE.url, WCC_HOP, HOP, FINAL):
                    await self.trace.admit(url, allow_private_network=False)
                    self.trace.observe(url, 200 if url == FINAL else 302, None)
            return SimpleNamespace(session_id="synthetic")

        async def inspect_page(self, session_id: str) -> SimpleNamespace:
            snapshot = SimpleNamespace(url=FINAL, elements=[], collections=[])
            return SimpleNamespace(snapshot=snapshot, capabilities=[], unbound=[], report=None)

    monkeypatch.setattr(run_module, "Coordinator", Coordinator)
    monkeypatch.setattr(run_module, "Store", Mock())
    monkeypatch.setattr(
        run_module._VisibleTextDriver, "extract_elements", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(run_module._VisibleTextDriver, "shutdown", AsyncMock())
    files = RunFiles(tmp_path)
    logs: list[str] = []
    asked: list[str] = []

    def robots(url: str) -> str | None:
        asked.append(url)
        return "derived refusal" if mode == "refused" and url == WCC_HOP else None

    count = await _run(files, logs, robots=robots, visit=run_module.wcc_visit)
    assert asked == [CANDIDATE.url, HOP, FINAL] + ([] if mode == "unobserved" else [WCC_HOP])
    if mode == "allowed":
        assert count == 1 and load_wcc(files)[KEY].final_url == FINAL
        assert "documents" not in json.loads(files.wcc.read_bytes())[0]
        assert WCC_HOP not in files.wcc.read_text(encoding="utf-8")
    else:
        assert count == 0
        _assert_discarded(files, "failed" if mode == "unobserved" else "landed_elsewhere", logs)


async def test_cancellation_discards_staged_files(tmp_path: Path) -> None:
    paths: list[Path] = []

    async def cancelled(url: str, shot: Path, text: Path, record: CaptureRecord) -> None:
        await _capture(url, shot, text, record)
        paths.extend([shot, text])
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _run(RunFiles(tmp_path), [], take_capture=cancelled)
    assert paths and not any(path.exists() for path in paths)
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


async def test_allowed_result_and_interrupted_retry_then_refusal(tmp_path: Path) -> None:
    files = RunFiles(tmp_path)
    assert await _run(files, []) == 1
    record = load_index(files)[KEY]
    assert record.wcc_complete and record.final_url == FINAL and record.title == "derived title"
    for name, digest in (
        (record.screenshot, record.screenshot_sha256),
        (record.text, record.text_sha256),
    ):
        assert hashlib.sha256((files.captures / name).read_bytes()).hexdigest() == digest
    assert load_wcc(files)[KEY].result_list == ["derived result"]

    # A stopped retry left a result and files but did not finish updating the index.
    rows = json.loads(files.index.read_text(encoding="utf-8"))
    rows[0]["status"] = "unreachable"
    files.index.write_text(json.dumps(rows), encoding="utf-8")
    logs: list[str] = []
    assert await _run(files, logs, robots=lambda _: "derived refusal") == 0
    _assert_discarded(files, "robots", logs)

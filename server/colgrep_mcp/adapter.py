"""Subprocess adapter around the colgrep CLI (R01 §Adapter contract).

Everything that talks to the binary lives here. Tools never spawn processes
themselves; they call this adapter and translate its exceptions into ToolError.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from .locate import split_lines
from .models import IndexBuildResult, IndexInfo, IndexStatus
from .textparse import parse_index_summary, parse_settings, parse_stats, parse_status

StderrCallback = Callable[[str], Awaitable[None]]


class ColgrepError(Exception):
    """Base class for adapter failures."""


class ColgrepNotFound(ColgrepError):
    """The colgrep binary could not be executed."""


class ColgrepFailed(ColgrepError):
    """colgrep exited non-zero."""

    def __init__(self, returncode: int, stderr_tail: str, argv: list[str]):
        super().__init__(f"colgrep exited {returncode}: {stderr_tail.strip()[-500:]}")
        self.returncode = returncode
        self.stderr_tail = stderr_tail
        self.argv = argv


class ColgrepTimeout(ColgrepError):
    """colgrep exceeded the configured timeout."""


class ColgrepParseError(ColgrepError):
    """colgrep output could not be parsed."""

    def __init__(self, message: str, raw: str):
        super().__init__(message)
        self.raw = raw


@dataclass
class SearchRequest:
    query: str | None
    paths: list[Path]
    pattern: str | None = None
    fixed_string: bool = False
    whole_word: bool = False
    case_sensitive: bool = False
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    exclude_dir: list[str] = field(default_factory=list)
    limit: int | None = 15
    code_only: bool = False
    semantic_only: bool = False
    alpha: float | None = None
    skip_index_update: bool = False


RawHit = dict[str, Any]


class UnitMatch(NamedTuple):
    """One matched unit of a file: its own range, display name and score."""

    line: int
    end_line: int
    name: str
    score: float

    @property
    def span(self) -> tuple[int, int]:
        return (self.line, self.end_line)

    @property
    def identity(self) -> tuple[int, int, str]:
        """What names the same unit when a file is returned twice."""
        return (self.line, self.end_line, self.name)


def _wire_match(entry: Any) -> UnitMatch | None:
    """A `matches` entry as a `UnitMatch`, or `None` when it is malformed or
    its range breaks `1 <= line <= end_line`."""
    if not isinstance(entry, dict):
        return None
    try:
        line, end_line = int(entry.get("line") or 0), int(entry.get("end_line") or 0)
        score = float(entry.get("score") or 0.0)
    except (TypeError, ValueError):
        return None
    if not 1 <= line <= end_line:
        return None
    return UnitMatch(line, end_line, entry.get("name") or "", score)


def unit_matches(raw: RawHit) -> list[UnitMatch]:
    """The matched units of one colgrep result, leader first. The only reader of `matches`.

    colgrep returns one result per file (`collapse_by_file`,
    `colgrep/src/index/mod.rs`): `unit` is the best unit with its range
    widened over every matched unit, and since 1.8.4 `matches` lists each
    unit's own `{line, end_line, name, score}`, best first, whenever two or
    more matched. This is `SearchResult::unit_matches()` in that file, plus
    what its consumers need: entries sharing a range collapse to the best
    score (`absorb_matches`), the non-leaders are stable-sorted by score so a
    cut of the list is a prefix of the file's best units, and entries that
    break `1 <= line <= end_line` are dropped. A malformed leader is no
    leader: the result then falls back to its own `unit`, like an absent or
    one-entry `matches` (colgrep 1.6, a lone matched unit). `name` is the
    display name (`Class.method`), empty for documents and raw code.

    `absorb_matches` breaks score ties by line, so `matches[0]` can be a unit
    other than `unit`, the one whose `code` is sent. Among the entries tied
    with the first, the leader is the one whose line count is `code`'s and
    whose name is `unit`'s display name (`UnitMatch::of`); with none, or
    without `code`, it is `matches[0]`.
    """
    unit = raw.get("unit") or {}
    score = float(raw.get("score") or 0.0)
    line = int(unit.get("line") or 1)
    own = UnitMatch(line, int(unit.get("end_line") or line), unit.get("name") or "", score)

    wire = raw.get("matches") or []
    if len(wire) < 2:
        return [own]
    leader = _wire_match(wire[0])
    if leader is None:
        return [own]

    best = {(leader.line, leader.end_line): leader}
    for entry in wire[1:]:
        match = _wire_match(entry)
        if match is None:
            continue
        key = (match.line, match.end_line)
        if key not in best:
            best[key] = match
        elif match.score > best[key].score:
            best[key] = best[key]._replace(score=match.score)
    first = next(iter(best.values()))
    leader = next((m for m in best.values() if m.score == first.score and _is_unit(m, unit)), first)
    rest = [m for m in best.values() if m is not leader]
    rest.sort(key=lambda m: m.score, reverse=True)
    return [leader, *rest]


def _is_unit(match: UnitMatch, unit: dict[str, Any]) -> bool:
    """Whether `match` is the unit `unit` describes: same line count as its
    `code`, same display name (`UnitMatch::of` in colgrep's `index/mod.rs`)."""
    name = unit.get("name") or ""
    if unit.get("unit_type") in ("document", "raw_code"):
        name = ""
    elif unit.get("parent_class"):
        name = f"{unit['parent_class']}.{name}"
    return match.end_line - match.line + 1 == len(split_lines(unit.get("code") or "")) and match.name == name


def _require_absolute(path: Path, what: str) -> None:
    """Raise `ColgrepError` unless `path` is absolute.

    Every colgrep subcommand the adapter drives is given an absolute path so
    the result never depends on the server process's cwd (R01 §Adapter
    contract). This is a real exception, not an `assert` (F14): it must
    survive `python -O`.
    """
    if not path.is_absolute():
        raise ColgrepError(f"{what}() requires an absolute path, got {path!r}")


class ColgrepAdapter:
    """Async wrapper over the colgrep binary — the only class that spawns one.

    Everything that talks to the binary funnels through `_run`: one
    `asyncio.create_subprocess_exec` call (never a shell), stdin closed,
    stdout fully buffered, stderr consumed line-by-line into a bounded tail
    and optionally forwarded to `on_stderr`, the whole call bounded by
    `timeout_s`.
    """

    #: Max stderr lines kept for `ColgrepFailed.stderr_tail` / diagnostics.
    _STDERR_TAIL_LINES = 50

    def __init__(
        self,
        binary: str = "colgrep",
        timeout_s: float = 600.0,
        on_stderr: StderrCallback | None = None,
        *,
        env: dict[str, str] | None = None,
    ) -> None:
        self.binary = binary
        self.timeout_s = timeout_s
        self.on_stderr = on_stderr
        # The child's environment, built once per adapter rather than once per
        # spawn: the process environment does not change under the server's
        # feet, and copying it for every `_run` was pure per-call waste.
        # `NO_COLOR` backs up the `--color never` flag `_run` also passes.
        self._env: dict[str, str] = {**os.environ, "NO_COLOR": "1"} if env is None else env
        # Set by `_run` after every spawn; for tests only (proving no zombie
        # process survives a `ColgrepTimeout`), never read by production code.
        self._last_proc: asyncio.subprocess.Process | None = None
        # `store_root()`'s cache: the answer may legitimately be `None`, hence the flag.
        self._store_root: Path | None = None
        self._store_root_cached = False

    def with_stderr(self, on_stderr: StderrCallback | None) -> ColgrepAdapter:
        """A shallow copy sharing `binary`/`timeout_s` but a different `on_stderr`.

        Used by the server-assembly layer to get a per-call adapter that
        streams progress to a specific tool invocation's `ctx` without
        mutating the shared adapter instance.
        """
        return ColgrepAdapter(binary=self.binary, timeout_s=self.timeout_s, on_stderr=on_stderr, env=self._env)

    def build_search_argv(self, req: SearchRequest) -> list[str]:
        """Pure argv builder for `colgrep search` (no subprocess, no `--color`).

        `_run` is responsible for `--color never`; this only ever returns the
        subcommand-specific argv so it can be unit-tested on its own.

        Agent-supplied strings (pattern, globs) are attached to their long flag
        (`--pattern=<p>`): passed as a separate word, a value that spells a
        colgrep flag (`--json`, `-k`) is parsed as that flag and colgrep exits 2.
        The short attached form `-e=<p>` keeps the `=` in the value and silently
        matches nothing (`__reports__/search_argv/00-observation_dash_leading_pattern_v0.md`).
        """
        if req.query is not None and req.query.startswith("-"):
            raise ColgrepError(f"query must not start with '-' (would be parsed as a flag): {req.query!r}")

        argv: list[str] = ["search", "--json", "-y"]

        if req.pattern is not None:
            argv.append(f"--pattern={req.pattern}")
        if req.fixed_string:
            argv.append("-F")
        if req.whole_word:
            argv.append("-w")
        if req.case_sensitive:
            argv.append("-s")
        argv += [f"--include={pattern}" for pattern in req.include]
        argv += [f"--exclude={pattern}" for pattern in req.exclude]
        argv += [f"--exclude-dir={name}" for name in req.exclude_dir]
        if req.limit is not None:
            argv += ["-k", str(req.limit)]
        if req.code_only:
            argv.append("--code-only")
        if req.semantic_only:
            argv.append("--semantic-only")
        if req.alpha is not None:
            argv += ["--alpha", str(req.alpha)]
        if req.skip_index_update:
            argv.append("--no-update")
        if req.query is not None:
            argv.append(req.query)
        argv += [str(p) for p in req.paths]

        return argv

    async def _run(
        self,
        argv: list[str],
        *,
        cwd: Path | str | None = None,
        stream_stderr: bool = False,
    ) -> tuple[str, str, int]:
        """Run `[binary, argv[0], "--color", "never", *argv[1:]]` and collect output.

        `--color never` is always inserted right after the subcommand/flag in
        `argv[0]` — every subcommand the adapter drives (search, status,
        clear, init, settings) as well as the top-level `--stats`/`--version`
        flags accept it there (verified against the real binary).
        """
        full_argv = [argv[0], "--color", "never", *argv[1:]] if argv else ["--color", "never"]

        try:
            proc = await asyncio.create_subprocess_exec(
                self.binary,
                *full_argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL,
                cwd=str(cwd) if cwd is not None else None,
                env=self._env,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise ColgrepNotFound(self.binary) from exc

        self._last_proc = proc  # tests only

        stderr_tail: deque[str] = deque(maxlen=self._STDERR_TAIL_LINES)

        async def _drain_stderr() -> None:
            assert proc.stderr is not None
            async for raw_line in proc.stderr:
                line = raw_line.decode(errors="replace").rstrip("\n")
                stderr_tail.append(line)
                if stream_stderr and self.on_stderr is not None:
                    await self.on_stderr(line)

        async def _drain_stdout() -> bytes:
            assert proc.stdout is not None
            return await proc.stdout.read()

        try:
            stdout_bytes, _stderr_done, _returncode = await asyncio.wait_for(
                asyncio.gather(_drain_stdout(), _drain_stderr(), proc.wait()),
                timeout=self.timeout_s,
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise ColgrepTimeout(f"colgrep timed out after {self.timeout_s}s: {' '.join(full_argv)}") from None
        except BaseException:
            # Any other abnormal exit from `wait_for` — most importantly the
            # calling task itself being cancelled (`asyncio.CancelledError`,
            # a `BaseException` that `except TimeoutError` never catches) —
            # must still reap the child instead of abandoning it. `wait_for`
            # already cancels-and-awaits the gathered future before this
            # line runs (see `asyncio.tasks.wait_for`), so the stderr-drain
            # coroutine is already finished; only the subprocess itself still
            # needs killing and reaping here.
            proc.kill()
            await proc.wait()
            raise

        stdout = stdout_bytes.decode(errors="replace")
        stderr = "\n".join(stderr_tail)
        returncode = proc.returncode

        if returncode != 0:
            raise ColgrepFailed(returncode, stderr, full_argv)

        return stdout, stderr, returncode

    async def version(self) -> str:
        stdout, _stderr, _rc = await self._run(["--version"])
        return stdout.strip()

    async def search(self, req: SearchRequest) -> list[RawHit]:
        for p in req.paths:
            _require_absolute(p, "search")

        argv = self.build_search_argv(req)
        stdout, _stderr, _rc = await self._run(argv, stream_stderr=True)

        stripped = stdout.strip()
        if not stripped:
            # R03 D6: zero hits is `[]`, not empty stdout, but tolerate an
            # empty stream the same way rather than treat it as a parse bug.
            return []

        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ColgrepParseError(f"colgrep search stdout was not valid JSON: {exc}", stdout) from exc

        if not isinstance(data, list):
            raise ColgrepParseError("colgrep search stdout was valid JSON but not a list", stdout)

        return data

    async def status(self, path: Path) -> IndexStatus:
        _require_absolute(path, "status")
        stdout, _stderr, _rc = await self._run(["status", str(path)])
        return parse_status(stdout, str(path))

    async def stats(self) -> list[IndexInfo]:
        stdout, _stderr, _rc = await self._run(["--stats"])
        return parse_stats(stdout)

    async def store_root(self, stats: list[IndexInfo] | None = None) -> Path | None:
        """The index store directory: the parent of the `Index:` line `status` prints for
        the first indexed project that still exists on disk (index_housekeeping R01 §C1).

        Derived, never hard-coded (the platform path differs on Windows), and
        cached for the adapter's lifetime: the store does not move under a
        running server. `stats` may be passed by a caller that already
        fetched it, saving the spawn. `None` when no indexed project exists
        on disk — `status` fails on a gone path (R02), so nothing can be
        asked for its `Index:` line.
        """
        if self._store_root_cached:
            return self._store_root
        infos = await self.stats() if stats is None else stats
        for info in infos:
            if not os.path.isdir(info.project):
                continue
            try:
                st = await self.status(Path(info.project))
            except ColgrepError:
                continue
            if st.index_path:
                self._store_root = Path(st.index_path).parent
                break
        self._store_root_cached = True
        return self._store_root

    async def settings(self) -> dict[str, str]:
        stdout, _stderr, _rc = await self._run(["settings"])
        return parse_settings(stdout)

    async def init(self, path: Path, *, force_cpu: bool = False) -> IndexBuildResult:
        _require_absolute(path, "init")

        argv = ["init", "-y", *(["--force-cpu"] if force_cpu else []), str(path)]
        start = time.monotonic()
        _stdout, stderr, _rc = await self._run(argv, stream_stderr=True)
        elapsed_ms = int((time.monotonic() - start) * 1000)

        # R05 D2: no per-file progress on stderr, just a banner and exactly
        # one summary line (either shape) — take the first one found.
        lines = stderr.splitlines()
        summary = next((s for s in (parse_index_summary(line) for line in lines) if s is not None), None)
        log_tail = lines[-20:]

        return IndexBuildResult(
            project=summary.root if summary is not None else str(path),
            units_indexed=None,
            elapsed_ms=elapsed_ms,
            log_tail=log_tail,
            added=summary.added if summary is not None else None,
            changed=summary.changed if summary is not None else None,
            deleted=summary.deleted if summary is not None else None,
            unchanged=summary.unchanged if summary is not None else None,
            up_to_date=summary.up_to_date if summary is not None else False,
        )

    async def clear(self, path: Path) -> None:
        _require_absolute(path, "clear")
        await self._run(["clear", str(path)])

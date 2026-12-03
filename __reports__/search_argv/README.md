# Reports — search_argv

## Round 00
- `00-observation_dash_leading_pattern_v0.md` — `search` with a `pattern` starting with `-` (e.g. `--json`) fails, because `build_search_argv` passes `["-e", pattern]` and clap reads the value as a flag; `--pattern=<p>` works, `-e=<p>` silently returns nothing (latest)

## Status
Opened 2026-12-02 from the upstream-asks review session. Fixed 2026-12-03 on PR #22 by a `fix(search)` commit: `pattern`, `include`, `exclude` and `exclude_dir` go out as `--long=value` (`--pattern=<p>`; never `-e=<p>`). A value containing `=` stays intact, `fixed_string` needs nothing more, and `--alpha`/`-k` are unchanged (numbers that cannot start with `-`). Tracked by the reminder `candler-colgrep-mcp-dash-pattern` (list Candler).

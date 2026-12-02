# Search argv — Observation: a `pattern` that starts with `-` fails the search (v0)

Date: 2026-12-02

---
type: observation
topic: search_argv
spotted-during: checking colgrep 1.8.5's `--json` callers for the upstream-asks reminder (sj-colgrep-upstream-asks), from a next-plaid worktree
date: 2026-12-02
domain: code
confidence: confirmed
urgency: medium
deferred-because: the session was read-only and the bug is in colgrep-mcp, not in the repository being read
---

## What Was Noticed

- `search` called with `pattern="--json"` failed with `COLGREP_FAILED`. colgrep exited 2 with `error: a value is required for '--pattern <PATTERN>' but none was supplied`.
- `build_search_argv` passes the pattern as two words, `["-e", req.pattern]`. clap reads a value that starts with `-` as the next flag, so `-e` ends up with no value.
- Agents search for CLI flags often (`--no-update`, `-k`, `--json`), so this hits any search for an option name, not only odd input.
- The positional `query` is already guarded: `build_search_argv` refuses a query starting with `-`. `pattern` has no guard and no safe encoding.

## Context

The search was part of a read-only briefing on whether to send four upstream asks to lightonai/next-plaid. It ran from the plugin's `search` tool on colgrep `1.8.5+cs.1`. Retrying with the regex escaped as `\-\-json` worked, so the briefing went on without the fix.

## Location Map

- `server/colgrep_mcp/adapter.py:229-268`: `build_search_argv`; the pattern line is `argv += ["-e", req.pattern]` (`:241`); the query guard is at `:235-236`
- The same two-word shape: `--include`, `--exclude` and `--exclude-dir` (`:248-253`), and `--alpha` (`:261`)
- colgrep-mcp at `a65930a` (v0.7.0)
- colgrep CLI: `colgrep/src/cli.rs` in lightonai/next-plaid (`known_flags_still_parse_as_flags`, `:974-979`, is upstream's test for flag parsing)

## Evidence

Run by hand on `1.8.5+cs.1`, with the subcommand first (`colgrep search --color never --json -y --no-update -k 1 <form> "json output flag" colgrep/src/cli.rs`):

| How the pattern is passed | Exit | Result |
|:--|:--|:--|
| `-e --json` (two words, what the adapter does) | 2 | `a value is required for '--pattern <PATTERN>'` |
| `-e=--json` | 0 | `[]`: no hit, no error. The `=` seems to stay in the value, so the search is silently wrong |
| `--pattern=--json` | 0 | the expected hit (`known_flags_still_parse_as_flags`) |
| `-e \-\-json` (escaped regex) | 0 | the expected hit |

The MCP error the agent saw: `[COLGREP_FAILED] colgrep exited 2 running search --color never --json -y -e --json agent integration hook or plugin that invokes colgrep search with json output <path>`.

## Re-observation Steps

1. Call the plugin's `search` with any `query` and `pattern="--json"`.
2. It fails with `COLGREP_FAILED`, exit 2.

## Hand-off Questions

Working theory: pass every flag value in the attached `--long=value` form (`--pattern=<p>`, and the same for `--include`, `--exclude`, `--exclude-dir`, `--alpha`). **Not `-e=<p>`**, which gives silently empty results (table above).

- Does `--pattern=<p>` keep a value that itself contains `=` intact (e.g. `pattern="a=b"`)? Check this on the real binary before choosing it.
- Should `--include`/`--exclude`/`--exclude-dir` switch to the attached form too? A glob that starts with `-` is rare, but it is the same failure.
- Is `fixed_string=true` with a value starting with `-` covered by the same fix? `-F` only changes how the value is read, not how clap parses it.
- Which tests pin this: a pure `build_search_argv` unit test (the argv shape), plus one real-binary check that `pattern="--json"` returns a hit. Follow the repo's test style (`colgrep-mcp-dev:maintainer-policy`, `designing-tests`).
- Commit type: `fix(search)`. Release per `colgrep-mcp-dev:landing-and-release`.

## Scope Boundary

This report authorizes a fix to how colgrep-mcp builds colgrep's argv and its tests only. It does not authorize changes to colgrep itself, to the fork, or to any other part of the search pipeline.

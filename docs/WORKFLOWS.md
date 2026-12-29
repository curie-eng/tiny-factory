# Workflows

Tiny Factory customizes work through one `tiny-factory.yaml` file on the repository's default branch. One installation serves one repository, and each repository has one default-branch `tiny-factory.yaml`. Admin shows the active steps and raw file read-only; edit the file in the repository and merge it like any other change. Running jobs keep the workflow they started with, and later syncs pick up the default-branch file for new work.

## Runtime boundaries

1. Each model step starts a fresh `opencode run --standalone` invocation with its own context window. Files on disk persist between steps, but the OpenCode conversation does not. Planner steps receive only the prior planner's `plan` field under `Prior` plus the ticket. Implementer steps receive that `plan` and the prior summary. Only review steps receive the cumulative repository diff from the base, capped at 16,000 characters with a note listing omitted files. The Check row is a shell command, not an OpenCode invocation.
2. Read-only steps run as planners and automatically revert any file change they make. Implementer steps may edit files, and their edits accumulate into one pull request.
3. `setup` runs once before the workflow steps. `setup` and `check` run as shell commands in the isolated worker without network access, so they must not download packages. Only `AGENT_IMAGE` selects the worker image, deployment-wide.
4. The workflow has one shared deadline. Steps checkpoint after they finish, and an interrupted step can repeat on resume.

## Schema

The parser in `factory/domain.py` accepts only these top-level keys. Unknown keys, malformed durations, invalid model IDs, bad step keys and empty instructions reject the whole file with `Check tiny-factory.yaml models, step names, commands and timeout (1s to 24h).`

| Key | Type and default | Behavior |
| --- | --- | --- |
| `timeout` | Duration string, default `30m` | Shared workflow deadline. A positive whole number followed by `s`, `m` or `h`, optionally with spaces, from 1 second to 24 hours (`86400s`). |
| `check_timeout` | Duration string, default from factory settings (`600s`) | Check command timeout. Same duration syntax and 1 to 86400 second range, then clamped to `timeout`. |
| `step_timeout` | Duration string, default from factory settings (`900s`) | Per model step timeout. Same duration syntax and 1 to 86400 second range, then clamped to `timeout`. |
| `setup` | String, default empty | Shell command run once before workflow steps. Whitespace is stripped. Changes made by setup are excluded from the published diff. |
| `check` | String, default empty | Shell command for the Check step. Whitespace is stripped. When set, it takes precedence over a planner's `test_command`. |
| `review_model` | Model ID string, default empty | Model for review steps. Must be empty or a valid model ID of at most 160 characters using `A-Z`, `a-z`, `0-9`, `_`, `.`, `:`, `-` and `/` segments. When set, the parser applies it to review steps and appends the default `PR Review` step if the workflow has no review step. |
| `workflow` | List of 1 to 8 steps, default Plan then Implement | Ordered steps. The limit applies to entries in this list, including the default review step appended for `review_model`. The parser always appends the Check row after these entries. |
| `image` | Accepted but ignored | Accepted for compatibility, but does not select the worker image. Set `AGENT_IMAGE` for `deploy/ship.sh`; `AGENT_IMAGE` chooses the worker deployment-wide. |

Durations are single units only: `45s`, `30m`, `1h` and `2 h` are valid, while `1h30m`, `1.5h` and bare numbers are rejected. `check_timeout` and `step_timeout` are clamped down to `timeout`, never raised.

### Steps

A workflow entry is either a mapping with only the keys below or a plain string shorthand. A string entry is treated as `{"do": string}`, and its `name` defaults to the first 40 characters of `do`.

| Key | Type and default | Behavior |
| --- | --- | --- |
| `name` | Nonempty string, optional | Display label. Defaults to the first 40 characters of `do`. |
| `do` | Nonempty string, required | Instruction for the step's fresh OpenCode invocation. |
| `read_only` | Boolean, default `false` | Marks a non-review step as a planner. Its prompt asks for planner JSON with `decision` (`build`, `question` or `no_pr`), `summary`, `plan`, `test_command`, `question` and `reason`. File changes are reverted. Required to be a boolean for non-review steps. |
| `model` | Model ID string, default empty | Per-step model override using the same valid model ID syntax as `review_model`. An empty string uses the default model. |
| `review` | Boolean, default `false` | Marks a review step and forces `read_only: true`. A step with `name: PR Review`, or with no `name` whose `do` equals `PR Review`, is also treated as a review step. |

### Review behavior

A review step is always read-only and receives the cumulative diff from the base, capped at 16,000 characters with a note listing omitted files. Its prompt requires strict JSON with `verdict` (`approve`, `revise` or `escalate`), `impact` (`low`, `medium` or `high`) and `findings` (a list of short strings). Any file change made by the reviewer is reverted.

When the verdict is `revise`, the worker asks the implementer to fix the findings once, reruns the check, and reviews the updated diff once more. If the second verdict is still `revise`, the run stops with a question for a person to decide. If `review_model` is set, it supplies the model for review steps even when a review step also declares `model`, and it adds the default `PR Review` step when no review step exists. Without `review_model`, a review step uses its own `model` or the default model.

## Recipe: reuse repository-native OpenCode commands and skills

Repository-native OpenCode commands and skills, such as `/plan` or `/sdlc`, are part of the repository snapshot the worker receives. Invoke them from the step instruction and keep the worker's required JSON response in the same instruction. Because each step is a fresh `opencode run --standalone` invocation, put `/plan` in one step and `/sdlc` in another step instead of chaining both commands in a single step.

```yaml
timeout: 45m
workflow: [
  {name: Plan, read_only: true, model: "provider/planning-model", do: "Use the repository's /plan command to analyze the ticket. Return planner JSON with decision, summary, plan and test_command."},
  {name: Implement, model: "provider/coding-model", do: "Use the repository's /sdlc command to implement the approved plan, run the check and return implementer JSON."},
  {name: PR Review, read_only: true, review: true, do: "Review the ticket and final diff read-only and return strict reviewer JSON."}
]
```

The worker does not pass the OpenCode transcript between steps. The Implement step receives the Plan step's `plan` field and summary, while the Review step receives the final diff and ticket. Commands and skills must work offline against the files in the snapshot, just like any other step instruction.

## Recipe: triage or replicate bugs before planning

Add a read-only `Triage` or `Replicate` step before `Plan` to investigate a bug without changing files. A read-only step returns planner JSON, and the worker carries its `plan` field forward to the next planner step under `Prior`. Record the diagnosis in the `plan` field, not only in `summary`, so the Plan step receives the reproduction, suspected cause and relevant files.

```yaml
workflow: [
  {name: Replicate, read_only: true, do: "Reproduce the reported bug without editing files. Put the reproduction steps, observed failure, suspected cause and relevant paths in the planner JSON plan field. Return decision build, a short summary and test_command for the full relevant suite."},
  {name: Plan, read_only: true, do: "Use Prior to plan the fix. Return planner JSON with decision, summary, plan and test_command."},
  {name: Implement, do: "Implement the approved plan, run the check and return implementer JSON."},
  {name: PR Review, read_only: true, review: true, do: "Review the ticket and final diff read-only and return strict reviewer JSON."}
]
```

Use `Triage` for bugs that are hard to reproduce locally and ask it to record the diagnosis in the same `plan` field. A read-only step that edits files has those edits reverted and logged, so investigation output belongs in the JSON response.

## Recipe: scannable output contracts

Long prose blocks slow down ticket triage, PR reviews, and `Needs You` decisions. Put short output contracts directly in each step's `do:` instruction so every human-facing response stays easy to scan.

1. Start every summary with a 1-line verdict stating the outcome or plan before any supporting detail.
2. Cap plan steps at 4 short numbered lines and keep implementation reports to the verdict, a compact changed-files list, and the check result.
3. For `Needs You` questions, ask one concise question with numbered options and bold the recommended default so a reviewer can reply in one line.
4. Keep review findings terse and anchored to `file:line`, and wrap verbose command output or stack traces in collapsible `<details>` blocks when sharing logs.

```yaml
workflow:
  - {name: Plan, read_only: true,
     do: "Read the ticket and repository without running pytest. Return a 1-line verdict plus up to 4 short numbered steps,
     or ask one concise question with numbered options and a bold recommended default."}
  - {name: Implement,
     do: "Implement the approved request, run targeted pytest for changed files only (Check runs the broader suite),
     and report a 1-line verdict, compact changed-files list, and check result without prose walls."}
  - {name: PR Review, read_only: true, review: true,
     do: "Review the ticket and final diff read-only without running pytest. Return strict JSON with terse, file:line-anchored findings."}
```

For noisy test or build failures pasted into a ticket comment or PR description, put the summary line first and collapse the raw log:

```markdown
Check failed in `tests/test_example.py::test_timeout`.

<details>
<summary>Failure trace</summary>

AssertionError: expected 200, got 504
</details>
```

## Recipe: turn nightly CI failures into tickets

Tiny Factory has no built-in cron. Run the repository's test suite from a nightly CI schedule. Each failure must reach Tiny Factory as a new issue because Tiny Factory starts work for new tickets and does not restart an existing ticket when the start label is already present or re-added; GitHub also emits no new labeled event for an already-applied label. Deduplicate open issues with a hidden marker so at most one nightly issue stays open for each failure stream. On a new failure, close the previous open issue with the marker, open a fresh issue with the failure details and marker, then apply the configured start label.

```bash
#!/usr/bin/env bash
set -euo pipefail
marker='<!-- tiny-factory-nightly:test-suite -->'
start_label="${START_LABEL:-teeny-tiny}"
if ./scripts/test.sh > nightly.log 2>&1; then
  exit 0
fi
details=$(printf 'Nightly CI failed.\n\nRun: %s\n\n```\n%s\n```\n\n%s' \
  "${RUN_URL:-unknown}" "$(tail -n 80 nightly.log)" "$marker")
existing=$(gh issue list --state open --limit 100 --json number,body \
  --jq ".[] | select(.body | contains(\"$marker\")) | .number" | head -n 1)
if [ -n "$existing" ]; then
  gh issue close "$existing" --comment "Superseded by a newer nightly failure."
fi
url=$(gh issue create --title "Nightly CI failure $(date -u +%Y-%m-%d)" --body "$details")
issue="${url##*/}"
gh issue edit "$issue" --add-label "$start_label"
```

Closing the previous issue also stops any queued or running work for it, so schedule the job less often than a typical run or pause it while investigating. Grant the CI job `issues: write`, pass the repository token through `GH_TOKEN`, and apply the label after the new issue exists so GitHub records a labeled timeline event with an actor. Tiny Factory starts a new ticket only when the label actor is in both `TF_ALLOWED_LOGINS` and Admin People. `GITHUB_TOKEN` is not authorized unless its bot identity, normally `github-actions[bot]`, is explicitly allowlisted in both places; alternatively use a GitHub App or user token whose login is allowlisted. Keep the start label name aligned with the label selected in Admin.

## Recipe: external MCP self-improvement loops

Keep Tiny Factory's core small by running recurring self-improvement loops outside the engine over `/mcp`. The worker emits `context_chars`, `context_tokens`, and `context_bloat` on every run (warning when a step exceeds `TF_CONTEXT_WARN_TOKENS`, default `12000`), and replies to `Needs You` questions starting with `Lesson:`, `Remember:`, `Rule:`, `Always:`, or `Never:` are queued automatically in `workflow_lessons` with `source="answer"`.

1. **Eval selection:** A scheduled job calls `get_state` to inspect recently merged, reverted, or high-decision tickets and promotes real regressions into held-out eval cases with `eval_action(action="create_case", ticket=<number>, ...)`.
2. **Prompt optimization:** Before opening a PR that edits `tiny-factory.yaml` or repository skills, run `eval_action(action="create_suite", ...)` on the baseline and on the candidate change, read results with `eval_action(action="get_suite", suite_id=<id>)`, and open a PR only when the pass rate improves without raising `context_tokens` or run cost.
3. **Intake automation:** Monitoring, meeting, and CI bots can open issues in the configured ticket tracker or post to the `/mcp` / REST endpoints so failures, regressions, and approved rules enter the normal workflow without adding schedulers to core.

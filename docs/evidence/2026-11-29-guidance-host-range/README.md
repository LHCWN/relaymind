# Guidance plugin on later OpenClaw releases, functional check (2026-11-29)

Spec 0.76, section 7.7 (RM45, RM46; AC41). This is a functional check with a model double. It is not a
qualification, and it does not make any release other than 2026.10.7 qualified or supported.

## What ran

- Linux x86-64, Node 24.22.1. One machine, one run per cell.
- The real OpenClaw host of each release from npm, in its own home and state folder.
- The real `relaymind-guidance` plugin from this change, loaded from its folder.
- A real RelayMind gateway with word-match guidance (`keywords = "none"`, `picker = "none"`) and a placeholder
  `[external_model]` that was never called.
- A model double on loopback in place of the model. It records each request and answers by script. No external
  model and no credential were used.
- Three workspace skills (`pdf-merge`, `weather-report`, `git-history`) beside the host's bundled skills, the
  prompt "merge two pdf files", and `skills.limits.maxSkillsInPrompt` 0.

[`probe.py`](probe.py) is the script as run. [`results.json`](results.json) holds its output per cell, with the
work folder written as `<work>`.

Two scenarios per cell:

- **hint**: the model double answers "ok". The check reads the one request the host sent to it.
- **strict**: with `limit = "strict"`, the model double first calls `skills_read` for `weather-report`, which was
  not selected, then answers "ok". The check reads the tool result the host sent back.

## Results

| Plugin declares | Host release | Hint in the prompt | Hint names `pdf-merge` | Host's own skill list in the prompt | Strict limit refused the call |
| --- | --- | --- | --- | --- | --- |
| `>=2026.10.7 <2027.0.0-0` | 2026.10.7 (qualified) | yes | yes | no | yes |
| `>=2026.10.7 <2027.0.0-0` | 2026.10.34 | yes | yes | no | yes |
| `>=2026.10.7 <2027.0.0-0` | 2026.11.12 | yes | yes | no | yes |
| `2026.10.7` (before this change) | 2026.11.12 | **no** | no | no | **no** |

The last row is the fault this change removes: the host skipped a plugin that declared one exact release, so the
model had no skill list, no hint and no limit, and the call for the skill that was not selected went through.

In the three rows with the range, the refusal read: "RelayMind limit: skill weather-report is not selected for
this request. Selected for this request: pdf-merge, notion, skill-creator." The two other names are bundled host
skills that word match also found.

`relaymind openclaw guidance` also ran once against 2026.10.34 and once against 2026.11.12, each in an empty
host home. Both runs printed the one "unqualified" line, ended with "The guidance plugin is installed and
loaded", and `plugins inspect relaymind-guidance --runtime --json` showed `status: loaded`, enabled, and no
diagnostics.

## What this does not show

- Any release other than the three above, and any platform other than Linux x86-64.
- A real model: whether a model follows the hint was not measured here.
- MCP tools (`toolsFile`), selector sync, selector feedback, and a session longer than one prompt.
- The plugin's tests (`integrations/openclaw/test/guidance-plugin.test.ts`) against a later release: they run
  against the pinned 2026.10.7 only.

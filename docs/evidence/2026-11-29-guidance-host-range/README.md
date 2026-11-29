# Guidance plugin on later OpenClaw releases, functional check (2026-11-29)

Spec 0.76, section 7.7 (RM45, RM46; AC41). This is a functional check with a model double. It is not a
qualification, and it does not make any release other than 2026.10.7 qualified or supported.

## What ran

- Linux x86-64, Node 24.22.1. One machine, one run per cell.
- The real OpenClaw host of each release from npm, in its own home and state folder.
- The real `relaymind-guidance` plugin from this change, declaring `>=2026.10.5 <2027.0.0-0`, loaded from its folder.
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
| `>=2026.10.5 <2027.0.0-0` | 2026.10.5 | yes | yes | no | yes |
| `>=2026.10.5 <2027.0.0-0` | 2026.10.6 | yes | yes | no | yes |
| `>=2026.10.5 <2027.0.0-0` | 2026.10.7 (qualified) | yes | yes | no | yes |
| `>=2026.10.5 <2027.0.0-0` | 2026.10.34 | yes | yes | no | yes |
| `>=2026.10.5 <2027.0.0-0` | 2026.11.12 | yes | yes | no | yes |
| `2026.10.7` (before this change) | 2026.11.12 | **no** | no | no | **no** |

The last row is the fault this change removes: the host skipped a plugin that declared one exact release, so the
model had no skill list, no hint and no limit, and the call for the skill that was not selected went through.

In the five rows with a range, the refusal read: "RelayMind limit: skill weather-report is not selected for
this request. Selected for this request: pdf-merge, notion, skill-creator." The two other names are bundled host
skills that word match also found.

`relaymind openclaw guidance` also ran once against each of 2026.10.5, 2026.10.6, 2026.10.34 and 2026.11.12, each
in an empty host home. All four runs printed the one "unqualified" line, ended with "The guidance plugin is installed and
loaded", and `plugins inspect relaymind-guidance --runtime --json` showed `status: loaded`, enabled, and no
diagnostics.

## Why the range does not start earlier

The range starts at 2026.10.5 because that is the first release on which the plugin can work. To find it, the same
two scenarios ran on 13 releases before 2026.10.7, with a scratch copy of the plugin that declared
`>=2026.1.0 <2027.0.0-0` so that the host would load it. That copy is not shipped.

| Host release | What happened |
| --- | --- |
| 2026.10.6, 2026.10.5 | Hint in the prompt, and the strict limit refused the call: the plugin works. |
| 2026.10.4, 2026.10.3, 2026.10.2, 2026.10.1 | The host has `skills_read` and `skills_search`, and the turn ran, but there was no hint and no refusal. Nothing reported a fault. The cause is below. |
| 2026.9.37, 2026.9.1, 2026.8.35 | The host offered the model only `read`: it has no `skills_read` or `skills_search`, which the hint and the limit are built on. No hint. |
| 2026.7.35, 2026.6.35, 2026.4.29, 2026.2.26 | The host turn failed (exit 1) before any model request. |

So a lower bound before 2026.10.5 would let the host load a plugin that does nothing, on a host whose skill list
the setup has emptied: the model would get no list and no hint, with no error. Refusing such a release before any
change is the safe behavior. 2026.10.5 and 2026.10.6 work, so the declared range starts at 2026.10.5. The plugin is
still built and tested on 2026.10.7 only, and the provider plugin's range still starts there: it was not run on an
earlier release.

### What is missing before 2026.10.5

Traced on 2026.10.4 and 2026.10.5 with a copy of the plugin that wrote each step of its prompt hook to a file:

- **The session's skill snapshot has no file paths.** On 2026.10.4 each entry of `skillsSnapshot.skills` holds only
  `name` and `skillKey`. From 2026.10.5 it also holds `source.filePath`. The plugin reads each skill's description,
  and the hash it sends for selector sync, from that file, so on 2026.10.4 it finds 25 skills and can offer none of
  them. With nothing to offer it asks the gateway nothing, adds no hint and sets no limit.
- **Hooks did not run under `openclaw agent exec`.** On 2026.10.4 the headless command called no plugin hook at
  all. The host's own changelog for 2026.10.5 lists "run plugin `before_tool_call` hooks under
  `openclaw agent exec`" among its fixes.

An ordinary turn (`openclaw agent --local -m ...`, not `exec`) gave the same picture: on 2026.10.5 the hint and the
strict refusal were there; on 2026.10.4 the hooks ran, the plugin offered nothing, and there was no hint and no
refusal. 2026.10.1 to 2026.10.3 were run under `agent exec` only.

Supporting 2026.10.1 to 2026.10.4 would mean finding each skill's file another way than the host's snapshot, which
is new plugin code and not a wider declaration. On 2026.8.35 to 2026.9.37 the host has no `skills_read` or
`skills_search`, so the hint and the limit would need a different design.

## What this does not show

- Any release other than those named above, and any platform other than Linux x86-64.
- A real model: whether a model follows the hint was not measured here.
- MCP tools (`toolsFile`), selector sync, selector feedback, and a session longer than one prompt.
- The plugin's tests (`integrations/openclaw/test/guidance-plugin.test.ts`) against a later release: they run
  against the pinned 2026.10.7 only.

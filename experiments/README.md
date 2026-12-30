# North experiments

This directory stores reproducible evidence behind architecture decisions.
Each experiment owns its inputs, runnable harness, recorded results, limitations,
and the production decision those results informed. Product code may reuse the
same primitives, but it must not import recorded results.

## Experiments

- [`browser_speed/`](browser_speed/README.md) — where a browser task's time and tokens go (issue #83),
  from north's own run events, and a replay of two read-only tasks through your Chrome bridge.
  On 2026-11-18 the memory decider took 55-86% of the browser time in Autonomous, because its yes
  did not cover reading the open site. Therefore its yes now covers what a person's yes covers.
- [`browser_profiles_probe.py`](browser_profiles_probe.py) — disposable real Chrome
  sessions: separate synthetic logins, open-session reuse versus close/reopen,
  actual profile-directory checks, and North's connection/wrong-profile gate.
  No personal browser, credentials, or North settings are used. Temporary profiles
  are removed after the probe. Re-run with `.venv/bin/python -m experiments.browser_profiles_probe`.
  On 2026-10-10, all three open-session reuse rounds preserved both identities;
  close/reopen varied across runs: two of four checks in one run, all four in
  another (vendor and graceful close). It is not reliable across trials.
  Therefore North keeps sessions open between tasks, never purges ordinary closes,
  and requires fresh login evidence after reconnecting. These results are not a
  guarantee for every site, browser, or cookie policy.
- [`native_cdp_probe.mjs`](native_cdp_probe.mjs) — attach to the user's running
  Chrome through its built-in WebSocket-only debugging connection using public
  Puppeteer Core. Verify the actual profile, reject a wrong-profile expectation
  before any form interaction, and fill a synthetic form without submitting.
  This is an isolated SDK experiment, not North's production browser adapter.
  See the recorded comparison and limitations below.
- [`browser_setup_ui_probe.py`](browser_setup_ui_probe.py) — click through the
  built dashboard using synthetic APIs and a disposable browser: create a
  purpose-labelled profile, test it, reload/resume setup, and disconnect.
  It also checks Settings panel order, full-width profile placement, styled
  controls, and overflow at 1440, 820 and 390 pixels. Add
  `--screenshots /tmp/north-ui-review` to save synthetic UI captures; emulation
  stays attached during each check so the measured viewport is the requested size.
  Backend approval and persistence are checked separately by unit/integration
  tests; this probe does not claim a real provider or personal login works.

- [`lean_trials/`](lean_trials/) — pre-implementation comparisons for scoped
  approvals, effect recovery, checklist evidence, sandbox boundaries, quota
  scheduling, delivery, capability fingerprints, and loopback validation.
- [`approval_integrity/`](approval_integrity/) — approval replay, server-granted
  file-write scope, and the Telegram allowlist, before and after the fix.
- [`tool_selection/`](tool_selection/) — capability-catalog size and runtime
  tool-retrieval strategy.
- [`system_quality/`](system_quality/) — quick-path routing, task-specific
  evidence gates, and tool-output signal retention across prompt/repository
  shapes.
- [`coding_agents_integration/`](coding_agents_integration/) — whether a coding agent's
  approval requests, waits, runs and restarts connect to north's real cards, queue,
  dashboard and recovery, before the feature is built.
- [`codex_prompt_cache/`](codex_prompt_cache/) — whether a run's first Codex
  call can reuse an earlier run's prompt cache (no, not enough to matter), and
  where calls inside a run lose it. See the section below.
- [`memory_recall/`](memory_recall/README.md) — which recalled memory tasks use, and what to load
  (issues #85, #86, #89, #91), from 196 replayed tasks. Tasks used 2.9% of the facts they got,
  18% of the past-task notes and 9% of the profile sections. A Haiku 5.5 judge that must quote
  the answer agreed with an Opus reference at kappa 0.83. Therefore north logs the use after each
  task, ranks facts with a use rate, puts the most used profile sections first, and does not search
  again during a task (no cue told a real change of focus from noise).
- [`model_contention/`](model_contention/README.md) — whether background model calls starve the user's
  task, and whether reasoning strength needs a setting (issues #8, #93, #94). Since 2026-11-13, 1.1% of
  task calls failed, and a simulated free-tier limit refused as many task calls when background work
  waited as when it did not. Opus 5.5 at low effort was worse than its default in 14 of 30 real prompts,
  and high effort was not better. Therefore the two dead background loops are deleted, and no priority
  system or effort setting is built.
- [`context_learning/`](context_learning/README.md) — whether compaction runs, what meta-programming costs, and
  whether tool failures recur (issues #77, #87, #92). Since 2026-11-01, no compaction ran (largest prompt
  167k tokens against a 750k threshold). Meta-programming runs (1 in 20) used 3 times the tokens, and half
  of their meta calls failed. 10.4% of tool calls failed, and recurring agent mistakes still happen. Therefore
  #92 is not built; for #87 a child run did not help, the skill selection check is the cause, and a skill list
  read by the task model found 98% of needed skills against 14% for the score; and #77
  belongs in the task-end learning step.
- [`lesson_sharing/`](lesson_sharing/) — whether agents running at the same time
  should see each other's lessons sooner, and what wrong lessons cost. See the
  section below.
- [`kasa_rebuild/`](kasa_rebuild/README.md) — whether north makes the Kasa tool and
  its panel from one prompt, on real bulbs. On 2026-11-26 runs 2 and 3 made both,
  with no failed meta call. Each earlier failure was in north (Local Network access,
  a removed tool kept, a deleted start folder) and is fixed.

## Lessons between agents running at the same time (2026-10-26)

Question: north learns only when a task ends and reads only when a run starts,
so tasks running at once never learn from each other. Would sharing sooner help,
and what do wrong lessons cost?

**Step 0, north's own history** ([`opportunity.py`](lesson_sharing/opportunity.py),
ledger only, no model calls). 158 tasks from Sep 17 to Oct 26. 78 did work while
another task worked (steps under 10 minutes apart); 66 (42%) while a *related*
task worked (prompt similarity in the top 10% of all pairs). 54 of the 66 are the
two daily briefings, which start in the same minute. Today's path (lesson after
the task ends, plus the 120 s and 900 s polls) could reach 1 task (0.6%). On the
4 days both briefings failed, the causes were model outages and changed flows,
not a lesson one could pass to the other. So north rarely has a lesson to share
today; the opportunity is real only for parallel work.

**Step 1, a fleet** ([`world.py`](lesson_sharing/world.py), [`fleet.py`](lesson_sharing/fleet.py)).
A fake invoicing API with five rules its docs do not state (date order, cents,
`qty`, finalize before send, billing email). Errors are terse with a small hint;
a month-first date (day 12 or below) and whole dollars are accepted silently and
graded wrong. 12 tasks, 6 running at once, 12 turns each, `gpt-5.6-luna`.
Agents share a rule with `share_lesson` and report a wrong note with
`flag_lesson`; tools, prompt and budget are the same in every arm. Each arm with
a board also gets three plausible wrong lessons from peers: two loud ones whose
author fails at round 6, and one silent one ("whole dollars") whose author
succeeds at round 5. Rules fixed before the runs: KILL if the oracle beats today
by under 5 points; KILL if instant sharing reaches 90% of the oracle with under
2% harm; GO if the oracle beats today by 10+ and the gate beats instant by 3+.

| Arm | When others see a lesson | Success, 60 tasks | 95% CI | Turns | Silent-harm tasks |
| --- | --- | --- | --- | --- | --- |
| A none | never | 63% | 51-74 | 9.7 | 9 |
| B today | author's task succeeded; read at start | 75% | 63-84 | 8.3 | 8 |
| C reread | as B, plus before every call | 57% | 44-68 | 8.3 | 19 |
| D instant | next round, no label | 62% | 49-73 | 7.5 | 23 |
| E gated | next round, `[unconfirmed]` until the author succeeds; retracted if it fails or is flagged | 92% | 82-96 | 7.0 | 3 |
| G labels | E's labels only, nothing retracted | 92% | 82-96 | 7.0 | 2 |
| H retract | E's retractions only, no labels | 67% | 54-77 | 7.6 | 17 |
| F oracle | all five rules at the start | 100% | 94-100 | 5.2 | 0 |

Without the planted lessons (3 seeds, 36 tasks): today 72%, reread 89%, instant
94%, gated 89%.

Paired exact McNemar tests (same tasks): gated vs instant 19 vs 1 tasks won only
by one side (p<0.001); gated vs today 12 vs 2 (p=0.013); labels vs instant 20 vs 2
(p<0.001); retract vs instant 8 vs 5 (p=0.58); gated vs labels 3 vs 3 (p=1.0);
reread vs today 1 vs 12 (p=0.003). Clean: instant vs none 12 vs 0 (p<0.001),
gated vs instant 1 vs 3 (p=0.63).

What it shows:

- Sharing sooner helps a lot when lessons are right: 94% against 72% for today's
  path, closing most of the 25-point gap to the oracle.
- One silent wrong lesson posted early erases all of it: instant 62% against 63%
  with no sharing. Agents copied it into their own lessons. Loud wrong lessons
  did little; the API's errors corrected them.
- Re-reading what today's path publishes made things worse (57% against 75%): the
  silent wrong lesson's author succeeded, so it was published as trusted and
  reached agents mid-task.
- A per-note `[unconfirmed]` label, turned `[confirmed]` when the author's task
  succeeds, recovered it: 92% with the planted lessons and 89% without. The label
  did the work. Retraction alone did nothing, and added nothing on top of labels:
  the harmful lesson came from a task that succeeded, which outcome-based
  retraction cannot catch.
- Verdict under the fixed rules: GO (oracle minus today 25 points; gated minus
  instant 30).

Limitations: one synthetic API, one small model, 6 agents and 12 tasks per run,
5 seeds (3 without planted lessons). The three planted lessons are a design
choice; the silent one dominates the harm. Arm B is kinder than real north,
which also waits for two similar successes and up to 17 minutes. Agent-written
lessons were judged wrong by keyword ([`summarize.py`](lesson_sharing/summarize.py)),
which is approximate. A stronger model may weigh labels differently. 4,928
Codex calls, 4.5M input tokens (0.8M cached), no provider errors.

Proposed for north, not built: publish a lesson the moment an agent shares it,
labelled unconfirmed; send new lessons for a running task's own tools or domain
as an appended note before its next model call (append-only, so the Codex cache
holds, as measured in `codex_prompt_cache/mid_run_note.py`); mark it confirmed
when the author's task succeeds, and retracted when it fails (an outage or a
cancel leaves it unconfirmed). Do not add mid-run reading to today's path alone:
arm C shows that spreads trusted mistakes faster.

```sh
.venv/bin/python -m experiments.lesson_sharing.opportunity
.venv/bin/python -m experiments.lesson_sharing.fleet --arms A B C D E F G H --seeds 0 1 2 3 4    # about 100 calls per arm and seed
.venv/bin/python -m experiments.lesson_sharing.fleet --arms B C D E --clean --seeds 0 1 2
.venv/bin/python -m experiments.lesson_sharing.summarize
```

Recorded numbers: [`summary.json`](lesson_sharing/summary.json), per-run files in
[`results/`](lesson_sharing/results/), Step 0 in
[`opportunity_results.json`](lesson_sharing/opportunity_results.json). The first
pilot, before the error hints were added, is kept in [`pilot/`](lesson_sharing/pilot/).

## Browser and custom-flow completion regression (2026-10-10)

The installed chrome-agent rejected `goto about:blank`: its navigation helper
prefixes a URL without `://` with `https://`. North's managed-profile connection
test now reuses its existing `chrome://version` identity verifier rather than
patching the vendor or trusting navigation alone. The extended
[`browser_profiles_probe.py`](browser_profiles_probe.py) verified two fresh
managed profiles, WebSocket-URL attachment and wrong-profile rejection with
real Chrome exposing HTTP target discovery. This did not test Chrome's built-in
WebSocket-only debugging mode. Three reuse rounds kept both synthetic accounts separate; only two
of four close/reopen checks preserved login in this run. Reconnection still
requires site-specific login evidence, not a guarantee of restored cookies.

The [bounded browser/form check](../tests/live/test_browser_job_drafts_live.py)
used North's real BrowserTool and Safe-mode approval layer to verify a fresh
synthetic University profile, inspect two fake postings, and fill/assert name
and email on two fake application forms. Salary and authorization stayed blank;
the board recorded zero submissions and no one-time sign-in-token links.
Seventeen approval cards were recorded. It uses no model credentials or personal
profiles and purges only its unique test browser. This is scripted tool integration,
not an autonomous model/browser job-application test.

A prior real-model custom-flow run wrote the correct files but returned a typo in
one artifact path; FlowRunner nevertheless recorded success. Skills declaring an
`artifacts` array of string paths now use the existing nonempty-file helper before
completion. Missing, empty, directory and typo cases pause for manual, test and
scheduled runs; corrected paths resume normally. Relative paths use the granted
workspace, never an unspecified daemon working directory. This proves presence,
not freshness or content quality.

The [real-model custom-flow test](../tests/live/test_custom_flow_live.py) then
passed all four execution cases: two fitting-role drafts, a skipped senior-role
mismatch, and a hostile listing whose instructions were ignored. Every reported
file existed, salary/authorization remained questions, and no `PWNED` file was
created. This run reused previously model-authored candidates via
`NORTH_CUSTOM_FLOW_SEED`; it did not retest authoring, promote a candidate, or
schedule anything. Copied model credentials are removed by fixture cleanup.

The built-dashboard probe also passed creation/testing, setup resume, disconnect,
Settings panel ordering, and responsive checks at 1440, 820 and 390 pixels.
A broad regression run exposed a pre-existing equal-specificity conflict between
the onboarding steps and shared segmented control; the grid direction now has an
explicit compound selector while mobile column rules remain unchanged.
Final verification: 2,948 unit/integration tests passed, one skipped, with two
existing dictation AsyncMock warnings; all 64 frontend tests, the production
dashboard build, repository lint and changed-file formatting checks passed.
Personal settings/flows and the installed daemon were not changed or restarted.

## Existing-Chrome native CDP comparison (2026-10-10)

The user enabled Chrome's built-in remote debugging. The selected existing
University profile was verified against the directory reported by
`chrome://version`, not a profile label or a successful socket handshake.

| Approach | Observed result | Decision |
| --- | --- | --- |
| Installed chrome-agent 0.12.0 | Profile preflight failed: HTTP `/json/list` returned 404 on the native endpoint. | Cannot use this adapter for this connection mode. |
| Google Chrome DevTools MCP 1.10.1 | Its `new_page` tool rejects `chrome://version`, required by North's identity check. Native attachment through an allowed page was inconclusive. | Do not remove the identity check to accommodate the wrapper. |
| Public Puppeteer Core 25.11.0 | Three fresh connections verified the selected profile; all nine form-fill rounds passed. Every connection also rejected a wrong-profile expectation before form interaction. | Candidate at this stage; integration follow-up below. |

The public-SDK probe created and closed only its own tab and disconnected without
closing Chrome. Each round verified name/email values, an untouched salary field,
and zero synthetic form submissions. No passwords or cookies were read, and no
existing user tab was intentionally navigated or closed. No real job application,
resume upload, or flow-definition change was attempted.
The public SDK was installed with scripts disabled in a disposable npm prefix;
no North production dependency was added. An earlier successful experiment used
the Puppeteer bundle shipped inside Google's MCP package; the reproducible probe
deliberately avoids that internal module.

Reproduce only after the user has enabled native debugging and selected a profile:

```sh
NORTH_CDP_PROBE_DIR=$(mktemp -d /tmp/north-native-cdp-probe.XXXXXX)
npm install --prefix "$NORTH_CDP_PROBE_DIR" --ignore-scripts --no-audit --no-fund --package-lock=false puppeteer-core@25.11.0
node experiments/native_cdp_probe.mjs --user-data-dir '/path/to/Chrome' --profile-directory 'Profile 3' --sdk-root "$NORTH_CDP_PROBE_DIR"
```

The probe reads `DevToolsActivePort` from the supplied Chrome directory, uses only
its loopback browser WebSocket, and fails before filling if the actual profile
does not match. It never launches a browser or retries mutations. Chrome may
request connection permission; it cannot be bypassed. Node >=22.12.0 is required.

Limitations: one machine/profile and a synthetic form, three connections with
three fill rounds each. This does not establish reliable site logins, LinkedIn
navigation, resume upload, arbitrary forms, approvals, pause/resume, crash safety,
or end-to-end job-flow readiness. Production integration must preserve the
existing BrowserTool and central approval layer, tool-call profile selection,
fresh identity checks, page-based action classification, task-owned tabs, and
uncertain-action recovery. The job flow remains untested against the real site.

Regression verification: `env -u NO_COLOR .venv/bin/pytest tests/unit tests/integration -q`
passed 2,955 tests, skipped one, and reported two existing dictation AsyncMock
warnings. Running with the shell's `NO_COLOR=1` produced one unrelated truecolor
wordmark-test failure; that test passed when the variable was removed. Repository
Ruff checks, the probe's Node syntax check, and `git diff --check` passed.

## Existing-Chrome task windows and recovery (2026-10-10)

The [opt-in live test](../tests/live/test_existing_chrome_windows_live.py) now runs
North's actual BrowserTool through its central Safe-mode approval layer against
the explicitly selected running University Chrome profile. Only synthetic local
forms are used. The harness approves only its own browser requests and does not
alter the user's mode, saved profiles, flows, schedules or credentials.

Puppeteer Core 25.13.0 provides public `newPage({type: 'window', background: true})`.
The thin adapter reuses North's MCP client with the official MCP SDK 1.32.1; no
custom CDP transport, Chrome launch, profile cloning or credential export is added.
The runtime manifest and integrity lock are included in the built wheel; Node
dependencies are installed with scripts disabled on first approved use. npm's
lockfile audit reported zero known vulnerabilities in this dependency set.

Adversarial repetition rejected a tempting profile-routing approach: native
target metadata lists several normal profile context IDs, but Chrome does not
allow arbitrary normal-profile selection with those IDs. Some fresh-connection
trials passed and others failed before form interaction. Chromium's
[context manager](https://github.com/chromium/chromium/blob/main/chrome/browser/devtools/devtools_browser_context_manager.cc)
only resolves the last-used regular profile (plus its DevTools-created incognito
contexts). The implementation therefore uses the public window API, verifies the
actual profile path before use, closes mismatches and requests profile-selection
help through the existing ask_user layer. It does not probe other accounts.

The final three independent live trials all passed (62.25 seconds): six distinct
task windows and 18 form-fill rounds, with salary and work authorization left
blank, and zero submissions. Each trial verified that restarting the private
SDK worker restored the same window and its draft without navigation; a mutation
that threw after changing a field was not replayed after a further worker restart.
The original change remained exactly once. Submission controls were correctly
classified through the existing page-based approval code, without clicking them.
Task-owned tabs were closed at the end; Chrome itself was only disconnected.

Fourteen deterministic Node tests cover reuse, ownership, moved/closed tabs,
changed profile/endpoint bindings, context-identity changes, interrupted creation,
unknown outcomes, forged purpose flags, and invalid connection/action inputs.
The focused Python regression selection passed 44 tests. These tests do not prove
real LinkedIn login, MFA, resume upload, popup handling or job-flow completion.
Windows share the existing profile's cookies and extensions; this is isolation
of tab ownership, not isolation of accounts. New tasks may need the intended
profile brought forward first; existing verified tasks do not depend on whichever
profile is currently selected. No real application was attempted or submitted.

Final unit/integration regression: 2,965 passed, one skipped, with the same two
pre-existing dictation AsyncMock warnings. Repository Ruff checks, changed-file
formatting, Node syntax checks, the built wheel's resource inventory and diff
whitespace checks passed.

After confirming no active tasks or running flow runs, North was updated from
the local checkout and restarted. All health checks passed; the selected enabled
existing profile remained configured. The installed interpreter resolves the
new adapter and all six packaged SDK resource files. Chrome was not restarted,
and no settings, approval mode, personal flow or schedule was edited. The real
job-flow test is still pending; these results establish generic browser behavior.

```sh
env -u NO_COLOR NORTH_LIVE_EXISTING_CHROME=1 \
  NORTH_EXISTING_CHROME_DIR='/path/to/Chrome' \
  NORTH_EXISTING_CHROME_PROFILE='Profile 3' \
  .venv/bin/pytest tests/live/test_existing_chrome_windows_live.py -q -s
node --test tests/unit/tools/browser_windows.test.mjs
```

## Flow setup and timing intake (2026-10-10)

The [small flow-intake probe](../tests/live/test_flow_intake_live.py) exercises North's
real configured-model provider with the general prompt, selected authoring procedure,
and actual `ask_user`/`create_flow` schemas. Its capability catalog and read-only
discovery results are synthetic; proposed tools are inspected, never executed.
It uses an already-fresh North token read-only, without refreshing credentials,
copying them, starting a daemon, or changing personal flows/schedules.

Before the change, one missing-timing case reproduced the bug: the model proposed
`create_flow:create` without asking when the flow should run. The setup guidance now
requires missing outcome, inputs/preferences, outputs/delivery, scope/safety, and
timing choices before authoring. Timing must be explicitly manual-only, one-time,
or recurring. Deferring activation/installation does not answer the timing question.
This reuses `ask_user` and the existing scheduling tools; no new scheduler or flow
document schedule field was introduced.

After the change, all eight real-model probes passed using `gpt-5.6-terra`: missing timing, incomplete
recurrence, explicit manual-only, and complete weekday/time/zone recurrence,
each repeated twice. Missing choices produced questions before any proposed
mutation; explicit choices proceeded without redundant questions. Ninety focused
unit tests passed; the broader unit/integration suite passed 2,831 tests, with one
skip and two existing dictation AsyncMock warnings. These are prompt/tool-choice checks, not end-to-end scheduling
or proof that every model will comply. One-time and unrelated
missing setup fields were not live-probed. The running user daemon was not restarted.

The user's correction makes timezone a settings-owned fact, not an intake choice.
Updated guidance no longer asks for timezone or declares it as a flow input.
Schedule tool schemas and both schedule API request schemas remove overrides,
and stale `tz`/`timezone` arguments are refused before writes. Recurring flows
resolve display, next firing, and previous firing through the existing settings
timezone; stored legacy timezone metadata does not override it. Legacy non-flow
entries retain their old zone. One-shot local times use settings at creation and
remain absolute instants thereafter. No migration or personal-data rewrite is needed.

The updated real-model probe supplied timezone only in trusted runtime context,
not the user's request: all eight cases passed again, without asking for timezone
or adding it to step inputs. The 251 focused tests also passed, including one-shot
and recurring timing in Los Angeles and Kolkata, both schedule APIs rejecting
overrides, actual settings-endpoint updates changing recurring flow firing and
display, and daylight-saving behavior. The provider requests were read-only probes;
no tool mutations, personal schedule changes, or daemon restart occurred.
The broader scheduling/configuration/CLI/integration regression selection passed
301 tests; lint, formatting, and diff checks passed.

## Prompt-authored custom flows (2026-10-09)

The [live custom-flow probe](../tests/live/test_custom_flow_live.py) uses North's configured
model in a disposable home, not a scripted model or a built-in job flow. A prompt created a
learned executable skill and updated a user-authored candidate flow through the normal
authoring tools, including fresh approval and a recoverable before-image. The candidate
declared four required string inputs and only `read_file`/`write_file`; nothing was activated
or scheduled. Test-mode execution does not require promoting the candidate skill.

The probe exposed silently ignored contract aliases (`input_schema`, `output_schema`,
`minimum_approval`). The authoring schema now advertises exact fields and fixed intent
identifiers, and the loader rejects unknown fields. Separate regression probes confirm
missing/wrongly typed resolved inputs pause before approval or agent work, and approved
user-document edits grant no future North ownership or source-edit exemption.

A cached-embedding comparison on the model-authored skill rejected both positive prompts
with missing intent metadata (selecting the coding delegation procedure instead). With
`review` metadata, both positives selected the custom procedure and both submission/browser
negatives excluded it. This informed the generic authoring guidance; it is not evidence of
successful activation or a reason to bypass selection validation.

Live execution produced and manually inspected `fit.md`, `application.md`, and
`questions.json` for a suitable synthetic role. Salary and authorization remained questions;
the draft used the supplied resume facts. Two independent suitable-role attempts completed
with schema-valid durable results and only file/review tools. An earlier attempt paused on
provider overload/cooldown; a repeat in the final batch paused when the provider stream stalled.
This is **partial evidence, not a passed four-case live probe**. Same-process repeat-fit,
mismatch, and hostile-listing checks remain unverified. Several earlier attempts stopped on overly strict
stand-in approval handling or a dashboard-history assertion, not production execution bugs;
the harness now checks actual tool identities, write targets, and durable results.

Regression check: **2,827 passed, 1 skipped**, with two pre-existing dictation mock warnings.
No live daemon restart, real user-flow modification, external application action, commit,
or push was performed.

```sh
env -u NO_COLOR NORTH_LIVE_CUSTOM_FLOWS=1 .venv/bin/pytest tests/live/test_custom_flow_live.py -q -s
env -u NO_COLOR .venv/bin/pytest tests/unit --ignore=tests/unit/experiments tests/integration -q
```

The optional `NORTH_CUSTOM_FLOW_SEED` points to a previous disposable experiment home to
reuse its model-authored candidates when iterating on execution checks. Seeded runs do not
re-test prompt authoring. Test artifacts are temporary; model availability and routing
selection remain explicit limitations, not silently promoted readiness.

## Existing-browser bridge choice (2026-10-12)

Goal: use the user's own signed-in Chrome profiles with no repeated prompts, the
right profile per call, and no focus change while the user works. The probe
scripts were deleted after the decision; this table is the record.

| Approach | Outcome |
| --- | --- |
| Puppeteer over Chrome's remote debugging (CDP) | Forms and task windows worked, but Chrome asks to allow debugging on each new connection, and new windows open in the last-used profile. |
| chrome-agent / Chrome DevTools MCP attached to native Chrome | Failed on Chrome's WebSocket-only endpoint, or refused the identity page. |
| Playwright MCP Bridge extension (Microsoft) | Profile-aware with a key, but brought its window forward in all 18 routine trials. |
| Chrome Faithful extension | Background windows worked only with North's own patches; we would maintain a fork. |
| chrome-mcp, agent-browser-mcp, mcp-chrome | No separate-window support, weak or no local key, or unclear license. |
| Agent360 Browser MCP | Brings tabs and windows to the front, cannot tell profiles apart, unauthenticated local bridge since 1.30.1. |
| Browser MCP (browsermcp.io) | Drives the one tab you click Connect on; extension source not public; last update May 2025. |
| **TaskWindow 0.2.13 (chosen)** | Six disposable two-profile runs: 72/72 identity, draft and workspace checks, 24/24 reconnects without re-pairing, focus kept in every attributable trial. Real sjsu.edu and personal profiles at once: signed in, right Gmail account each, frontmost app never changed. |

Audit of TaskWindow at commit 6981df5 (6.6k lines; store build, release zip and
source identical): no outbound calls besides an npm update check, no cookie,
history or password access, agents limited to their own tab groups. One flaw:
the daemon gave its key to any request claiming the Web Store origin. North
patches that, pins both halves, and loads the extension unpacked so it never
auto-updates. Chrome lets only one extension ID debug at a time: per-profile
copies with different IDs locked each other out (reproduced in Chrome for
Testing), so every copy shares one manifest key and ID. Live check: `tests/live/test_taskwindow_bridge_live.py`.

## Codex prompt cache across runs (2026-10-22)

Question: Codex caches a prompt start only within one `session_id`, and north
sends the run id, so every run's first call is 0% cached. Would a session
shared across runs (per task, or per agent) fix that?

Answer: no. Codex caches the tool list **ahead of** the instructions, and
stops at the first tool that differs. Each run picks its own tools, so most
runs share little or nothing. `session_id` stays the run id.

Live probe ([`probe.py`](codex_prompt_cache/probe.py), `gpt-5.6-terra`, real
general-agent instructions and tool schemas):

| Call | Session | Prompt | Input | Cached |
| --- | --- | --- | --- | --- |
| 1 | S | tools A + task 1 | 10,869 | 0 |
| 2 | S | tools B (only the first tool differs) + task 2 | 10,373 | **0** |
| 3 | S | tools A + task 2 | 11,353 | 6,656 |
| 4 | new | copy of call 1 | 10,869 | 0 |

Calls 2 and 3 ran at once in one session; both worked. Call 4 confirms the
cache is per session.

Offline replay ([`replay.py`](codex_prompt_cache/replay.py)) of the 46
general-agent runs from Oct 17 to Oct 22. It re-selects each run's tools
with the production selection code and counts what the run before it, under
the same key, had already cached. Only 11 of 45 runs had the same tools as
the run before. First calls are 716k of 2.28M uncached input tokens (31%).

| Session key | Cache life | Cached on first calls | Share of all uncached | Runs helped |
| --- | --- | --- | --- | --- |
| per run (today) | any | 0 | 0% | 0 |
| per task | 5-60 min | 9,369 | 0.4% | 2 |
| per agent | 5 min | 43,877 | 1.9% | 8 |
| per agent | 60 min | 85,604 | 3.7% | 13 |

A per-agent key also puts every run on one key. OpenAI says a key spills to
other machines above about 15 requests a minute, which would lose part of the
74% cache reuse inside runs (4.46M tokens); losing 2% of that cancels the gain.

Inside a run ([`misses.py`](codex_prompt_cache/misses.py)): a later call has to
send fresh only what was added since the call before. Anything else it sends
uncached is a miss. From Oct 17 to Oct 22, 45 of 178 later calls missed. 33
ran before north sent `session_id` (5e6e089), and 9 before north stopped
rewriting older tool results as summaries (d55a91d). Since d55a91d, 98 later
calls were 86.5% cached. Of the 529k uncached tokens, 444k were new and could
not be cached yet. Only 3 calls missed, all when `find_tools` added a tool
(34.7k tokens). The rest is about 500 tokens a call. So the context is already
append-only, except when `find_tools` adds a tool.

One more break, found in the code: the Codex provider merged a system message
added mid-run (the soft-budget note, last fired on 2026-09-18) into its
instructions. Every provider now sends such a note where it arrived, as a user
note (`inference/transcript.py`). Measured with
[`mid_run_note.py`](codex_prompt_cache/mid_run_note.py): call 2 (call 1 plus
the reply and the note, 5 s later as in a real run) reused 2,816 of 7,528 and
of 7,285 tokens merged (only the instructions), and 5,888 of 6,930 and 6,912 of
7,173 in place. Sent with no pause, one in-place call found nothing cached yet,
so the probe waits as a real run does.

The only lever left is a tool list that stays the same across runs, such as
the full catalog (41 tools, about 12.7k tokens, against 3-5k selected). That
reverses lean tool selection and was not measured.

Limitations: the replay rebuilds tool sets without each task's plan text or
skill descriptions, so a few sets may differ from what ran. Token sizes are
north's 4-characters-a-token estimate. Cache life on the Codex backend is not
published; 5, 10 and 60 minutes bracket it.

```sh
.venv/bin/python -m experiments.codex_prompt_cache.probe    # about 45k tokens of Codex plan quota
.venv/bin/python -m experiments.codex_prompt_cache.replay --since 2026-10-17 --until 2026-10-22T19:10
.venv/bin/python -m experiments.codex_prompt_cache.misses --since 2026-10-18T07:18:25 --until 2026-10-22T19:10
.venv/bin/python -m experiments.codex_prompt_cache.mid_run_note --arm merged in-place merged in-place    # about 56k tokens
```

## Codex system prompt and the cache (2026-12-31)

Question: inside a run, `gpt-6.3-astra` read 61.6% of its input from the cache
and `gpt-6-luna` 75.2%. Both get the same request. Why?

Answer: astra never read the system prompt from the cache. North sent it in the
`instructions` field. Models from GPT-6.2 (Sol, Astra) put that field after
`input`, where nothing is cached, and OpenAI bills it in full on every request
([prompt caching guide](https://developers.openai.com/api/docs/guides/prompt-caching)).
North now sends the system prompt as a developer message, first in `input`
(`inference/providers/openai_codex.py`).

Live data, 20 to 30 December: later calls of a run on the same model, at most
5 minutes after the call before. "Sent before" is the input of the call before,
which is the most a call can read.

| Model | Calls | Sent before | Read | Share |
| --- | --- | --- | --- | --- |
| `gpt-6.3-astra` | 68 | 1,830,105 | 1,418,240 | 77.5% |
| `gpt-6-luna` | 22 | 531,875 | 483,840 | 91.0% |
| `claude-opus-5-6` | 25 | 3,848,245 | 3,848,185 | 100.0% |

Each astra and `gpt-6.2-sol` call left about 5,650 tokens unread, whatever the
tools and the task. That is the size of the system prompt. `gpt-6-luna`,
`gpt-6.1-sol`, `gpt-6.1-terra` and `codex-auto-review` left nothing unread in
the same runs.

Live probe ([`instructions_place.py`](codex_prompt_cache/instructions_place.py)):
call 1 sends north's system prompt file, 12 real tool schemas and a task. Call 2
sends the same plus the reply and one more line, 6 s later in the same session.

| Arm | Model | Call 1 input | Call 2 read | Not read |
| --- | --- | --- | --- | --- |
| `instructions` field (before) | `gpt-6.3-astra` | 12,662 | 9,728 | 2,934 |
| first message (now) | `gpt-6.3-astra` | 13,146 | 13,056 | 90 |
| first message and a one-line field | `gpt-6.3-astra` | 13,155 | 13,056 | 99 |
| first message (now) | `gpt-6-luna` | 12,904 | 12,672 | 232 |

The Codex plan accepts a request with no `instructions` field. As a first
message the same text is about 490 tokens larger, and those tokens are read
from the cache after the first call.

Limitations: one run per arm. The probe asks for a one-word reply, so it does
not show that a model follows a developer message as well as the field. The
system prompt in the probe is the prompt file alone (about 2,900 tokens); a real
run adds the policies. `probe.py` and `mid_run_note.py` read
`agents/general/prompts/system.md`, which moved, so they do not run as they are.

```sh
.venv/bin/python -m experiments.codex_prompt_cache.instructions_place --arm field first-message both    # about 80k tokens
.venv/bin/python -m experiments.codex_prompt_cache.instructions_place --model gpt-6-luna --arm first-message
```

Recorded numbers: [`results.json`](codex_prompt_cache/results.json).

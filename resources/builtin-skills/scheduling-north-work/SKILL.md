---
name: scheduling-north-work
description: "Use when a user asks North to run a task later or repeatedly through a one-shot, wall-clock, or fixed-interval schedule."
intents: [create-schedule]
domains: [general, engineering]
---
# Scheduling North work

> A schedule is a trigger, not the capability that performs the work. A reminder - text to tell the user at a time - is a schedule with a `message`, delivered as it is: no flow, no test run. Work north must do at a time runs an active flow.

## Procedure
1. Identify what must run, when it must run, and what result or notification proves each run completed. Take the user's timezone only from North settings via trusted runtime context; it is read-only schedule information, not a question or per-flow input.
2. Inspect existing schedules and reusable flows. Update the schedule that already owns the job instead of creating a duplicate, and reuse a flow that already does the work.
3. Choose exactly one timing model: a one-shot local datetime, a fixed interval in minutes, or a recurring wall-clock time with optional weekdays.
   - Use `ask_user` for missing timing details before authoring or installing: one-time date/time or recurrence interval or days/time. Do not ask for timezone or pass an override: use the timezone configured in North settings. Never invent a time from "daily" or "in the morning". Creating a flow also requires an explicit manual-only versus one-time versus recurring choice; follow the authoring-a-north-flow setup checklist. Do not ask again for timing already supplied.
4. For a reminder, skip to step 7 and pass `message` (written to the user) instead of `flow`. Otherwise, if no flow does the work yet, create one (`create_flow`: one step of instructions or an existing skill, with each value it needs as a literal in the step's `inputs`, because a schedule gives a run no inputs); it is tested once and is live if the test completes. Verify every referenced skill, tool, credential, and external environment exists. The flow must be live, not a draft.
5. For browser work, check `browser:list_profiles` before scheduling. If no saved profile fits the task's purpose, ask the user to add and connect one under Browser profiles in the dashboard, then preflight it and verify the login while the user is present. Existing profiles expose sessions, cookies, tabs, and extensions.
6. Put bounded work in the flow's instructions: limits, deduplication key, retry behavior, per-item failures, approval boundary, and prohibited final actions. A timer must never turn an unsafe action into unattended authority.
7. Create or update the schedule with `message` or `flow`, then list it back and verify its label, flow, timing mode, timezone, enabled state, and next firing.
8. For a flow, its test run is the safe first run; a reminder has none and is not delivered early. Distinguish “schedule installed” from “first scheduled run completed,” which the flow's run history shows.
9. Report the next local run time, where a reminder will appear (the result's `delivered_to`, nowhere else), and how the user can pause, edit, or remove the schedule.

## Done when
- The underlying capability is operational, one unambiguous trigger is stored, the next firing is correct in the user's timezone, and safety and completion evidence are explicit.

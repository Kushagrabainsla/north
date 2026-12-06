# Answer quality before and after the memory changes

## Question

Do north's final answers get better with the memory changes (PRs #148-#153), and not only its memory search?

## Arms

| arm | code |
|---|---|
| `before` | 520fc05e, main before the memory changes |
| `after` | fb814230, main with the six memory PRs |

Both arms use the same model (the routing in `~/.north/settings.json`) and start from the same copy of the memory.

## Method

1. `warmup.py` runs, once per arm, the startup fact upkeep of that arm on a copy of the memory backup. The result is
   the arm's memory template.
2. `run.py` runs the tasks chosen in `~/.north/experiments/memory_quality/tasks.json` (format in `common.py`). Each
   task gets a fresh north server from the arm's checkout, a
   temporary home with the arm's memory template, free ports, an empty temporary workspace and a new conversation.
   The time limit is 240 s; a task that is not done then is cancelled.
3. `judge.py` gives one model call per task the question, the memory text and both answers as A and B, in an order
   from a fixed seed.
4. `report.py` writes `results.json` and prints the numbers.

## Safety

- The user's live north is not touched: not its port, its databases or its processes.
- A test home holds only the model login, the provider keys, the settings with `browser_profiles` empty and autonomy
  `safe`, and the four memory stores. A renewed login is handed back.
- The background learning is off, so tasks do not change the memory and use fewer model calls: background tasks off
  (no task-end notes, skills, flows or schedules), fact learning budget 0, onboarding off. The memory-use judge has no
  switch and still runs.

## Data

The questions and the memory copy are read from `~/.north/experiments/`. All results go to
`~/.north/experiments/memory_quality/`. Nothing personal is in the repo.

## Run

```bash
.venv/bin/python experiments/memory_quality/warmup.py --arm before --checkout /abs/path/to/before
.venv/bin/python experiments/memory_quality/warmup.py --arm after --checkout /abs/path/to/after
.venv/bin/python experiments/memory_quality/run.py --arm before --checkout /abs/path/to/before
.venv/bin/python experiments/memory_quality/run.py --arm after --checkout /abs/path/to/after
.venv/bin/python experiments/memory_quality/judge.py --checkout /abs/path/to/after
.venv/bin/python experiments/memory_quality/report.py
```

---
name: adding-a-north-tool
description: "Use when North must create or update an atomic executable capability because no registered tool can perform a required action."
intents: [create-tool]
domains: [general, engineering]
---
# Adding a tool to north

> A tool is one action north can take, written as one Python file. Reuse first; create only for a real gap; the job is done when the tool is live and the user's request works with it, not when the file exists.

## Decide first
- Call `create_tool` with `action='list'`. If a tool already owns the action, use it, or `read` and `update` it. A new phrasing or workflow is not a reason for another tool.
- A one-off job is done with `bash` or `write_file`, not a tool. A procedure (steps and judgement) is a skill; an ordered, repeatable process is a flow.
- Build one tool for the user's task, not one per API endpoint: `get_weather` that answers the question, not `geocode` plus `forecast`.
- Lights, plugs or switches: follow `adding-a-home-device` instead, which also makes their panel on the Views page.

## Ask once, before writing
Work out what you can yourself (which public service, its URL, its response format). Then, if anything only the user can decide is still open (which account, which device, what counts as done, whether it may change or send anything), ask it all in **one** `ask_user` call, one item of `questions` each. Do not ask what you can find out, and do not ask again for what the user already said.

Prefer a service that needs no key (Open-Meteo for weather, for example). When a key or password is unavoidable, it is one of the user's secrets. `create_tool` `action='list'` names the secrets already saved; use one that fits. Otherwise choose a short name (`openweather`) and call `request_secret` with it and one sentence on why the tool needs it: the user types the value on a card, north saves it, and you get back only the name. Ask for a login's parts (email and password) on one card. You only ever see a secret's name: never ask for its value in chat or with `ask_user`, and never write it into the code.

## What north expects from the file
North checks most of these itself before the test call, and a draft that misses one comes back with the exact fix to make.

A tool runs in its own process and its own Python environment, in north's sandbox: it reaches the network, its own folder and temp, and nothing of north's home or the user's credentials. From north it imports only `tools.base` (`Tool`), `tools.models` (`ToolInput`, `ToolOutput`) and `config.secret_store` (`secret`).

1. One class that subclasses `Tool` (from `tools.base`), takes no constructor arguments, and sets:
   - `name`: snake_case, specific (`get_weather`, not `weather_tool` or `helper`).
   - `description`: what it does, when to use it, and when not to. Write it for someone who has never seen the service: name the inputs, units and limits.
   - `parameters_schema`: a JSON object schema. Unambiguous names (`city`, not `q`; `user_id`, not `user`), a description for each, an `enum` for a fixed set of choices, and `required` listing only what has no sensible default.
2. `async def run(self, input: ToolInput) -> ToolOutput`. The call's arguments are the dict `input.params`; nothing else carries them.
3. Return, never raise: `ToolOutput(success=True, data={...})`, or `ToolOutput(success=False, error="...")` with an error that says what to change, ideally with a valid example (`"Unknown city 'Pariss'. Pass a city name such as 'Paris' or 'Paris, Texas'."`). Use `failure_kind="not_found"` when the thing asked for does not exist.
4. Say when a call changes something. A tool that writes files, sends, posts, buys, deletes or switches a device sets `is_mutating = True`, so north asks before it runs. A tool where only some calls change things names the ones that only read in `read_only_when` (below), so a panel can read them. A tool that only reads sets neither.
5. Never freeze it: it is `async`. Use `httpx.AsyncClient(timeout=...)` for the web, `await asyncio.sleep` to wait, and `await asyncio.to_thread(fn, ...)` for a blocking library call.
6. Packages: the standard library, `httpx` and `pydantic` are always there. Name every other package it imports in `create_tool`'s `packages`, each at one exact version (`["python-kasa==0.12.0"]`); north installs them in the tool's own environment, and the approval card lists them. Check the version exists on PyPI before naming it.
7. Files the tool keeps go in its own folder, which is its working folder: use a relative path (`Path("state.json")`). Never write a fixed path to north's home or a user folder (`/Users/...`): the sandbox closes them. Never read `os.environ`: a key comes from `secret(name)`, below.
8. A tool that runs a job between calls (music that drives lights, a watcher) sets `keeps_running = True`, so north does not stop its process when it is idle. Its `run` starts and stops the job, for example with `asyncio.create_task`. Every process the tool starts, a daemon in its own session too, stops when north stops the tool's process: when it is idle, updated or deleted, and when north stops. Do not keep state in a separate daemon.
9. Return what a person or the next step needs, by name, not raw API payloads: `"city": "Paris"`, not `"geo_id": 2988507`. Keep it small; cut long lists and say how many were left out. `format_output(data)` turns `data` into one or two readable lines.

A tool whose calls are mixed names the ones that change nothing. North trusts this because the tool runs in the sandbox; a panel can then read those calls:

```python
    is_mutating = True
    read_only_when = {"action": ["status", "list"]}  # reading the status or the list changes nothing
```

A tool that sends something to a person other than the user (an email, a message, a post), or that spends money, says so. North then asks about each such call, never reuses an earlier yes for one, and does not repeat the same one in a task:

```python
    is_mutating = True
    sends_to_others = True  # or: spends_money = True
```

A tool that needs a key declares it, and reads it inside `run`. North gives the tool only the secrets it declares, names them on the approval card, and hides their values from anything the tool returns:

```python
from config.secret_store import secret


class GetForecastTool(Tool):
    uses_secrets = ("openweather",)

    async def run(self, input: ToolInput) -> ToolOutput:
        key = secret("openweather")
```

## A complete example

```python
from __future__ import annotations

from typing import Any

import httpx

from tools.base import Tool
from tools.models import ToolInput, ToolOutput

_GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST = "https://api.open-meteo.com/v1/forecast"


class GetWeatherTool(Tool):
    name = "get_weather"
    description = (
        "Current weather and today's high and low for a city, from Open-Meteo (no account needed). "
        "Use for questions like 'what is the weather in Pune'. Not for forecasts beyond today."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "City name, optionally with country: 'Pune' or 'Paris, France'."},
            "units": {"type": "string", "enum": ["celsius", "fahrenheit"], "description": "Default celsius."},
        },
        "required": ["city"],
    }

    def format_output(self, data: dict[str, Any]) -> str:
        return f"{data['city']}: {data['now']}{data['unit']} now, {data['low']}-{data['high']}{data['unit']} today"

    async def run(self, input: ToolInput) -> ToolOutput:
        city = str(input.params.get("city") or "").strip()
        units = input.params.get("units") or "celsius"
        if not city:
            return ToolOutput(success=False, error="Pass a city name, such as 'Pune'.")
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                found = (await client.get(_GEOCODE, params={"name": city, "count": 1})).json().get("results")
                if not found:
                    return ToolOutput(
                        success=False, failure_kind="not_found",
                        error=f"No city called {city!r}. Check the spelling or add the country: 'Paris, France'.",
                    )
                place = found[0]
                response = await client.get(_FORECAST, params={
                    "latitude": place["latitude"], "longitude": place["longitude"], "current": "temperature_2m",
                    "daily": "temperature_2m_max,temperature_2m_min", "forecast_days": 1, "temperature_unit": units,
                })
                response.raise_for_status()
                weather = response.json()
        except httpx.HTTPError as exc:
            return ToolOutput(success=False, error=f"Open-Meteo did not answer ({exc}). Try again in a minute.")
        return ToolOutput(success=True, data={
            "city": f"{place['name']}, {place.get('country', '')}".strip(", "),
            "unit": "°C" if units == "celsius" else "°F",
            "now": weather["current"]["temperature_2m"],
            "high": weather["daily"]["temperature_2m_max"][0],
            "low": weather["daily"]["temperature_2m_min"][0],
        })
```

## Create it and prove it
1. Call `create_tool` with `action='create'`, the tool's `name`, the full file as `content`, its `packages` if it needs any, and `test_params`: the smallest real input that shows it works (`{"city": "Pune"}`). The user is asked once. North then makes its environment, checks the file there, makes that one real call (anything it changes still asks), and switches the tool on if it succeeds.
2. If it comes back as a draft, read the error, fix exactly that, and send the whole corrected file again (`create` replaces your own draft; `update` changes a live tool). A failing version never replaces the live one. If the test failed because a service could not be reached, say so instead of rewriting working code.
3. Then use the tool for the user's original request and report the real result.
4. If the user asks to remove a tool north wrote, call `create_tool` with `action='remove'` and its `name`. It deletes the code, the draft, the environment and the tool's own folder. A built-in tool cannot be removed.

## Common mistakes
- Guessing how arguments arrive (`input.parameters`, `input.get(...)`): it is always `input.params`.
- `raise ValueError(...)` for a bad input: return `ToolOutput(success=False, error=...)` that says how to fix it.
- `requests.get(...)` or `time.sleep(...)`: both block; use `httpx.AsyncClient` and `await asyncio.sleep`.
- A package imported but not named in `packages`, or named without one exact version: the check says which.
- Importing more of north than `tools.base`, `tools.models` and `config.secret_store`: the rest is not in the tool's environment.
- A tool that sends, writes or switches something without `is_mutating = True`: north would run it without asking.
- A tool that emails, messages or posts to other people, or pays, without `sends_to_others = True` or `spends_money = True`: north could send the same thing twice.
- Returning a whole API response: pick the fields that answer the question.
- A key asked for in chat, written into the code, or read from `os.environ`: it is a secret the user adds on the dashboard, and the tool reads it with `secret(name)`.
- A test call that changes something real when a reading call would prove the same.

## Done when
- `create_tool` reports the tool live, the user's request was answered with it, and you said what it returned. If its test failed, say "tool draft created" and why; creating the file is never the user's outcome.

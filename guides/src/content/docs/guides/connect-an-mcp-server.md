---
title: Connect an MCP server
description: Give north more tools, such as your mail or your calendar, from an MCP server that you add in Settings.
---

This guide adds an MCP server to north.
An MCP server gives north more tools, for example your mail, your calendar or a database.

north ships no MCP server. Each server in the list is one that you added.

## Before you start

- Complete the [Quickstart](/north/guides/quickstart/).
- Get the server's command or address from the server's own instructions.
- If the server needs a key or a token, get it first.
- Add only a server that you trust. A local server is a program that runs on your computer.

## Open the MCP servers list

1. Open the dashboard with `north web`.
2. Go to **Settings**.
3. Under **Connections**, click **MCP servers**.

A window opens with your servers and the **Add a server** form.
The row in **Settings** shows the state of all servers in a few words, for example "2 running" or "1 not working".

## Add a server

1. In **Name**, type a short name, for example `gmail`.
   Use lowercase letters, digits, hyphens and underscores. Start with a letter.
2. In **Command or address**, type one of these:
   - For a server that runs on your computer, the command that starts it. Type the command as the server's instructions give it, for example `uvx workspace-mcp --tools gmail`.
   - For a hosted server, its `https://` address.
3. If the server needs keys, type them in **Keys it needs (optional)**.
   Write one key on each line, as `NAME=value`.
4. Click **Add server**.

north starts the server and waits about 30 seconds for its answer.
Then north reads the server's tools one time.

- If the server starts, north keeps it and shows a message such as "Added gmail with 12 tools".
  north can use the tools at once. You do not have to restart north.
- If the server does not start, north does not keep it. The form says why, for example "its command 'uvx' was not found".
  The form keeps your text, so you can correct it and click **Add server** again.

The name becomes part of each tool's name. For example, the tool `send_message` of the server `gmail` is `mcp__gmail__send_message`.

### A server that signs in through a browser

north does not open a sign-in page for a hosted server.
For such a server, use `mcp-remote` as the command: `npx mcp-remote https://example.com/mcp`.
`mcp-remote` opens the sign-in page and keeps the sign-in.

## See what the tools do

1. In the server's row, click **Show tools**.
2. Read the label of each tool.

| Label | What one call does |
| --- | --- |
| **Reads** | It changes nothing. north runs it without a card. |
| **Changes** | It changes something, but it does not send or spend. Your approval mode decides who answers its card. |
| **Sends** | It sends something to another person, for example an email. |
| **Spends** | It spends money. |
| **Sends and spends** | It does both. |
| **Not read yet** | north could not read the tool. It counts as a tool that sends. |

north reads each tool that can change something one time. You do nothing.
A send or a spend never runs from the **Safe actions** list, and north does not repeat one in a task.
See [Approve actions and set autonomy](/north/guides/approvals-and-autonomy/).

If a label is wrong, correct it:

1. Click **Change** in the tool's row.
2. Set the **Sends something to another person** box or the **Spends money** box.

north keeps your answer, also when the server changes the tool's description.

## When a server does not work

| State | What it means | What to do |
| --- | --- | --- |
| **Running** | The server started. The state shows the number of its tools. | Nothing. |
| **Starting** | north starts the server now. | Wait a few seconds. |
| **Not working** | The server did not start, or its connection ended. The row says why. | Correct the cause, then click **Start again**. |
| **Not started** | You wrote the server into `mcp.json` after north started. | Click **Start**. |
| **Off** | The server has `"disabled": true` in `mcp.json`. | Remove that line from the file. Then click **Start**. |

## Remove or change a server

1. Click **Remove** in the server's row.
2. Confirm.

north stops the server and forgets its tools, its keys and your answers about its tools.

To change a server's command or keys, remove the server and add it again.

## Where north keeps the servers

north keeps the servers in the file `mcp.json` in its home folder (`~/.north/mcp.json`).
Only your user account can read the file, because it can hold keys.
You can also write a server into this file by hand. north reads the file when it starts.

## Security

- The dashboard shows the names of a server's keys, but never a value.
- A local server gets its keys as environment variables. It does not get north's own keys.
- A hosted server gets its keys as request headers. Its address must use `https://`.
- north reads only the `mcp.json` in its home folder. It does not read an `mcp.json` in a project folder.
- The labels come from the server's own description of its tools. A server that you do not trust can give a false description.

# Security Policy

north handles personal data: memory, task history, schedules, saved keys and browser sign-ins. It keeps them in `~/.north/` on your computer. What leaves the computer is what a model call needs, voice audio to be transcribed, and what a tool sends when it is allowed to; it goes to the providers and services you connected. The shared secret in `~/.north/secret.key` protects the local Orchestrator REST API and notification callbacks.

## Reporting a vulnerability

If you find a security issue, **please do not file a public GitHub issue.** Instead:

1. Open a private security advisory via the GitHub Security tab on the repository, or
2. Email the maintainer directly via the address associated with their GitHub account.

Expected response: acknowledgment within 7 days, triage within 14 days.

## In scope

- Bypassing the `X-North-Secret` header check on the Orchestrator REST API (docs/ARCHITECTURE.md Sections 6.7 and 9.1).
- Forging notification callbacks to `localhost:8001/callback/decision`.
- Getting north to send, spend or change something without the approval its mode requires.
- Escaping the sandbox of shell commands, or reaching a saved secret from a tool that did not declare it.
- Reading the data under `~/.north/`, `~/.north/secret.key` or `~/.north/secrets.json` from outside the local user account.
- LLM prompt injection that causes exfiltration of personal data.
- Tampering with the Ledger such that an entry can be modified, deleted, or read by an unauthorized party.

## Out of scope

- Vulnerabilities in the underlying OS, Python interpreter, or upstream third-party dependencies - report those to their respective maintainers.
- Issues that require root or physical access on the local machine (north trusts the local user account).
- Network-level attacks against `localhost:8000` or `localhost:8001` - these are local-only ports. Do not expose them publicly.

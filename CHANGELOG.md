# Changelog

## 0.1.1 (2026-12-20)

Security

* Deny MCP methods that no rule covers (`resources/*`, `prompts/*`, `tasks/*`, ...).
  They used to be forwarded without a check. `FGA_PASSTHROUGH_METHODS` opts out per method.
* Replace a `tools/list` response that cannot be parsed with an empty list instead of
  forwarding it unfiltered.
* Escape tool names in logs, so a crafted name cannot forge a log line.
* Example rules deny unlisted tools (`"default": null`), and the README shows the
  complete rule set including the `editor` check on `docs___update_document`.

Fixed

* An unresponsive OpenFGA server now ends in a deny instead of a Lambda timeout: the SDK
  retries once instead of three times (`FGA_MAX_RETRIES`).
* The SAM template can be deployed inside a VPC (duplicate managed policy removed).

Changed

* Overlapping tool patterns: the most specific one wins, not the first one listed.
* Invalid placeholders are rejected when the rules load. Claim names may contain `:`.

Added

* `deploy/live-test/`: a disposable AgentCore Gateway environment with allow/deny and
  outage checks, and a demo with a real agent (headless Claude Code).
* `README.ja.md`: the Japanese summary, moved out of the README.

## 0.1.0

* First version.

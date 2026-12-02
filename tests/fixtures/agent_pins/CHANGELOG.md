# Changelog

## 2.1.332

- Fixed `claude auth login` reporting `Login successful.` when a claude.ai login could not be saved: it now exits 1 and says what to check, such as a leftover lock file or a full disk

## 2.1.331

- Fixed MCP tool calls hanging for up to 30 minutes on some malformed replies from a local or WebSocket server
- Fixed the first-run theme list showing too few themes in short windows, and /usage and other tall screens coming out garbled there

## 2.1.325

- Fixed a security issue in how zstd-compressed responses are decoded

## 2.1.321

- Changed mods' own tool calls (`$.tool.call`, `$.mcp.call`) to raise no permission prompt, even under your own ask rules or in `dontAsk` and `-p` runs; deny rules and organization policy still apply

## 2.1.317

- Added a warning to `/schedule` when a new cloud scheduled task gets connectors you did not ask for, with how to remove them

## 2.1.316

- Added `CLAUDE_CODE_DISABLE_ULTRATHINK`, which turns the `ultrathink` keyword off

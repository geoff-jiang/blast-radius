# Changelog

## 0.2.0 (not released yet)

- Added the `check-release` skill, and packaged it as a Claude Code plugin.
- Added `blast-radius script`, which runs one script on both versions and
  compares the output. It finds breaks that raise no error and that tests miss.
- Added `blast-radius --version`.
- Removed `blast-radius report`. The skill has Claude write the report.

## 0.1.0

- First version: `run`, `label`, `report` and `doctor`.

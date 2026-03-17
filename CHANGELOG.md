# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Changed
- Added dual auth mode for both sync scripts with default `user` mode:
  - `--auth-mode user|app` (default: `user`)
  - `--user-access-token` (and env fallbacks)
  - `--app-id` / `--app-secret` now apply to `app` mode only
- Updated output payload to include `auth_mode` for easier troubleshooting.
- Updated `README.md` quick start to user-first workflow, with explicit app-mode examples.

## [0.1.0] - 2026-03-16

### Added
- Added `scripts/feishu_sync_folder.py`:
  - Batch import for local `docx/pdf/md/txt` files.
  - Incremental sync with file state tracking (`mtime + size + sha256`).
  - Idempotent dedup based on content hash.
  - Folder and document naming templates.
  - Retry and backoff for auth/API/upload/network failures.
  - Preflight permission check mode.
  - Auto-generated JSON and CSV sync reports.
  - Optional cleanup of uploaded temporary files after import.
- Added `scripts/feishu_import_local_docx.py`:
  - Single-file import helper for `docx/pdf/txt/md`.
  - Retry/backoff support and JSON output mode.
- Added `tools/sanitize_before_push.py`:
  - Local repository scan for likely sensitive content before push.
- Added security and publishing guidance:
  - `SECURITY.md`
  - `.gitignore` for secrets, runtime artifacts, reports, and local docs.

### Notes
- This release targets personal/private repository usage.
- Cross-tenant direct document copy may be restricted by Feishu permissions.

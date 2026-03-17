# feishu-doc-sync

A practical Feishu/Lark document sync toolkit for personal and small-team workflows.

Core goals:
- Batch import local docs into Feishu
- Incremental sync to avoid repeated full imports
- Idempotent dedup to prevent duplicate docs
- Actionable reports for sharing and troubleshooting

Supported file types:
- `docx`
- `pdf`
- `md`
- `txt`

## Features

- Batch folder sync: `scripts/feishu_sync_folder.py`
- Incremental sync by `mtime + size + sha256`
- Dedup by content hash
- Folder/name template strategy
- Retry + backoff for transient API/network failures
- Preflight permission checks
- JSON + CSV reports for every run
- Optional cleanup of uploaded temporary files

## Requirements

- Python 3.10+
- User mode (default): a valid `user_access_token`
- App mode (optional): Feishu self-built app credentials
- Recommended scope: `drive:drive`

## Quick Start

1. Set user token in environment variables (default mode is `user`):

```powershell
setx FEISHU_USER_ACCESS_TOKEN "u-xxx"
```

2. Reopen terminal, run preflight:

```powershell
python .\scripts\feishu_sync_folder.py --source-dir "D:\docs" --preflight-only
```

3. Run sync:

```powershell
python .\scripts\feishu_sync_folder.py `
  --source-dir "D:\docs" `
  --project-name "PersonalDocs" `
  --folder-template "{project}/{date}" `
  --name-template "{stem}"
```

4. If you want app identity upload, switch auth mode explicitly:

```powershell
setx FEISHU_APP_ID "cli_xxx"
setx FEISHU_APP_SECRET "xxx"
python .\scripts\feishu_sync_folder.py --source-dir "D:\docs" --auth-mode app
```

## Common Parameters

- `--source-dir`: local source folder (required)
- `--target-folder`: Feishu folder token/url (default: root)
- `--auth-mode user|app`: auth mode (default: `user`)
- `--user-access-token`: token used in user mode
- `--app-id` / `--app-secret`: credentials used in app mode
- `--recursive / --no-recursive`: scan recursively or not
- `--folder-template`: target folder strategy
- `--name-template`: document naming strategy
- `--date-source run|mtime`: template date source
- `--dry-run`: plan only, no import
- `--preflight-only`: check permissions/access only
- `--json-output`: machine-friendly output
- `--retries`: retry count for transient failures
- `--retry-backoff`: retry backoff base seconds
- `--poll-interval`: import task polling interval
- `--timeout`: import timeout seconds
- `--keep-uploaded-file`: keep uploaded temp files

Template fields:
- `{project}` `{date}` `{year}` `{month}` `{day}`
- `{rel_dir}` `{rel_path}`
- `{stem}` `{ext}` `{filename}`

## Reports and State

Per run outputs:
- State file: `<source-dir>/.feishu_sync_state.json`
- JSON report: `<source-dir>/.feishu_sync_reports/sync_report_<timestamp>.json`
- CSV report: `<source-dir>/.feishu_sync_reports/sync_report_<timestamp>.csv`

Each item includes:
- status (`imported` / `skipped_unchanged` / `skipped_dedup` / `failed`)
- reason/error
- target folder
- Feishu doc URL/token
- elapsed time

## Single-File Import

Use `scripts/feishu_import_local_docx.py` for one-off imports:

```powershell
python .\scripts\feishu_import_local_docx.py --file "D:\docs\a.docx"
```

Switch to app mode when needed:

```powershell
python .\scripts\feishu_import_local_docx.py --file "D:\docs\a.docx" --auth-mode app
```

## Security and Sanitization

- See [SECURITY.md](./SECURITY.md)
- Run scanner before push:

```powershell
python .\tools\sanitize_before_push.py --root .
```

## Release Notes

- See [CHANGELOG.md](./CHANGELOG.md)

## Repository Metadata

- Suggested About/Topics: see [REPO_DESCRIPTION.md](./REPO_DESCRIPTION.md)

## Structure

```text
feishu-doc-sync/
  scripts/
    feishu_sync_folder.py
    feishu_import_local_docx.py
  tools/
    sanitize_before_push.py
  .gitignore
  CHANGELOG.md
  README.md
  REPO_DESCRIPTION.md
  SECURITY.md
```

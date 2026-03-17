#!/usr/bin/env python3
"""Bulk sync local files into Feishu Docs with incremental + dedup support."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import mimetypes
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen


ALLOWED_EXTENSIONS = {"docx", "pdf", "txt", "md"}
RETRYABLE_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}
RETRYABLE_API_CODES = {99991663, 99991668, 99991669}
STATE_VERSION = 1


class FeishuSyncError(RuntimeError):
    """Raised when sync actions fail."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _local_now() -> datetime:
    return datetime.now().astimezone()


def _sleep_backoff(base: float, attempt: int) -> None:
    time.sleep(max(base, 0.1) * (2 ** attempt))


def _is_retryable_api(code: int, msg: str) -> bool:
    msg_low = msg.lower()
    return code in RETRYABLE_API_CODES or "rate limit" in msg_low or "too many requests" in msg_low


def _http_json(
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    body: Optional[Dict[str, Any]] = None,
    retries: int = 2,
    retry_backoff: float = 1.0,
) -> Dict[str, Any]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    for attempt in range(max(0, retries) + 1):
        request = Request(url=url, data=data, method=method.upper())
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urlopen(request, timeout=45) as response:
                payload = response.read().decode("utf-8")
            break
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code in RETRYABLE_HTTP_CODES and attempt < retries:
                _sleep_backoff(retry_backoff, attempt)
                continue
            raise FeishuSyncError(f"HTTP {exc.code} calling {url}: {detail}") from exc
        except URLError as exc:
            if attempt < retries:
                _sleep_backoff(retry_backoff, attempt)
                continue
            raise FeishuSyncError(f"Network error calling {url}: {exc}") from exc

    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise FeishuSyncError(f"Invalid JSON from {url}: {payload[:400]}") from exc


def _parse_folder_token(folder_input: str) -> str:
    value = folder_input.strip()
    if value and "/" not in value and ":" not in value:
        return value

    parsed = urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid --target-folder value: {folder_input}")

    parts = [segment for segment in parsed.path.split("/") if segment]
    for index, segment in enumerate(parts):
        if segment == "folder" and index + 1 < len(parts):
            return parts[index + 1]
    raise ValueError(f"Cannot parse folder token from URL: {folder_input}")


def _state_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path.resolve())))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _safe_name(value: str, fallback: str) -> str:
    clean = re.sub(r"[\\/]+", "-", value).strip().strip(".")
    return clean or fallback


def _render_template(template: str, context: Dict[str, str], label: str) -> str:
    try:
        return template.format(**context)
    except KeyError as exc:
        key = str(exc).strip("'")
        raise FeishuSyncError(f"{label} uses unknown field '{key}'.") from exc


def _split_folder_segments(folder_path: str) -> List[str]:
    folder_path = folder_path.replace("\\", "/").strip("/")
    segments = []
    for segment in folder_path.split("/"):
        clean = segment.strip()
        if not clean or clean == ".":
            continue
        segments.append(clean)
    return segments


def _load_state(state_path: Path) -> Dict[str, Any]:
    if not state_path.exists():
        return {"version": STATE_VERSION, "files": {}, "hash_index": {}}
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise FeishuSyncError("State file format invalid (root is not object).")
    raw.setdefault("version", STATE_VERSION)
    raw.setdefault("files", {})
    raw.setdefault("hash_index", {})
    if not isinstance(raw["files"], dict) or not isinstance(raw["hash_index"], dict):
        raise FeishuSyncError("State file format invalid (files/hash_index must be objects).")
    return raw


def _save_state(state_path: Path, state: Dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state["version"] = STATE_VERSION
    state["updated_at"] = _utc_now_iso()
    temp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    temp_path.write_text(payload, encoding="utf-8")
    try:
        temp_path.replace(state_path)
    except PermissionError:
        state_path.write_text(payload, encoding="utf-8")
        try:
            temp_path.unlink()
        except OSError:
            pass


def _collect_files(source_dir: Path, recursive: bool) -> List[Path]:
    files = []
    iterator = source_dir.rglob("*") if recursive else source_dir.glob("*")
    for candidate in iterator:
        if not candidate.is_file():
            continue
        ext = candidate.suffix.lower().lstrip(".")
        if ext in ALLOWED_EXTENSIONS:
            files.append(candidate.resolve())
    files.sort(key=lambda p: str(p).lower())
    return files


@dataclass
class FeishuClient:
    app_id: str
    app_secret: str
    api_host: str
    retries: int
    retry_backoff: float
    access_token: Optional[str] = None

    def _api_json(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = self.api_host.rstrip("/") + path
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"

        for attempt in range(max(0, self.retries) + 1):
            try:
                obj = _http_json(
                    method=method,
                    url=url,
                    headers=headers,
                    body=body,
                    retries=0,
                    retry_backoff=self.retry_backoff,
                )
            except FeishuSyncError:
                if attempt < self.retries:
                    _sleep_backoff(self.retry_backoff, attempt)
                    continue
                raise
            code = obj.get("code", 0)
            if code == 0:
                return obj.get("data", {})
            msg = str(obj.get("msg", "unknown error"))
            if _is_retryable_api(code, msg) and attempt < self.retries:
                _sleep_backoff(self.retry_backoff, attempt)
                continue
            log_id = obj.get("error", {}).get("log_id")
            if log_id:
                raise FeishuSyncError(
                    f"API {path} failed: code={code}, msg={msg}, log_id={log_id}"
                )
            raise FeishuSyncError(f"API {path} failed: code={code}, msg={msg}")

        raise FeishuSyncError(f"API {path} failed after retries.")

    def authenticate(self, auth_mode: str, user_access_token: Optional[str] = None) -> None:
        if auth_mode == "user":
            token = (user_access_token or "").strip()
            if not token:
                raise FeishuSyncError(
                    "Missing user access token. Set FEISHU_USER_ACCESS_TOKEN or pass --user-access-token."
                )
            self.access_token = token
            return

        url = self.api_host.rstrip("/") + "/open-apis/auth/v3/tenant_access_token/internal"
        for attempt in range(max(0, self.retries) + 1):
            try:
                obj = _http_json(
                    method="POST",
                    url=url,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    body={"app_id": self.app_id, "app_secret": self.app_secret},
                    retries=0,
                    retry_backoff=self.retry_backoff,
                )
            except FeishuSyncError:
                if attempt < self.retries:
                    _sleep_backoff(self.retry_backoff, attempt)
                    continue
                raise
            code = obj.get("code", 0)
            if code == 0 and obj.get("tenant_access_token"):
                self.access_token = obj["tenant_access_token"]
                return
            msg = str(obj.get("msg", "unknown error"))
            if _is_retryable_api(code, msg) and attempt < self.retries:
                _sleep_backoff(self.retry_backoff, attempt)
                continue
            raise FeishuSyncError(f"Auth failed: code={code}, msg={msg}")

        raise FeishuSyncError("Auth failed after retries.")
    def get_root_folder_token(self) -> str:
        data = self._api_json("GET", "/open-apis/drive/explorer/v2/root_folder/meta")
        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise FeishuSyncError("Cannot resolve root folder token.")
        return token

    def get_folder_meta(self, folder_token: str) -> Dict[str, Any]:
        return self._api_json(
            "GET", f"/open-apis/drive/explorer/v2/folder/{folder_token}/meta"
        )

    def list_children(self, folder_token: str) -> Dict[str, Dict[str, Any]]:
        data = self._api_json(
            "GET", f"/open-apis/drive/explorer/v2/folder/{folder_token}/children"
        )
        children = data.get("children")
        if isinstance(children, dict):
            return children
        return {}

    def create_folder(self, parent_folder_token: str, name: str) -> Dict[str, Any]:
        return self._api_json(
            "POST",
            "/open-apis/drive/v1/files/create_folder",
            body={"name": name, "folder_token": parent_folder_token},
        )

    def upload_file(self, file_path: Path, parent_folder_token: str, upload_name: str) -> str:
        boundary = "----FeishuSyncBoundary" + uuid.uuid4().hex
        url = self.api_host.rstrip("/") + "/open-apis/drive/v1/files/upload_all"
        content = file_path.read_bytes()
        mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        fields = {
            "file_name": upload_name,
            "parent_type": "explorer",
            "parent_node": parent_folder_token,
            "size": str(len(content)),
        }

        parts: List[bytes] = []
        for key, value in fields.items():
            parts.append(f"--{boundary}\r\n".encode("utf-8"))
            parts.append(
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
            )
            parts.append(str(value).encode("utf-8"))
            parts.append(b"\r\n")

        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(
            f'Content-Disposition: form-data; name="file"; filename="{upload_name}"\r\n'.encode(
                "utf-8"
            )
        )
        parts.append(f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"))
        parts.append(content)
        parts.append(b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        for attempt in range(max(0, self.retries) + 1):
            request = Request(url=url, data=body, method="POST")
            request.add_header("Authorization", f"Bearer {self.access_token}")
            request.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
            try:
                with urlopen(request, timeout=90) as response:
                    obj = json.loads(response.read().decode("utf-8"))
            except HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                if exc.code in RETRYABLE_HTTP_CODES and attempt < self.retries:
                    _sleep_backoff(self.retry_backoff, attempt)
                    continue
                raise FeishuSyncError(f"Upload failed HTTP {exc.code}: {detail}") from exc
            except URLError as exc:
                if attempt < self.retries:
                    _sleep_backoff(self.retry_backoff, attempt)
                    continue
                raise FeishuSyncError(f"Upload network error: {exc}") from exc

            code = obj.get("code", 0)
            msg = str(obj.get("msg", "unknown error"))
            if code == 0:
                token = obj.get("data", {}).get("file_token")
                if isinstance(token, str) and token:
                    return token
                raise FeishuSyncError("Upload succeeded but file_token missing.")
            if _is_retryable_api(code, msg) and attempt < self.retries:
                _sleep_backoff(self.retry_backoff, attempt)
                continue
            log_id = obj.get("error", {}).get("log_id")
            if log_id:
                raise FeishuSyncError(
                    f"Upload API failed: code={code}, msg={msg}, log_id={log_id}"
                )
            raise FeishuSyncError(f"Upload API failed: code={code}, msg={msg}")

        raise FeishuSyncError("Upload failed after retries.")

    def create_import_task(self, file_token: str, file_ext: str, target_folder_token: str) -> str:
        data = self._api_json(
            "POST",
            "/open-apis/drive/v1/import_tasks",
            body={
                "file_extension": file_ext,
                "file_token": file_token,
                "type": "docx",
                "point": {"mount_type": 1, "mount_key": target_folder_token},
            },
        )
        ticket = data.get("ticket")
        if not isinstance(ticket, str) or not ticket:
            raise FeishuSyncError("Import task created but ticket missing.")
        return ticket

    def query_import_task(self, ticket: str) -> Dict[str, Any]:
        data = self._api_json("GET", f"/open-apis/drive/v1/import_tasks/{quote(ticket)}")
        result = data.get("result")
        if isinstance(result, dict):
            return result
        return {}

    def wait_import_task(self, ticket: str, timeout_sec: int, poll_interval_sec: float) -> Dict[str, Any]:
        deadline = time.time() + max(timeout_sec, 5)
        last_result: Dict[str, Any] = {}
        while time.time() < deadline:
            result = self.query_import_task(ticket)
            last_result = result
            if result.get("token") and result.get("url"):
                return result
            if result.get("job_status") == 0:
                return result
            err_text = str(result.get("job_error_msg") or "").strip()
            if err_text and err_text.lower() not in {"success"}:
                raise FeishuSyncError(
                    f"Import task failed: ticket={ticket}, status={result.get('job_status')}, error={err_text}"
                )
            time.sleep(max(0.2, poll_interval_sec))
        raise FeishuSyncError(
            f"Timed out waiting import task: ticket={ticket}, last_result={last_result}"
        )

    def delete_uploaded_file(self, file_token: str) -> None:
        self._api_json("DELETE", f"/open-apis/drive/v1/files/{file_token}?type=file")


def _normalize_auth_mode(value: str) -> str:
    mode = (value or "").strip().lower()
    if mode in {"user", "app"}:
        return mode
    raise FeishuSyncError(f"Invalid --auth-mode value: {value}. Allowed: user, app.")


class FolderResolver:
    def __init__(self, client: FeishuClient) -> None:
        self.client = client
        self._folder_name_cache: Dict[str, Dict[str, str]] = {}

    def _get_folder_name_map(self, parent_token: str) -> Dict[str, str]:
        if parent_token in self._folder_name_cache:
            return self._folder_name_cache[parent_token]

        children = self.client.list_children(parent_token)
        by_name: Dict[str, List[str]] = {}
        for value in children.values():
            if not isinstance(value, dict):
                continue
            if value.get("type") != "folder":
                continue
            name = str(value.get("name") or "").strip()
            token = str(value.get("token") or "").strip()
            if not name or not token:
                continue
            by_name.setdefault(name, []).append(token)

        name_map: Dict[str, str] = {}
        for name, tokens in by_name.items():
            name_map[name] = sorted(tokens)[0]
        self._folder_name_cache[parent_token] = name_map
        return name_map

    def ensure_child(self, parent_token: str, child_name: str) -> str:
        name_map = self._get_folder_name_map(parent_token)
        if child_name in name_map:
            return name_map[child_name]

        created = self.client.create_folder(parent_token, child_name)
        token = created.get("token")
        if not isinstance(token, str) or not token:
            raise FeishuSyncError(f"Create folder succeeded but token missing (name={child_name}).")
        name_map[child_name] = token
        return token

    def ensure_path(self, base_token: str, segments: List[str]) -> str:
        token = base_token
        for segment in segments:
            token = self.ensure_child(token, segment)
        return token


def _build_context(
    file_path: Path,
    source_dir: Path,
    project_name: str,
    run_dt: datetime,
    date_source: str,
) -> Dict[str, str]:
    stat = file_path.stat()
    file_dt = datetime.fromtimestamp(stat.st_mtime).astimezone()
    date_dt = run_dt if date_source == "run" else file_dt
    rel_path = file_path.relative_to(source_dir).as_posix()
    rel_dir = file_path.relative_to(source_dir).parent.as_posix()
    if rel_dir == ".":
        rel_dir = ""
    return {
        "project": project_name,
        "date": date_dt.strftime("%Y-%m-%d"),
        "year": date_dt.strftime("%Y"),
        "month": date_dt.strftime("%m"),
        "day": date_dt.strftime("%d"),
        "stem": file_path.stem,
        "filename": file_path.name,
        "ext": file_path.suffix.lower().lstrip("."),
        "rel_path": rel_path,
        "rel_dir": rel_dir,
    }


def _write_reports(report_dir: Path, run_id: str, payload: Dict[str, Any]) -> Tuple[Path, Path]:
    report_dir.mkdir(parents=True, exist_ok=True)
    json_path = report_dir / f"sync_report_{run_id}.json"
    csv_path = report_dir / f"sync_report_{run_id}.csv"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    fields = [
        "source_file",
        "relative_path",
        "ext",
        "size_bytes",
        "mtime_iso",
        "sha256",
        "status",
        "reason",
        "target_folder_path",
        "target_folder_token",
        "upload_file_token",
        "import_ticket",
        "doc_token",
        "doc_url",
        "elapsed_sec",
        "processed_at",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for item in payload.get("items", []):
            row = {name: item.get(name, "") for name in fields}
            writer.writerow(row)
    return json_path, csv_path


def _log(message: str, verbose: bool) -> None:
    if verbose:
        print(message)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Bulk sync local files to Feishu Docs with incremental and dedup support."
    )
    parser.add_argument("--source-dir", required=True, help="Local source directory.")
    parser.add_argument(
        "--target-folder",
        default=None,
        help="Feishu target folder URL/token. Defaults to root folder.",
    )
    parser.add_argument(
        "--recursive",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Scan source directory recursively (default: true).",
    )
    parser.add_argument(
        "--project-name",
        default=None,
        help="Project label used by folder template. Defaults to source directory name.",
    )
    parser.add_argument(
        "--folder-template",
        default="{project}/{date}",
        help="Target folder template. Fields: {project},{date},{year},{month},{day},{rel_dir},{stem},{ext}.",
    )
    parser.add_argument(
        "--name-template",
        default="{stem}",
        help="Document name template. Fields: {project},{date},{year},{month},{day},{rel_dir},{stem},{ext}.",
    )
    parser.add_argument(
        "--date-source",
        choices=["run", "mtime"],
        default="run",
        help="Date source for template fields.",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="State JSON path. Defaults to <source-dir>/.feishu_sync_state.json",
    )
    parser.add_argument(
        "--report-dir",
        default=None,
        help="Report directory. Defaults to <source-dir>/.feishu_sync_reports",
    )
    parser.add_argument("--max-files", type=int, default=0, help="Limit number of files to process.")
    parser.add_argument("--dry-run", action="store_true", help="Plan only, do not import.")
    parser.add_argument("--preflight-only", action="store_true", help="Run permission checks only.")
    parser.add_argument(
        "--keep-uploaded-file",
        action="store_true",
        help="Keep uploaded source file in Feishu after import (default: delete it).",
    )
    parser.add_argument(
        "--auth-mode",
        choices=["user", "app"],
        default=(os.getenv("FEISHU_AUTH_MODE") or "user"),
        help="Auth mode. Default: user (FEISHU_AUTH_MODE can override).",
    )
    parser.add_argument(
        "--user-access-token",
        default=(
            os.getenv("FEISHU_USER_ACCESS_TOKEN")
            or os.getenv("LARK_USER_ACCESS_TOKEN")
            or os.getenv("FEISHU_ACCESS_TOKEN")
        ),
        help="User access token for --auth-mode user.",
    )
    parser.add_argument(
        "--app-id",
        default=os.getenv("FEISHU_APP_ID") or os.getenv("LARK_APP_ID"),
        help="Feishu app_id for --auth-mode app (or FEISHU_APP_ID env).",
    )
    parser.add_argument(
        "--app-secret",
        default=os.getenv("FEISHU_APP_SECRET") or os.getenv("LARK_APP_SECRET"),
        help="Feishu app_secret for --auth-mode app (or FEISHU_APP_SECRET env).",
    )
    parser.add_argument(
        "--api-host",
        default=os.getenv("FEISHU_OPEN_API_HOST", "https://open.feishu.cn"),
        help="Open API host.",
    )
    parser.add_argument("--timeout", type=int, default=180, help="Import task timeout seconds.")
    parser.add_argument("--poll-interval", type=float, default=1.5, help="Import poll interval seconds.")
    parser.add_argument("--retries", type=int, default=2, help="Retry count for transient failures.")
    parser.add_argument("--retry-backoff", type=float, default=1.0, help="Base backoff seconds.")
    parser.add_argument("--json-output", action="store_true", help="Print final summary as JSON only.")
    parser.add_argument("--verbose", action="store_true", help="Verbose progress logs.")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    auth_mode = (args.auth_mode or "user").strip().lower()
    source_dir = Path(args.source_dir).expanduser().resolve()
    if not source_dir.is_dir():
        print(f"ERROR: source directory not found: {source_dir}")
        return 2

    try:
        auth_mode = _normalize_auth_mode(auth_mode)
    except FeishuSyncError as exc:
        print(f"ERROR: {exc}")
        return 2

    if auth_mode == "user":
        if not (args.user_access_token or "").strip():
            print(
                "ERROR: missing user token. Set FEISHU_USER_ACCESS_TOKEN "
                "or pass --user-access-token."
            )
            return 2
    elif not args.app_id or not args.app_secret:
        print(
            "ERROR: missing app credentials for app mode. "
            "Set FEISHU_APP_ID/FEISHU_APP_SECRET or pass --app-id/--app-secret."
        )
        return 2

    state_path = (
        Path(args.state_file).expanduser().resolve()
        if args.state_file
        else source_dir / ".feishu_sync_state.json"
    )
    report_dir = (
        Path(args.report_dir).expanduser().resolve()
        if args.report_dir
        else source_dir / ".feishu_sync_reports"
    )
    project_name = args.project_name or source_dir.name
    run_dt = _local_now()
    run_id = run_dt.strftime("%Y%m%d_%H%M%S")

    try:
        state = _load_state(state_path)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: failed to load state file {state_path}: {exc}")
        return 1

    files_state: Dict[str, Dict[str, Any]] = state.get("files", {})
    hash_index: Dict[str, Dict[str, Any]] = state.get("hash_index", {})

    client = FeishuClient(
        app_id=args.app_id,
        app_secret=args.app_secret,
        api_host=args.api_host,
        retries=max(0, args.retries),
        retry_backoff=max(0.1, args.retry_backoff),
    )

    try:
        _log("Authenticating...", args.verbose)
        client.authenticate(auth_mode=auth_mode, user_access_token=args.user_access_token)
        base_folder_token = (
            _parse_folder_token(args.target_folder)
            if args.target_folder
            else client.get_root_folder_token()
        )
        _log(f"Preflight folder meta: {base_folder_token}", args.verbose)
        client.get_folder_meta(base_folder_token)
        client.list_children(base_folder_token)
    except (ValueError, FeishuSyncError) as exc:
        print(f"ERROR: preflight failed: {exc}")
        return 1

    if args.preflight_only:
        result = {
            "status": "preflight_ok",
            "auth_mode": auth_mode,
            "source_dir": str(source_dir),
            "base_folder_token": base_folder_token,
            "checked_at": _utc_now_iso(),
        }
        if args.json_output:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print("Preflight succeeded.")
            print(f"source_dir: {source_dir}")
            print(f"base_folder_token: {base_folder_token}")
        return 0

    all_files = _collect_files(source_dir, recursive=bool(args.recursive))
    if args.max_files > 0:
        all_files = all_files[: args.max_files]

    folder_resolver = FolderResolver(client)
    items: List[Dict[str, Any]] = []
    summary = {
        "total_files": len(all_files),
        "imported": 0,
        "skipped_unchanged": 0,
        "skipped_dedup": 0,
        "planned_import": 0,
        "failed": 0,
    }

    for file_path in all_files:
        start = time.time()
        rel_path = file_path.relative_to(source_dir).as_posix()
        stat = file_path.stat()
        ext = file_path.suffix.lower().lstrip(".")
        key = _state_key(file_path)
        previous = files_state.get(key, {})

        item: Dict[str, Any] = {
            "source_file": str(file_path),
            "relative_path": rel_path,
            "ext": ext,
            "size_bytes": stat.st_size,
            "mtime_iso": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds"),
            "sha256": "",
            "status": "",
            "reason": "",
            "target_folder_path": "",
            "target_folder_token": "",
            "upload_file_token": "",
            "import_ticket": "",
            "doc_token": "",
            "doc_url": "",
            "elapsed_sec": 0.0,
            "processed_at": _utc_now_iso(),
        }

        try:
            has_same_mtime = float(previous.get("mtime", -1)) == float(stat.st_mtime)
            has_same_size = int(previous.get("size", -1)) == int(stat.st_size)
            previous_hash = str(previous.get("sha256") or "")
            if has_same_mtime and has_same_size and previous_hash:
                sha = previous_hash
            else:
                sha = _sha256(file_path)

            item["sha256"] = sha

            if previous_hash and previous_hash == sha:
                item["status"] = "skipped_unchanged"
                item["reason"] = "No content change"
                item["doc_token"] = str(previous.get("doc_token") or "")
                item["doc_url"] = str(previous.get("doc_url") or "")
                item["target_folder_token"] = str(previous.get("target_folder_token") or "")
                item["target_folder_path"] = str(previous.get("target_folder_path") or "")
                summary["skipped_unchanged"] += 1
            elif sha in hash_index and hash_index[sha].get("doc_url"):
                dedup_ref = hash_index[sha]
                item["status"] = "skipped_dedup"
                item["reason"] = f"Duplicate content, reused {dedup_ref.get('source_relative_path', dedup_ref.get('source_file', 'existing doc'))}"
                item["doc_token"] = str(dedup_ref.get("doc_token") or "")
                item["doc_url"] = str(dedup_ref.get("doc_url") or "")
                item["target_folder_token"] = str(dedup_ref.get("target_folder_token") or "")
                item["target_folder_path"] = str(dedup_ref.get("target_folder_path") or "")
                summary["skipped_dedup"] += 1
            else:
                context = _build_context(
                    file_path=file_path,
                    source_dir=source_dir,
                    project_name=project_name,
                    run_dt=run_dt,
                    date_source=args.date_source,
                )
                folder_rel = _render_template(args.folder_template, context, "folder-template")
                folder_segments = _split_folder_segments(folder_rel)
                target_folder_path = "/".join(folder_segments)
                target_folder_token = (
                    folder_resolver.ensure_path(base_folder_token, folder_segments)
                    if folder_segments
                    else base_folder_token
                )

                raw_name = _render_template(args.name_template, context, "name-template")
                doc_name = _safe_name(raw_name, file_path.stem)

                item["target_folder_path"] = target_folder_path
                item["target_folder_token"] = target_folder_token

                if args.dry_run:
                    item["status"] = "planned_import"
                    item["reason"] = "Dry run"
                    summary["planned_import"] += 1
                else:
                    upload_name = f"{doc_name}.{ext}"
                    upload_file_token = client.upload_file(
                        file_path=file_path,
                        parent_folder_token=target_folder_token,
                        upload_name=upload_name,
                    )
                    ticket = client.create_import_task(
                        file_token=upload_file_token,
                        file_ext=ext,
                        target_folder_token=target_folder_token,
                    )
                    result = client.wait_import_task(
                        ticket=ticket,
                        timeout_sec=args.timeout,
                        poll_interval_sec=args.poll_interval,
                    )

                    item["status"] = "imported"
                    item["reason"] = "success"
                    item["upload_file_token"] = upload_file_token
                    item["import_ticket"] = ticket
                    item["doc_token"] = str(result.get("token") or "")
                    item["doc_url"] = str(result.get("url") or "")
                    summary["imported"] += 1

                    if not args.keep_uploaded_file and upload_file_token:
                        try:
                            client.delete_uploaded_file(upload_file_token)
                        except FeishuSyncError as cleanup_exc:
                            item["reason"] = f"success (cleanup warning: {cleanup_exc})"

            files_state[key] = {
                "source_file": str(file_path),
                "source_relative_path": rel_path,
                "size": int(stat.st_size),
                "mtime": float(stat.st_mtime),
                "sha256": item["sha256"],
                "status": item["status"],
                "doc_token": item["doc_token"],
                "doc_url": item["doc_url"],
                "target_folder_token": item["target_folder_token"],
                "target_folder_path": item["target_folder_path"],
                "updated_at": _utc_now_iso(),
                "last_error": "" if item["status"] != "failed" else item["reason"],
            }

            if item["status"] == "imported" and item["sha256"] and item["doc_url"]:
                hash_index[item["sha256"]] = {
                    "source_file": str(file_path),
                    "source_relative_path": rel_path,
                    "doc_token": item["doc_token"],
                    "doc_url": item["doc_url"],
                    "target_folder_token": item["target_folder_token"],
                    "target_folder_path": item["target_folder_path"],
                    "updated_at": _utc_now_iso(),
                }

        except Exception as exc:  # noqa: BLE001
            item["status"] = "failed"
            item["reason"] = str(exc)
            summary["failed"] += 1
            files_state[key] = {
                "source_file": str(file_path),
                "source_relative_path": rel_path,
                "size": int(stat.st_size),
                "mtime": float(stat.st_mtime),
                "sha256": item["sha256"],
                "status": "failed",
                "doc_token": str(previous.get("doc_token") or ""),
                "doc_url": str(previous.get("doc_url") or ""),
                "target_folder_token": str(previous.get("target_folder_token") or ""),
                "target_folder_path": str(previous.get("target_folder_path") or ""),
                "updated_at": _utc_now_iso(),
                "last_error": item["reason"],
            }

        item["elapsed_sec"] = round(time.time() - start, 3)
        items.append(item)
        _log(f"[{item['status']}] {rel_path} -> {item.get('doc_url', '')}", args.verbose)

    if not args.dry_run:
        state["files"] = files_state
        state["hash_index"] = hash_index
        _save_state(state_path, state)

    payload = {
        "run_id": run_id,
        "run_at": _utc_now_iso(),
        "source_dir": str(source_dir),
        "base_folder_token": base_folder_token,
        "auth_mode": auth_mode,
        "options": {
            "recursive": args.recursive,
            "project_name": project_name,
            "folder_template": args.folder_template,
            "name_template": args.name_template,
            "date_source": args.date_source,
            "dry_run": args.dry_run,
            "keep_uploaded_file": args.keep_uploaded_file,
            "max_files": args.max_files,
        },
        "summary": summary,
        "items": items,
        "state_file": str(state_path),
    }
    json_report_path, csv_report_path = _write_reports(report_dir, run_id, payload)
    payload["json_report"] = str(json_report_path)
    payload["csv_report"] = str(csv_report_path)

    if args.json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("Sync finished.")
        print(f"source_dir: {source_dir}")
        print(f"processed_files: {summary['total_files']}")
        print(f"imported: {summary['imported']}")
        print(f"skipped_unchanged: {summary['skipped_unchanged']}")
        print(f"skipped_dedup: {summary['skipped_dedup']}")
        print(f"planned_import: {summary['planned_import']}")
        print(f"failed: {summary['failed']}")
        print(f"state_file: {state_path}")
        print(f"json_report: {json_report_path}")
        print(f"csv_report: {csv_report_path}")

    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

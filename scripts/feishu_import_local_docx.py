#!/usr/bin/env python3
"""Import a local file into Feishu Docs (cross-tenant friendly workflow)."""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


class FeishuApiError(RuntimeError):
    """Raised for API and network errors."""


RETRYABLE_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}


def _sleep_backoff(base: float, attempt: int) -> None:
    # attempt starts from 0, so first retry waits base seconds.
    time.sleep(max(base, 0.1) * (2 ** attempt))


def _http_json(
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    body: Optional[Dict[str, Any]] = None,
    retries: int = 2,
    retry_backoff: float = 1.0,
) -> Dict[str, Any]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    raw = ""
    for attempt in range(max(0, retries) + 1):
        req = Request(url=url, data=data, method=method.upper())
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urlopen(req, timeout=40) as resp:
                raw = resp.read().decode("utf-8")
            break
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code in RETRYABLE_HTTP_CODES and attempt < retries:
                _sleep_backoff(retry_backoff, attempt)
                continue
            raise FeishuApiError(f"HTTP {exc.code} calling {url}: {detail}") from exc
        except URLError as exc:
            if attempt < retries:
                _sleep_backoff(retry_backoff, attempt)
                continue
            raise FeishuApiError(f"Network error calling {url}: {exc}") from exc

    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise FeishuApiError(f"Invalid JSON from {url}: {raw[:500]}") from exc


def _api_json(
    api_host: str,
    method: str,
    path: str,
    access_token: Optional[str] = None,
    body: Optional[Dict[str, Any]] = None,
    retries: int = 2,
    retry_backoff: float = 1.0,
) -> Dict[str, Any]:
    url = api_host.rstrip("/") + path
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    obj = _http_json(
        method=method,
        url=url,
        headers=headers,
        body=body,
        retries=retries,
        retry_backoff=retry_backoff,
    )
    code = obj.get("code", 0)
    if code != 0:
        msg = obj.get("msg", "unknown error")
        log_id = obj.get("error", {}).get("log_id")
        if log_id:
            raise FeishuApiError(f"API {path} failed: code={code}, msg={msg}, log_id={log_id}")
        raise FeishuApiError(f"API {path} failed: code={code}, msg={msg}")
    return obj.get("data", {})


def _parse_folder_token(folder_input: str) -> str:
    token = folder_input.strip()
    if token and "/" not in token and ":" not in token:
        return token
    parsed = urlparse(token)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid --target-folder: {folder_input}")
    parts = [p for p in parsed.path.split("/") if p]
    for idx, part in enumerate(parts):
        if part == "folder" and idx + 1 < len(parts):
            return parts[idx + 1]
    raise ValueError(f"Cannot parse folder token from URL: {folder_input}")


def _multipart_upload(
    api_host: str,
    access_token: str,
    file_path: Path,
    parent_folder_token: str,
    retries: int = 2,
    retry_backoff: float = 1.0,
) -> str:
    url = api_host.rstrip("/") + "/open-apis/drive/v1/files/upload_all"
    boundary = "----CodexBoundary" + uuid.uuid4().hex

    content = file_path.read_bytes()
    mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    fields = {
        "file_name": file_path.name,
        "parent_type": "explorer",
        "parent_node": parent_folder_token,
        "size": str(len(content)),
    }

    parts = []
    for name, value in fields.items():
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
        )
        parts.append(str(value).encode("utf-8"))
        parts.append(b"\r\n")

    parts.append(f"--{boundary}\r\n".encode("utf-8"))
    parts.append(
        f'Content-Disposition: form-data; name="file"; filename="{file_path.name}"\r\n'.encode(
            "utf-8"
        )
    )
    parts.append(f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"))
    parts.append(content)
    parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))

    body = b"".join(parts)
    obj: Dict[str, Any] = {}
    for attempt in range(max(0, retries) + 1):
        req = Request(url=url, data=body, method="POST")
        req.add_header("Authorization", f"Bearer {access_token}")
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        try:
            with urlopen(req, timeout=60) as resp:
                obj = json.loads(resp.read().decode("utf-8"))
            break
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code in RETRYABLE_HTTP_CODES and attempt < retries:
                _sleep_backoff(retry_backoff, attempt)
                continue
            raise FeishuApiError(f"Upload failed HTTP {exc.code}: {detail}") from exc
        except URLError as exc:
            if attempt < retries:
                _sleep_backoff(retry_backoff, attempt)
                continue
            raise FeishuApiError(f"Upload network error: {exc}") from exc

    code = obj.get("code", 0)
    if code != 0:
        log_id = obj.get("error", {}).get("log_id")
        if log_id:
            raise FeishuApiError(
                f"Upload API failed: code={code}, msg={obj.get('msg')}, log_id={log_id}"
            )
        raise FeishuApiError(f"Upload API failed: code={code}, msg={obj.get('msg')}")

    token = obj.get("data", {}).get("file_token")
    if not token:
        raise FeishuApiError("Upload succeeded but file_token missing.")
    return token


def _tenant_token(
    api_host: str,
    app_id: str,
    app_secret: str,
    retries: int = 2,
    retry_backoff: float = 1.0,
) -> str:
    obj = _http_json(
        method="POST",
        url=api_host.rstrip("/") + "/open-apis/auth/v3/tenant_access_token/internal",
        headers={"Content-Type": "application/json; charset=utf-8"},
        body={"app_id": app_id, "app_secret": app_secret},
        retries=retries,
        retry_backoff=retry_backoff,
    )
    code = obj.get("code", 0)
    if code != 0:
        raise FeishuApiError(
            f"Auth failed: code={code}, msg={obj.get('msg', 'unknown error')}"
        )
    token = obj.get("tenant_access_token")
    if not token:
        raise FeishuApiError("Auth succeeded but tenant_access_token missing.")
    return token


def _normalize_auth_mode(value: str) -> str:
    mode = (value or "").strip().lower()
    if mode in {"user", "app"}:
        return mode
    raise FeishuApiError(f"Invalid auth mode: {value}. Allowed: user, app.")


def _get_root_folder(
    api_host: str,
    access_token: str,
    retries: int = 2,
    retry_backoff: float = 1.0,
) -> str:
    data = _api_json(
        api_host=api_host,
        method="GET",
        path="/open-apis/drive/explorer/v2/root_folder/meta",
        access_token=access_token,
        retries=retries,
        retry_backoff=retry_backoff,
    )
    token = data.get("token")
    if not isinstance(token, str) or not token:
        raise FeishuApiError("Cannot resolve root folder token.")
    return token


def _create_import_task(
    api_host: str,
    access_token: str,
    file_token: str,
    file_ext: str,
    target_folder_token: str,
    retries: int = 2,
    retry_backoff: float = 1.0,
) -> str:
    data = _api_json(
        api_host=api_host,
        method="POST",
        path="/open-apis/drive/v1/import_tasks",
        access_token=access_token,
        retries=retries,
        retry_backoff=retry_backoff,
        body={
            "file_extension": file_ext,
            "file_token": file_token,
            "type": "docx",
            "point": {"mount_type": 1, "mount_key": target_folder_token},
        },
    )
    ticket = data.get("ticket")
    if not isinstance(ticket, str) or not ticket:
        raise FeishuApiError("Import task created but ticket is missing.")
    return ticket


def _query_import_task(
    api_host: str,
    access_token: str,
    ticket: str,
    retries: int = 2,
    retry_backoff: float = 1.0,
) -> Dict[str, Any]:
    data = _api_json(
        api_host=api_host,
        method="GET",
        path=f"/open-apis/drive/v1/import_tasks/{ticket}",
        access_token=access_token,
        retries=retries,
        retry_backoff=retry_backoff,
    )
    result = data.get("result")
    if isinstance(result, dict):
        return result
    return {}


def _wait_import_result(
    api_host: str,
    access_token: str,
    ticket: str,
    timeout_sec: int = 120,
    interval_sec: float = 1.5,
    retries: int = 2,
    retry_backoff: float = 1.0,
) -> Dict[str, Any]:
    deadline = time.time() + max(timeout_sec, 5)
    last_result: Dict[str, Any] = {}
    while time.time() < deadline:
        result = _query_import_task(
            api_host=api_host,
            access_token=access_token,
            ticket=ticket,
            retries=retries,
            retry_backoff=retry_backoff,
        )
        last_result = result
        if result.get("token") and result.get("url"):
            return result
        status = result.get("job_status")
        # observed: 0 = success
        if status == 0:
            return result
        # Fail fast only when the API has explicit error text.
        err_text = str(result.get("job_error_msg") or "").strip()
        if err_text and err_text.lower() not in {"success"}:
            raise FeishuApiError(f"Import task failed: job_status={status}, error={err_text}")
        # observed failures are surfaced via non-zero code at API layer; keep polling otherwise.
        time.sleep(interval_sec)
    raise FeishuApiError(f"Timed out waiting for import task result. last_result={last_result}")


def _args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Import local file to Feishu Docs (docx/pdf/txt/md)"
    )
    parser.add_argument(
        "--file",
        required=True,
        help="Absolute/relative local file path (docx/pdf/txt/md)",
    )
    parser.add_argument(
        "--target-folder",
        default=None,
        help="Target folder URL/token. If omitted, imports into your root folder.",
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
        help="Feishu app_id for --auth-mode app. Defaults to FEISHU_APP_ID/LARK_APP_ID",
    )
    parser.add_argument(
        "--app-secret",
        default=os.getenv("FEISHU_APP_SECRET") or os.getenv("LARK_APP_SECRET"),
        help="Feishu app_secret for --auth-mode app. Defaults to FEISHU_APP_SECRET/LARK_APP_SECRET",
    )
    parser.add_argument(
        "--api-host",
        default=os.getenv("FEISHU_OPEN_API_HOST", "https://open.feishu.cn"),
        help="Feishu Open API host",
    )
    parser.add_argument("--timeout", type=int, default=120, help="Import wait timeout seconds")
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.5,
        help="Polling interval seconds when waiting import task result.",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=2,
        help="Max retries for transient network/API errors.",
    )
    parser.add_argument(
        "--retry-backoff",
        type=float,
        default=1.0,
        help="Base seconds for exponential backoff between retries.",
    )
    parser.add_argument(
        "--json-output",
        action="store_true",
        help="Print final result as JSON only (machine-friendly).",
    )
    return parser.parse_args()


def main() -> int:
    args = _args()
    auth_mode = (args.auth_mode or "user").strip().lower()
    file_path = Path(args.file).expanduser().resolve()
    if not file_path.is_file():
        print(f"ERROR: file not found: {file_path}")
        return 2

    ext = file_path.suffix.lower().lstrip(".")
    allowed_exts = {"docx", "pdf", "txt", "md"}
    if ext not in allowed_exts:
        print(f"ERROR: unsupported extension '.{ext}'. Allowed: {', '.join(sorted(allowed_exts))}")
        return 2
    if file_path.stat().st_size <= 0:
        print("ERROR: file is empty.")
        return 2

    try:
        auth_mode = _normalize_auth_mode(auth_mode)
        if auth_mode == "user":
            access_token = (args.user_access_token or "").strip()
            if not access_token:
                print(
                    "ERROR: missing user token. Set FEISHU_USER_ACCESS_TOKEN "
                    "or pass --user-access-token."
                )
                return 2
        else:
            if not args.app_id or not args.app_secret:
                print(
                    "ERROR: missing app credentials. Set FEISHU_APP_ID/FEISHU_APP_SECRET "
                    "or pass --app-id/--app-secret."
                )
                return 2
            access_token = _tenant_token(
                args.api_host,
                args.app_id,
                args.app_secret,
                retries=args.retries,
                retry_backoff=args.retry_backoff,
            )
        target_folder = (
            _parse_folder_token(args.target_folder)
            if args.target_folder
            else _get_root_folder(
                args.api_host,
                access_token,
                retries=args.retries,
                retry_backoff=args.retry_backoff,
            )
        )
        upload_token = _multipart_upload(
            api_host=args.api_host,
            access_token=access_token,
            file_path=file_path,
            parent_folder_token=target_folder,
            retries=args.retries,
            retry_backoff=args.retry_backoff,
        )
        ticket = _create_import_task(
            api_host=args.api_host,
            access_token=access_token,
            file_token=upload_token,
            file_ext=ext,
            target_folder_token=target_folder,
            retries=args.retries,
            retry_backoff=args.retry_backoff,
        )
        result = _wait_import_result(
            api_host=args.api_host,
            access_token=access_token,
            ticket=ticket,
            timeout_sec=args.timeout,
            interval_sec=args.poll_interval,
            retries=args.retries,
            retry_backoff=args.retry_backoff,
        )
    except (ValueError, FeishuApiError) as exc:
        print(f"ERROR: {exc}")
        return 1

    summary = {
        "status": "success",
        "auth_mode": auth_mode,
        "file": str(file_path),
        "target_folder_token": target_folder,
        "upload_file_token": upload_token,
        "import_ticket": ticket,
        "result": result,
    }
    if args.json_output:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    print("Import succeeded.")
    print(f"auth_mode: {auth_mode}")
    print(f"file: {file_path}")
    print(f"target_folder_token: {target_folder}")
    print(f"upload_file_token: {upload_token}")
    print(f"import_ticket: {ticket}")
    print("result:")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

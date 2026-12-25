"""Supabase REST/Storage client (httpx) and Google Drive `drive.file` client for UniShare.

Design invariants:
- Uses `UNISHARE_SUPABASE_URL` + `UNISHARE_SUPABASE_SERVICE_KEY` from environment (never committed).
- Uses least-privilege Google Drive OAuth scope `https://www.googleapis.com/auth/drive.file` only.
- Persists `UniShare_Archive` root & subfolder IDs in `work/unishare/folder_cache.json`.
"""
from __future__ import annotations

import io
import json
import mimetypes
import os
import threading
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

DRIVE_SCOPE = ["https://www.googleapis.com/auth/drive.file"]
DEFAULT_SUPABASE_URL = "https://uwaymlwpeypeyrxjhrhv.supabase.co"
DEFAULT_BUCKET = "unishare-resources"
ROOT_ARCHIVE_FOLDER_NAME = "UniShare_Archive"

_ROOT = Path(__file__).resolve().parent.parent.parent
_CACHE_LOCK = threading.RLock()


def _work_unishare_dir(work_dir: Path | None = None) -> Path:
    if work_dir is not None:
        return Path(work_dir) / "unishare"
    env_work = os.environ.get("JARVIS_WORK_DIR", "").strip()
    base = Path(env_work).expanduser().resolve() if env_work else (_ROOT / "work")
    return base / "unishare"


def get_unishare_config(work_dir: Path | None = None) -> dict[str, Any]:
    """Read UniShare runtime configuration from environment variables."""
    udir = _work_unishare_dir(work_dir)
    supabase_url = os.getenv("UNISHARE_SUPABASE_URL", DEFAULT_SUPABASE_URL).strip().rstrip("/")
    service_key = os.getenv("UNISHARE_SUPABASE_SERVICE_KEY", "").strip()
    bucket = os.getenv("UNISHARE_SUPABASE_BUCKET", DEFAULT_BUCKET).strip() or DEFAULT_BUCKET
    client_secret_path = os.getenv("UNISHARE_DRIVE_CLIENT_SECRET_PATH", "").strip()
    token_path = os.getenv("UNISHARE_DRIVE_TOKEN_PATH", "").strip() or str(udir / "drive_token.json")
    folder_cache_path = str(udir / "folder_cache.json")
    hash_index_path = str(udir / "hash_index.json")
    bulk_plan_path = str(udir / "bulk_plan.json")
    default_backup = str((Path.home() / "Documents" / "UniShare_Backup").resolve())
    backup_dir = os.getenv("UNISHARE_BACKUP_DIR", "").strip() or default_backup
    author_name = os.getenv("UNISHARE_AUTHOR_NAME", "UniShare").strip() or "UniShare"
    return {
        "supabase_url": supabase_url,
        "service_key": service_key,
        "bucket": bucket,
        "client_secret_path": client_secret_path,
        "token_path": token_path,
        "folder_cache_path": folder_cache_path,
        "hash_index_path": hash_index_path,
        "bulk_plan_path": bulk_plan_path,
        "backup_dir": backup_dir,
        "author_name": author_name,
    }


class SupabaseRestClient:
    """Minimal, reliable Supabase PostgREST + Storage client over httpx."""

    def __init__(
        self,
        url: str,
        service_key: str,
        *,
        bucket: str = DEFAULT_BUCKET,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not url or not service_key:
            raise ValueError("UNISHARE_SUPABASE_URL and UNISHARE_SUPABASE_SERVICE_KEY must be configured in .env.")
        self.url = url.rstrip("/")
        self.service_key = service_key
        self.bucket = bucket
        self._external_client = http_client is not None
        self._client = http_client or httpx.Client(timeout=60.0)

    def close(self) -> None:
        if not self._external_client:
            self._client.close()

    def __enter__(self) -> SupabaseRestClient:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h: dict[str, str] = {"apikey": self.service_key}
        # New Supabase `sb_secret_...` keys authenticate via `apikey` only (they are NOT JWTs).
        # Legacy `service_role` JWT keys (`eyJ...`) require `Authorization: Bearer <jwt>` as well.
        if not self.service_key.startswith("sb_secret_"):
            h["Authorization"] = f"Bearer {self.service_key}"
        if extra:
            h.update(extra)
        return h

    def fetch_filieres_map(self) -> dict[str, dict[str, Any]]:
        """Return `{specialization_id: {cycle_id, id, name}}` from `public.filieres`."""
        resp = self._client.get(
            f"{self.url}/rest/v1/filieres",
            params={"select": "id,cycle_id,name"},
            headers=self._headers(),
        )
        resp.raise_for_status()
        rows = resp.json()
        return {str(r["id"]): r for r in rows if isinstance(r, dict) and r.get("id")}

    def fetch_subjects_catalog(self) -> list[dict[str, Any]]:
        """Return all official UniShare modules (including v1.9.0 `shared_group`) from `public.subjects`."""
        resp = self._client.get(
            f"{self.url}/rest/v1/subjects",
            params={"select": "id,name,cycle_id,specialization_id,semester_id,shared_group", "limit": "1000"},
            headers=self._headers(),
        )
        resp.raise_for_status()
        rows = resp.json()
        return [r for r in rows if isinstance(r, dict) and r.get("id")]

    def fetch_active_file_hashes(self) -> dict[str, dict[str, Any]]:
        """Fetch all active (non-rejected) `file_hash` entries directly from Supabase as permanent Source of Truth."""
        out: dict[str, dict[str, Any]] = {}
        offset = 0
        page_size = 1000
        while True:
            resp = self._client.get(
                f"{self.url}/rest/v1/resources",
                params={
                    "select": "id,title,file_name,file_hash,specialization_id,semester_id,subject_id,status",
                    "file_hash": "not.is.null",
                    "status": "neq.rejected",
                    "limit": str(page_size),
                    "offset": str(offset),
                },
                headers=self._headers(),
            )
            resp.raise_for_status()
            rows = resp.json()
            if not isinstance(rows, list) or not rows:
                break
            for r in rows:
                fh = str(r.get("file_hash") or "").strip().lower()
                if fh:
                    out[fh] = {
                        "source": "supabase_db",
                        "resource_id": str(r.get("id") or ""),
                        "title": str(r.get("title") or ""),
                        "file_name": str(r.get("file_name") or ""),
                        "status": str(r.get("status") or ""),
                        "rel_path": f"{r.get('specialization_id', '')}/{r.get('semester_id', '')}/{r.get('subject_id', '')}/{r.get('file_name') or r.get('title') or ''}",
                    }
            if len(rows) < page_size:
                break
            offset += page_size
        return out

    def insert_approved_resource(
        self,
        *,
        title: str,
        category: str,
        specialization_id: str,
        semester_id: str,
        subject_id: str,
        external_url: str,
        file_name: str,
        file_size: int,
        file_hash: str,
        author_name: str = "UniShare",
    ) -> dict[str, Any]:
        """Insert a directly-approved Drive-backed resource row into `public.resources` (respects XOR + file_hash)."""
        import datetime as dt

        payload: dict[str, Any] = {
            "title": title,
            "category": category,
            "specialization_id": specialization_id,
            "semester_id": semester_id,
            "subject_id": subject_id,
            "external_url": external_url,
            "file_path": None,
            "file_name": file_name,
            "file_size": int(file_size),
            "file_hash": file_hash,
            "author_name": author_name,
            "status": "approved",
            "reviewed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        resp = self._client.post(
            f"{self.url}/rest/v1/resources",
            headers=self._headers({
                "Content-Type": "application/json",
                "Prefer": "return=representation",
            }),
            json=payload,
        )
        resp.raise_for_status()
        rows = resp.json()
        return rows[0] if isinstance(rows, list) and rows else payload

    def update_resource_review(self, resource_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        """Apply owner-approved metadata corrections and/or status (`approved` / `rejected`)."""
        import datetime as dt

        allowed_fields = {"title", "category", "specialization_id", "semester_id", "subject_id", "status"}
        payload = {k: v for k, v in updates.items() if k in allowed_fields and v not in (None, "")}
        if not payload:
            raise ValueError("No valid review fields provided to update.")
        if payload.get("status") in {"approved", "rejected"}:
            payload["reviewed_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        resp = self._client.patch(
            f"{self.url}/rest/v1/resources",
            params={"id": f"eq.{resource_id}"},
            headers=self._headers({
                "Content-Type": "application/json",
                "Prefer": "return=representation",
            }),
            json=payload,
        )
        resp.raise_for_status()
        rows = resp.json()
        return rows[0] if isinstance(rows, list) and rows else {"id": resource_id, **payload}

    def fetch_pending_resources(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch rows with `status = 'pending'` ordered oldest-first."""
        resp = self._client.get(
            f"{self.url}/rest/v1/resources",
            params={
                "select": "id,title,category,specialization_id,semester_id,subject_id,file_path,external_url,file_name,file_size,file_hash,status,created_at",
                "status": "eq.pending",
                "order": "created_at.asc",
                "limit": str(max(1, min(int(limit), 200))),
            },
            headers=self._headers(),
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def fetch_approved_staged_resources(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Fetch rows eligible for archiving: approved + file_path NOT NULL + external_url IS NULL."""
        resp = self._client.get(
            f"{self.url}/rest/v1/resources",
            params={
                "select": "id,title,category,specialization_id,semester_id,subject_id,file_path,external_url,file_name,file_size,file_hash,status,created_at",
                "status": "eq.approved",
                "file_path": "not.is.null",
                "external_url": "is.null",
                "order": "created_at.asc",
                "limit": str(max(1, min(int(limit), 500))),
            },
            headers=self._headers(),
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []

    def download_storage_file(self, file_path: str) -> bytes:
        """Download raw bytes from the private Supabase Storage staging bucket."""
        clean_path = str(file_path or "").lstrip("/")
        if not clean_path:
            raise ValueError("Empty storage file_path.")
        encoded = quote(clean_path, safe="/")
        resp = self._client.get(
            f"{self.url}/storage/v1/object/{self.bucket}/{encoded}",
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.content

    def mark_resource_archived(
        self,
        resource_id: str,
        external_url: str,
        *,
        file_hash: str | None = None,
    ) -> dict[str, Any]:
        """Atomically update external_url, backfill file_hash if provided, AND null file_path in ONE PATCH."""
        payload: dict[str, Any] = {"external_url": external_url, "file_path": None}
        if file_hash:
            payload["file_hash"] = file_hash
        resp = self._client.patch(
            f"{self.url}/rest/v1/resources",
            params={"id": f"eq.{resource_id}"},
            headers=self._headers({
                "Content-Type": "application/json",
                "Prefer": "return=representation",
            }),
            json=payload,
        )
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows:
            return rows[0]
        return {"id": resource_id, **payload}

    def delete_storage_file(self, file_path: str) -> bool:
        """Delete the staged temporary object from Supabase Storage AFTER DB update succeeds."""
        clean_path = str(file_path or "").lstrip("/")
        if not clean_path:
            return False
        resp = self._client.request(
            "DELETE",
            f"{self.url}/storage/v1/object/{self.bucket}",
            headers=self._headers({"Content-Type": "application/json"}),
            json={"prefixes": [clean_path]},
        )
        resp.raise_for_status()
        return True


class GoogleDriveArchiveClient:
    """Google Drive uploader constrained strictly to `drive.file` scope with local folder ID cache."""

    def __init__(
        self,
        *,
        client_secret_path: str,
        token_path: str,
        folder_cache_path: str,
        service: Any = None,
    ) -> None:
        self.client_secret_path = Path(client_secret_path) if client_secret_path else None
        self.token_path = Path(token_path)
        self.folder_cache_path = Path(folder_cache_path)
        self._service = service
        self._cache: dict[str, str] = self._load_cache()

    def _load_cache(self) -> dict[str, str]:
        with _CACHE_LOCK:
            if self.folder_cache_path.is_file():
                try:
                    data = json.loads(self.folder_cache_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return {str(k): str(v) for k, v in data.items() if v}
                except (OSError, json.JSONDecodeError):
                    pass
            return {}

    def _save_cache(self) -> None:
        with _CACHE_LOCK:
            self.folder_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.folder_cache_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._cache, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.folder_cache_path)

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service

        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build

        creds: Any = None
        if self.token_path.is_file():
            creds = Credentials.from_authorized_user_file(str(self.token_path), DRIVE_SCOPE)

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not self.client_secret_path or not self.client_secret_path.is_file():
                    raise FileNotFoundError(
                        "UNISHARE_DRIVE_CLIENT_SECRET_PATH is missing or not found. "
                        "Point it to your Google OAuth Desktop client_secret JSON file in .env."
                    )
                flow = InstalledAppFlow.from_client_secrets_file(str(self.client_secret_path), DRIVE_SCOPE)
                creds = flow.run_local_server(port=0)
            self.token_path.parent.mkdir(parents=True, exist_ok=True)
            self.token_path.write_text(creds.to_json(), encoding="utf-8")

        self._service = build("drive", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def _find_or_create_folder(self, name: str, parent_id: str | None = None) -> str:
        svc = self._get_service()
        safe_q = name.replace("'", "\\'")
        q_parts = [
            f"name = '{safe_q}'",
            "mimeType = 'application/vnd.google-apps.folder'",
            "trashed = false",
        ]
        if parent_id:
            q_parts.append(f"'{parent_id}' in parents")
        else:
            q_parts.append("'root' in parents")

        res = svc.files().list(q=" and ".join(q_parts), spaces="drive", fields="files(id, name)", pageSize=5).execute()
        files = res.get("files") or []
        if files:
            return str(files[0]["id"])

        meta: dict[str, Any] = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
        }
        if parent_id:
            meta["parents"] = [parent_id]
        created = svc.files().create(body=meta, fields="id").execute()
        return str(created["id"])

    def ensure_folder_path(self, segments: list[str]) -> str:
        """Ensure `UniShare_Archive/{seg1}/{seg2}/...` exists and return leaf folder ID."""
        full_segments = [ROOT_ARCHIVE_FOLDER_NAME, *[s for s in segments if s]]
        parent_id: str | None = None
        acc: list[str] = []
        for seg in full_segments:
            acc.append(seg)
            cache_key = "/".join(acc)
            cached = self._cache.get(cache_key)
            if cached:
                parent_id = cached
                continue
            folder_id = self._find_or_create_folder(seg, parent_id=parent_id)
            self._cache[cache_key] = folder_id
            self._save_cache()
            parent_id = folder_id
        assert parent_id is not None
        return parent_id

    def upload_public_file(self, *, folder_segments: list[str], file_name: str, data: bytes) -> dict[str, str]:
        """Upload bytes into the organized Drive folder and enable 'Anyone with the link (Reader)'."""
        from googleapiclient.http import MediaIoBaseUpload

        svc = self._get_service()
        folder_id = self.ensure_folder_path(folder_segments)
        mime_type = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime_type, resumable=len(data) > 5 * 1024 * 1024)
        created = (
            svc.files()
            .create(
                body={"name": file_name, "parents": [folder_id]},
                media_body=media,
                fields="id",
            )
            .execute()
        )
        file_id = str(created["id"])
        svc.permissions().create(
            fileId=file_id,
            body={"type": "anyone", "role": "reader"},
            fields="id",
        ).execute()
        view_url = f"https://drive.google.com/file/d/{file_id}/view"
        return {"file_id": file_id, "folder_id": folder_id, "view_url": view_url}

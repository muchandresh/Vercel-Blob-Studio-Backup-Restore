#!/usr/bin/env python3
"""
Vercel Blob & Railway S3 Studio - Standalone Web UI Application
===============================================================
A modern, self-contained web dashboard for Backing up, Restoring,
and Migrating between Vercel Blob Storage and Railway Bucket (S3).
Zero external dependencies (Pure Python 3 standard library).
"""

import argparse
import concurrent.futures
import datetime
import glob
import hashlib
import hmac
import http.server
import json
import mimetypes
import os
import re
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Callable, Dict, List, Optional, Tuple

VERSION = "2.2.0"
PORT = 5000
DEFAULT_HOST = "127.0.0.1"
DEFAULT_CONCURRENCY = 8
VERCEL_BLOB_API_URLS = [
    "https://blob.vercel-storage.com",
    "https://vercel-storage.com",
]

mimetypes.init()


# =============================================================================
# HELPER UTILITIES
# =============================================================================
def format_bytes(size: float) -> str:
    """Format bytes into human-readable string."""
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024.0 or unit == "TB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.2f} B"


def format_seconds(seconds: float) -> str:
    """Format seconds into HH:MM:SS or MM:SS."""
    if seconds < 0 or seconds != seconds:
        return "--:--"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:d}h {m:02d}m {s:02d}s"
    return f"{m:02d}m {s:02d}s"


def sanitize_pathname(pathname: str) -> str:
    """Sanitize pathname to prevent directory traversal attacks."""
    clean = pathname.replace("\\", "/").strip()
    clean = re.sub(r"/\.+/", "/", clean)
    clean = re.sub(r"^\.+/", "", clean)
    clean = clean.lstrip("/")
    return clean if clean else "unnamed_blob"


# =============================================================================
# VERCEL BLOB REST CLIENT
# =============================================================================
class VercelBlobClient:
    """Client for Vercel Blob HTTP REST API (List, Upload, Delete, Test)."""

    def __init__(self, token: str, api_url: Optional[str] = None):
        self.token = token.strip()
        self.api_url = api_url or VERCEL_BLOB_API_URLS[0]

    def test_connection(self) -> Dict[str, Any]:
        """Test authentication and fetch sample blob."""
        headers = {
            "Authorization": f"Bearer {self.token}",
            "User-Agent": f"VercelBlobStudio/{VERSION}",
        }
        for endpoint in [self.api_url] + [u for u in VERCEL_BLOB_API_URLS if u != self.api_url]:
            try:
                r = urllib.request.Request(f"{endpoint}?limit=1", headers=headers)
                with urllib.request.urlopen(r, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    self.api_url = endpoint
                    return {"valid": True, "sample": data.get("blobs", [])[:1]}
            except urllib.error.HTTPError as e:
                if e.code in [401, 403]:
                    return {"valid": False, "error": f"Invalid token or unauthorized (HTTP {e.code})"}
            except Exception as e:
                return {"valid": False, "error": str(e)}
        return {"valid": False, "error": "Unable to reach Vercel Blob API"}

    def list_all_blobs(self, prefix: Optional[str] = None, limit_total: Optional[int] = None) -> List[Dict[str, Any]]:
        """List all blobs with automatic pagination."""
        headers = {
            "Authorization": f"Bearer {self.token}",
            "User-Agent": f"VercelBlobStudio/{VERSION}",
        }
        all_blobs = []
        cursor = ""
        has_more = True
        page_limit = 1000

        while has_more:
            params = {"limit": page_limit}
            if cursor:
                params["cursor"] = cursor
            if prefix:
                params["prefix"] = prefix

            query_str = urllib.parse.urlencode(params)
            response_data = None
            last_err = None

            for endpoint in [self.api_url] + [u for u in VERCEL_BLOB_API_URLS if u != self.api_url]:
                try:
                    req_url = f"{endpoint}?{query_str}"
                    r = urllib.request.Request(req_url, headers=headers)
                    with urllib.request.urlopen(r, timeout=30) as resp:
                        response_data = json.loads(resp.read().decode("utf-8"))
                        self.api_url = endpoint
                        break
                except urllib.error.HTTPError as e:
                    if e.code in [401, 403]:
                        raise PermissionError(f"Authentication failed (HTTP {e.code}). Please verify your token.")
                    last_err = e
                except Exception as e:
                    last_err = e

            if response_data is None:
                raise RuntimeError(f"Failed to communicate with Vercel Blob API: {last_err}")

            blobs = response_data.get("blobs", [])
            for b in blobs:
                all_blobs.append(b)
                if limit_total and len(all_blobs) >= limit_total:
                    return all_blobs

            has_more = response_data.get("hasMore", False)
            cursor = response_data.get("cursor", "")

        return all_blobs

    def list_all_blobs_dict(self, prefix: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """List existing blobs mapped by pathname."""
        blobs = self.list_all_blobs(prefix=prefix)
        return {b.get("pathname"): b for b in blobs if b.get("pathname")}

    def upload_blob(
        self,
        pathname: str,
        content: bytes,
        content_type: Optional[str] = None,
        add_random_suffix: bool = False,
    ) -> Dict[str, Any]:
        """Upload a file via PUT."""
        if not content_type:
            content_type, _ = mimetypes.guess_type(pathname)
            content_type = content_type or "application/octet-stream"

        encoded_pathname = urllib.parse.quote(pathname, safe="/")
        upload_url = f"{self.api_url}/{encoded_pathname}"

        headers = {
            "Authorization": f"Bearer {self.token}",
            "x-api-version": "7",
            "x-content-type": content_type,
            "x-add-random-suffix": "true" if add_random_suffix else "false",
            "Content-Type": content_type,
            "User-Agent": f"VercelBlobStudio/{VERSION}",
        }

        req = urllib.request.Request(upload_url, data=content, headers=headers, method="PUT")

        max_retries = 3
        last_err = None
        for attempt in range(1, max_retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code in [401, 403]:
                    raise PermissionError(f"Authentication failed (HTTP {e.code}) on upload of {pathname}.")
                time.sleep(attempt * 1.5)
            except Exception as e:
                last_err = e
                time.sleep(attempt * 1.5)

        raise RuntimeError(f"Failed to upload {pathname} after {max_retries} attempts: {last_err}")

    def delete_blobs(self, urls: List[str]) -> bool:
        """Batch delete blobs."""
        if not urls:
            return True
        chunk_size = 500
        for i in range(0, len(urls), chunk_size):
            chunk = urls[i : i + chunk_size]
            req = urllib.request.Request(
                f"{self.api_url}/delete",
                data=json.dumps({"urls": chunk}).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                    "x-api-version": "7",
                    "User-Agent": f"VercelBlobStudio/{VERSION}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                pass
        return True


# =============================================================================
# RAILWAY BUCKET (S3-COMPATIBLE) REST CLIENT (AWS SigV4)
# =============================================================================
class S3Client:
    """Zero-dependency S3-compatible client with AWS Signature Version 4."""

    def __init__(
        self,
        endpoint_url: str,
        access_key_id: str,
        secret_access_key: str,
        bucket_name: str,
        region: str = "auto",
        path_style: bool = True,
    ):
        self.endpoint_url = endpoint_url.strip().rstrip("/")
        if not self.endpoint_url.startswith(("http://", "https://")):
            self.endpoint_url = "https://" + self.endpoint_url
        self.access_key_id = access_key_id.strip()
        self.secret_access_key = secret_access_key.strip()
        self.bucket_name = bucket_name.strip()
        self.region = region.strip() or "auto"
        self.path_style = path_style

        parsed = urllib.parse.urlparse(self.endpoint_url)
        self.scheme = parsed.scheme or "https"
        self.host = parsed.netloc

    def _get_path_and_host(self, key: str = "") -> Tuple[str, str]:
        clean_key = key.lstrip("/")
        if self.path_style:
            path = f"/{self.bucket_name}/{clean_key}" if clean_key else f"/{self.bucket_name}"
            host = self.host
        else:
            path = f"/{clean_key}" if clean_key else "/"
            host = f"{self.bucket_name}.{self.host}"
        return path, host

    def _sign_request(
        self,
        method: str,
        key: str = "",
        query_params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        payload: bytes = b"",
    ) -> Tuple[str, Dict[str, str]]:
        path, host = self._get_path_and_host(key)
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        datestamp = now.strftime("%Y%m%d")

        req_headers = {k.lower(): str(v).strip() for k, v in (headers or {}).items()}
        req_headers["host"] = host
        req_headers["x-amz-date"] = amz_date
        payload_hash = hashlib.sha256(payload).hexdigest()
        req_headers["x-amz-content-sha256"] = payload_hash

        canonical_uri = "/" + "/".join(
            urllib.parse.quote(seg, safe="-_.~") for seg in path.lstrip("/").split("/")
        ) if path != "/" else "/"

        canonical_query = ""
        if query_params:
            sorted_params = sorted((str(k), str(v)) for k, v in query_params.items())
            canonical_query = "&".join(
                f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
                for k, v in sorted_params
            )

        sorted_header_keys = sorted(req_headers.keys())
        canonical_headers = "".join(f"{k}:{req_headers[k]}\n" for k in sorted_header_keys)
        signed_headers = ";".join(sorted_header_keys)

        canonical_request = (
            f"{method}\n{canonical_uri}\n{canonical_query}\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
        )

        algorithm = "AWS4-HMAC-SHA256"
        credential_scope = f"{datestamp}/{self.region}/s3/aws4_request"
        string_to_sign = (
            f"{algorithm}\n{amz_date}\n{credential_scope}\n{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
        )

        def sign(k: bytes, msg: str) -> bytes:
            return hmac.new(k, msg.encode("utf-8"), hashlib.sha256).digest()

        k_date = sign(("AWS4" + self.secret_access_key).encode("utf-8"), datestamp)
        k_region = sign(k_date, self.region)
        k_service = sign(k_region, "s3")
        k_signing = sign(k_service, "aws4_request")
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        req_headers["Authorization"] = (
            f"{algorithm} Credential={self.access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

        full_url = f"{self.scheme}://{host}{canonical_uri}"
        if canonical_query:
            full_url += f"?{canonical_query}"

        return full_url, req_headers

    def test_connection(self) -> Dict[str, Any]:
        """Test bucket access and credentials by issuing ListObjectsV2 (max-keys=1)."""
        try:
            url, headers = self._sign_request("GET", query_params={"list-type": "2", "max-keys": "1"})
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as resp:
                xml_data = resp.read().decode("utf-8")
                root = ET.fromstring(xml_data)
                bucket_name = self.bucket_name
                for child in root:
                    if child.tag.split("}")[-1] == "Name" and child.text:
                        bucket_name = child.text
                return {"valid": True, "bucket": bucket_name}
        except urllib.error.HTTPError as e:
            if e.code in [401, 403]:
                return {"valid": False, "error": f"Authentication failed (HTTP {e.code}). Invalid Access/Secret key."}
            elif e.code == 404:
                return {"valid": False, "error": f"Bucket '{self.bucket_name}' not found (HTTP 404)."}
            return {"valid": False, "error": f"S3 HTTP error {e.code}: {e.reason}"}
        except Exception as e:
            return {"valid": False, "error": str(e)}

    def list_all_objects(self, prefix: Optional[str] = None, limit_total: Optional[int] = None) -> List[Dict[str, Any]]:
        """List all objects in the bucket with pagination."""
        all_items = []
        continuation_token = None
        has_more = True

        while has_more:
            query_params: Dict[str, Any] = {"list-type": "2", "max-keys": "1000"}
            if prefix:
                query_params["prefix"] = prefix
            if continuation_token:
                query_params["continuation-token"] = continuation_token

            url, headers = self._sign_request("GET", query_params=query_params)
            req = urllib.request.Request(url, headers=headers)

            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    xml_data = resp.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                if e.code in [401, 403]:
                    raise PermissionError(f"Authentication failed on S3 bucket: HTTP {e.code}")
                raise RuntimeError(f"Failed to list S3 objects (HTTP {e.code}): {e.reason}")
            except Exception as e:
                raise RuntimeError(f"Error communicating with S3: {e}")

            root = ET.fromstring(xml_data)
            is_truncated = False
            next_token = None

            for child in root:
                tag = child.tag.split("}")[-1]
                if tag == "Contents":
                    item: Dict[str, Any] = {}
                    for prop in child:
                        p_tag = prop.tag.split("}")[-1]
                        if p_tag == "Key":
                            item["pathname"] = prop.text or ""
                        elif p_tag == "Size":
                            item["size"] = int(prop.text) if prop.text else 0
                        elif p_tag == "LastModified":
                            item["uploadedAt"] = prop.text or ""
                        elif p_tag == "ETag":
                            item["etag"] = prop.text.strip('"') if prop.text else ""

                    if item.get("pathname"):
                        item["contentType"] = mimetypes.guess_type(item["pathname"])[0] or "application/octet-stream"
                        all_items.append(item)
                        if limit_total and len(all_items) >= limit_total:
                            return all_items

                elif tag == "IsTruncated":
                    is_truncated = (child.text.lower() == "true") if child.text else False
                elif tag == "NextContinuationToken":
                    next_token = child.text

            has_more = is_truncated and bool(next_token)
            continuation_token = next_token

        return all_items

    def list_all_objects_dict(self, prefix: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """List existing objects mapped by pathname/key."""
        items = self.list_all_objects(prefix=prefix)
        return {item.get("pathname"): item for item in items if item.get("pathname")}

    def get_object_bytes(self, key: str) -> bytes:
        """Download complete object bytes from S3."""
        url, headers = self._sign_request("GET", key=key)
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()

    def get_object_request(self, key: str) -> urllib.request.Request:
        """Get signed urllib Request for streaming object download."""
        url, headers = self._sign_request("GET", key=key)
        return urllib.request.Request(url, headers=headers)

    def upload_object(
        self,
        key: str,
        content: bytes,
        content_type: Optional[str] = None,
    ) -> bool:
        """Upload object via PUT with automatic MIME detection."""
        if not content_type:
            content_type, _ = mimetypes.guess_type(key)
            content_type = content_type or "application/octet-stream"

        headers = {"Content-Type": content_type}
        url, signed_headers = self._sign_request("PUT", key=key, headers=headers, payload=content)
        req = urllib.request.Request(url, data=content, headers=signed_headers, method="PUT")

        max_retries = 3
        last_err = None
        for attempt in range(1, max_retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return True
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code in [401, 403]:
                    raise PermissionError(f"Authentication failed (HTTP {e.code}) on upload of {key}.")
                time.sleep(attempt * 1.5)
            except Exception as e:
                last_err = e
                time.sleep(attempt * 1.5)

        raise RuntimeError(f"Failed to upload {key} to S3 after {max_retries} attempts: {last_err}")

    def delete_objects(self, keys: List[str]) -> bool:
        """Delete objects in batches or individually."""
        if not keys:
            return True

        chunk_size = 500
        for i in range(0, len(keys), chunk_size):
            chunk = keys[i : i + chunk_size]
            xml_lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<Delete><Quiet>true</Quiet>']
            for k in chunk:
                escaped_k = k.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                xml_lines.append(f"<Object><Key>{escaped_k}</Key></Object>")
            xml_lines.append("</Delete>")
            payload = "\n".join(xml_lines).encode("utf-8")

            url, signed_headers = self._sign_request(
                "POST",
                query_params={"delete": ""},
                headers={"Content-Type": "application/xml"},
                payload=payload,
            )
            req = urllib.request.Request(url, data=payload, headers=signed_headers, method="POST")

            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    continue
            except Exception:
                for k in chunk:
                    del_url, del_headers = self._sign_request("DELETE", key=k)
                    del_req = urllib.request.Request(del_url, headers=del_headers, method="DELETE")
                    try:
                        with urllib.request.urlopen(del_req, timeout=15):
                            pass
                    except Exception:
                        pass
        return True


# =============================================================================
# PROGRESS TRACKING
# =============================================================================
class ProcessTracker:
    """Thread-safe progress tracking and live stats broadcaster."""

    def __init__(
        self,
        total_files: int,
        total_bytes: int,
        callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.total_files = total_files
        self.total_bytes = total_bytes
        self.callback = callback
        self.completed_files = 0
        self.completed_bytes = 0
        self.skipped_files = 0
        self.transferred_files = 0
        self.failed_files = 0
        self.start_time = time.time()
        self.lock = threading.Lock()
        self.last_update_time = 0.0
        self.current_file = ""

    def update(self, bytes_transferred: int, skipped: bool = False, failed: bool = False, filename: str = ""):
        with self.lock:
            if filename:
                self.current_file = filename
            if skipped:
                self.skipped_files += 1
                self.completed_files += 1
                self.completed_bytes += bytes_transferred
            elif failed:
                self.failed_files += 1
            else:
                self.transferred_files += 1
                self.completed_files += 1
                self.completed_bytes += bytes_transferred
            self._render()

    def update_bytes_stream(self, delta_bytes: int, filename: str = ""):
        with self.lock:
            if filename:
                self.current_file = filename
            self.completed_bytes += delta_bytes
            now = time.time()
            if now - self.last_update_time >= 0.1:
                self._render()
                self.last_update_time = now

    def _render(self):
        now = time.time()
        elapsed = max(0.001, now - self.start_time)
        speed = self.completed_bytes / elapsed

        if self.total_bytes > 0:
            pct_bytes = min(100.0, (self.completed_bytes / self.total_bytes) * 100.0)
            remaining_bytes = max(0, self.total_bytes - self.completed_bytes)
            eta_sec = remaining_bytes / speed if speed > 0 else 0
            eta_str = format_seconds(eta_sec)
        else:
            pct_bytes = (self.completed_files / self.total_files * 100.0) if self.total_files else 0.0
            eta_sec = 0
            eta_str = "--:--"

        if self.callback:
            try:
                self.callback({
                    "total_files": self.total_files,
                    "completed_files": self.completed_files,
                    "skipped_files": self.skipped_files,
                    "transferred_files": self.transferred_files,
                    "failed_files": self.failed_files,
                    "total_bytes": self.total_bytes,
                    "completed_bytes": self.completed_bytes,
                    "percentage": round(pct_bytes, 1),
                    "speed_bytes_sec": round(speed, 1),
                    "speed_formatted": f"{format_bytes(speed)}/s",
                    "eta_seconds": round(eta_sec, 1),
                    "eta_formatted": eta_str,
                    "elapsed_seconds": round(elapsed, 1),
                    "current_file": self.current_file,
                })
            except Exception:
                pass


# =============================================================================
# BACKUP CORE ENGINE
# =============================================================================
def download_item_to_file(
    item: Dict[str, Any],
    base_dir: str,
    provider: str,
    s3_client: Optional[S3Client],
    skip_mode: str,
    progress: ProcessTracker,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[bool, Optional[str]]:
    if cancel_event and cancel_event.is_set():
        return False, "Cancelled"

    pathname = sanitize_pathname(item.get("pathname", "blob"))
    dest_path = os.path.join(base_dir, pathname)
    expected_size = item.get("size", 0)

    if os.path.isfile(dest_path):
        if skip_mode == "always_skip":
            progress.update(expected_size, skipped=True, filename=pathname)
            return True, None
        elif skip_mode == "smart" and os.path.getsize(dest_path) == expected_size:
            progress.update(expected_size, skipped=True, filename=pathname)
            return True, None

    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    temp_path = dest_path + ".tmp." + str(threading.get_ident())

    max_retries = 3
    for attempt in range(1, max_retries + 1):
        if cancel_event and cancel_event.is_set():
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
            return False, "Cancelled"

        try:
            if provider == "s3" and s3_client:
                req = s3_client.get_object_request(item.get("pathname", ""))
            else:
                req = urllib.request.Request(item["url"], headers={"User-Agent": f"VercelBlobStudio/{VERSION}"})

            with urllib.request.urlopen(req, timeout=60) as resp, open(temp_path, "wb") as f:
                while True:
                    if cancel_event and cancel_event.is_set():
                        raise InterruptedError("Cancelled")
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    progress.update_bytes_stream(len(chunk), filename=pathname)

            if os.path.exists(dest_path):
                os.remove(dest_path)
            os.rename(temp_path, dest_path)

            progress.update(0, filename=pathname)
            return True, None
        except InterruptedError:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
            return False, "Cancelled"
        except Exception as e:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
            if attempt == max_retries:
                progress.update(0, failed=True, filename=pathname)
                return False, f"Failed to download {pathname}: {e}"
            time.sleep(attempt * 1.5)

    return False, f"Failed to download {pathname}"


def download_item_to_zip(
    item: Dict[str, Any],
    zip_archive: zipfile.ZipFile,
    zip_lock: threading.Lock,
    provider: str,
    s3_client: Optional[S3Client],
    progress: ProcessTracker,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[bool, Optional[str]]:
    if cancel_event and cancel_event.is_set():
        return False, "Cancelled"

    pathname = sanitize_pathname(item.get("pathname", "blob"))
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        if cancel_event and cancel_event.is_set():
            return False, "Cancelled"

        try:
            if provider == "s3" and s3_client:
                req = s3_client.get_object_request(item.get("pathname", ""))
            else:
                req = urllib.request.Request(item["url"], headers={"User-Agent": f"VercelBlobStudio/{VERSION}"})

            data_chunks = []
            with urllib.request.urlopen(req, timeout=60) as resp:
                while True:
                    if cancel_event and cancel_event.is_set():
                        raise InterruptedError("Cancelled")
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    data_chunks.append(chunk)
                    progress.update_bytes_stream(len(chunk), filename=pathname)

            full_data = b"".join(data_chunks)

            zinfo = zipfile.ZipInfo(filename=pathname)
            uploaded_at = item.get("uploadedAt")
            if uploaded_at:
                try:
                    dt = datetime.datetime.fromisoformat(uploaded_at.replace("Z", "+00:00"))
                    zinfo.date_time = (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
                except Exception:
                    zinfo.date_time = time.localtime(time.time())[:6]
            else:
                zinfo.date_time = time.localtime(time.time())[:6]

            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zinfo.external_attr = 0o644 << 16

            with zip_lock:
                zip_archive.writestr(zinfo, full_data)

            progress.update(0, filename=pathname)
            return True, None
        except InterruptedError:
            return False, "Cancelled"
        except Exception as e:
            if attempt == max_retries:
                progress.update(0, failed=True, filename=pathname)
                return False, f"Failed to download {pathname} for ZIP: {e}"
            time.sleep(attempt * 1.5)

    return False, f"Failed to download {pathname}"


def create_zip_from_folder(folder_path: str, zip_path: str):
    os.makedirs(os.path.dirname(os.path.abspath(zip_path)), exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(folder_path):
            for file in files:
                abs_path = os.path.join(root, file)
                rel_path = os.path.relpath(abs_path, folder_path)
                zf.write(abs_path, rel_path)


def perform_backup(
    provider: str = "vercel",
    token: Optional[str] = None,
    s3_config: Optional[Dict[str, Any]] = None,
    mode: str = "zip",
    output_dir: Optional[str] = None,
    output_zip: Optional[str] = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    prefix: Optional[str] = None,
    limit: Optional[int] = None,
    skip_mode: str = "smart",
    dry_run: bool = False,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    log_callback: Optional[Callable[[str, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    base_backups_dir = os.path.abspath("./backups")

    def emit_log(msg: str, level: str = "info"):
        if log_callback:
            try:
                log_callback(msg, level)
            except Exception:
                pass

    prefix_name = "railway_s3" if provider == "s3" else "vercel_blob"
    if mode in ["files", "both"]:
        if not output_dir:
            output_dir = os.path.join(base_backups_dir, f"{prefix_name}_files_{timestamp}")
        output_dir = os.path.abspath(output_dir)

    if mode in ["zip", "both"]:
        if not output_zip:
            output_zip = os.path.join(base_backups_dir, f"{prefix_name}_backup_{timestamp}.zip")
        output_zip = os.path.abspath(output_zip)

    provider_label = "Railway Bucket (S3)" if provider == "s3" else "Vercel Blob"
    emit_log(f"Starting {provider_label} Backup in mode: {mode.upper()}")
    if mode in ["files", "both"]:
        emit_log(f"📁 Target Folder: {output_dir}")
    if mode in ["zip", "both"]:
        emit_log(f"🗜️ Target ZIP: {output_zip}")
    emit_log(f"⚡ Concurrency: {concurrency} workers")
    if prefix:
        emit_log(f"🔍 Prefix Filter: '{prefix}'")
    emit_log(f"🔄 Sync Strategy: {skip_mode.upper()}")

    s3_client = None
    if provider == "s3":
        if not s3_config:
            return {"success": False, "error": "S3 configuration is missing"}
        emit_log(f"Connecting to Railway S3 bucket '{s3_config.get('bucket_name')}' ({s3_config.get('endpoint_url')})...")
        s3_client = S3Client(
            endpoint_url=s3_config.get("endpoint_url", ""),
            access_key_id=s3_config.get("access_key_id", ""),
            secret_access_key=s3_config.get("secret_access_key", ""),
            bucket_name=s3_config.get("bucket_name", ""),
            region=s3_config.get("region", "auto"),
        )
        try:
            blobs = s3_client.list_all_objects(prefix=prefix, limit_total=limit)
        except Exception as e:
            emit_log(f"❌ Error listing S3 objects: {e}", "error")
            return {"success": False, "error": str(e)}
    else:
        if not token:
            return {"success": False, "error": "Vercel Blob token is missing"}
        emit_log("Connecting to Vercel Blob API & fetching blob catalog...")
        client = VercelBlobClient(token)
        try:
            blobs = client.list_all_blobs(prefix=prefix, limit_total=limit)
        except Exception as e:
            emit_log(f"❌ Error listing Vercel blobs: {e}", "error")
            return {"success": False, "error": str(e)}

    total_files = len(blobs)
    total_bytes = sum(b.get("size", 0) for b in blobs)
    emit_log(f"✅ Found {total_files:,} files in {provider_label} (Total: {format_bytes(total_bytes)}).")

    if total_files == 0:
        emit_log("ℹ️ No files found to backup.")
        return {"success": True, "total_files": 0, "total_bytes": 0}

    if dry_run:
        emit_log("🔎 [DRY RUN] Catalog preview:")
        for idx, b in enumerate(blobs[:10], 1):
            emit_log(f"  {idx:2d}. {b.get('pathname')} ({format_bytes(b.get('size', 0))}) - {b.get('contentType')}")
        if total_files > 10:
            emit_log(f"  ... and {total_files - 10} more files.")
        return {"success": True, "dry_run": True, "total_files": total_files, "total_bytes": total_bytes}

    manifest_data = {
        "provider": provider,
        "backup_date": datetime.datetime.now().isoformat(),
        "total_files": total_files,
        "total_bytes": total_bytes,
        "mode": mode,
        "blobs": blobs,
    }

    start_time = time.time()
    errors = []
    emit_log("🚀 Starting parallel download...")

    progress = ProcessTracker(total_files=total_files, total_bytes=total_bytes, callback=progress_callback)

    if mode == "files":
        os.makedirs(output_dir, exist_ok=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = {
                executor.submit(
                    download_item_to_file, b, output_dir, provider, s3_client, skip_mode, progress, cancel_event
                ): b
                for b in blobs
            }
            for future in concurrent.futures.as_completed(futures):
                if cancel_event and cancel_event.is_set():
                    break
                success, err = future.result()
                if not success and err:
                    errors.append(err)
                    emit_log(f"⚠️ {err}", "warning")

        if not cancel_event or not cancel_event.is_set():
            manifest_path = os.path.join(output_dir, "manifest.json")
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest_data, f, indent=2)

    elif mode == "zip":
        os.makedirs(os.path.dirname(output_zip), exist_ok=True)
        zip_lock = threading.Lock()
        with zipfile.ZipFile(output_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
                futures = {
                    executor.submit(
                        download_item_to_zip, b, zf, zip_lock, provider, s3_client, progress, cancel_event
                    ): b
                    for b in blobs
                }
                for future in concurrent.futures.as_completed(futures):
                    if cancel_event and cancel_event.is_set():
                        break
                    success, err = future.result()
                    if not success and err:
                        errors.append(err)
                        emit_log(f"⚠️ {err}", "warning")

            if not cancel_event or not cancel_event.is_set():
                zf.writestr("manifest.json", json.dumps(manifest_data, indent=2))

    elif mode == "both":
        os.makedirs(output_dir, exist_ok=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = {
                executor.submit(
                    download_item_to_file, b, output_dir, provider, s3_client, skip_mode, progress, cancel_event
                ): b
                for b in blobs
            }
            for future in concurrent.futures.as_completed(futures):
                if cancel_event and cancel_event.is_set():
                    break
                success, err = future.result()
                if not success and err:
                    errors.append(err)
                    emit_log(f"⚠️ {err}", "warning")

        if not cancel_event or not cancel_event.is_set():
            manifest_path = os.path.join(output_dir, "manifest.json")
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest_data, f, indent=2)
            emit_log(f"🗜️ Archiving folder into ZIP: {output_zip}...")
            create_zip_from_folder(output_dir, output_zip)

    elapsed = max(0.1, time.time() - start_time)

    if cancel_event and cancel_event.is_set():
        emit_log("🛑 Backup cancelled by user.", "warning")
        return {"success": False, "cancelled": True, "error": "Operation cancelled."}

    if errors:
        emit_log(f"⚠️ Completed with {len(errors)} error(s) in {format_seconds(elapsed)}", "warning")
    else:
        emit_log(f"🎉 Backup successfully completed in {format_seconds(elapsed)}!", "success")

    emit_log(f"📊 Processed: {progress.completed_files}/{total_files} files ({format_bytes(progress.completed_bytes)})")
    if progress.skipped_files > 0:
        emit_log(f"⏩ Skipped: {progress.skipped_files} up-to-date files")
    if progress.transferred_files > 0:
        emit_log(f"📥 Downloaded: {progress.transferred_files} new/updated files")

    return {
        "success": len(errors) == 0,
        "total_files": total_files,
        "completed_files": progress.completed_files,
        "transferred_files": progress.transferred_files,
        "skipped_files": progress.skipped_files,
        "errors": errors,
        "elapsed_seconds": elapsed,
        "output_dir": output_dir if mode in ["files", "both"] else None,
        "output_zip": output_zip if mode in ["zip", "both"] else None,
    }


# =============================================================================
# RESTORE CORE ENGINE
# =============================================================================
class BackupItem:
    def __init__(
        self,
        pathname: str,
        size: int,
        content_type: Optional[str] = None,
        zip_path: Optional[str] = None,
        file_path: Optional[str] = None,
    ):
        self.pathname = pathname
        self.size = size
        self.content_type = content_type or mimetypes.guess_type(pathname)[0] or "application/octet-stream"
        self.zip_path = zip_path
        self.file_path = file_path

    def read_bytes(self) -> bytes:
        if self.zip_path:
            with zipfile.ZipFile(self.zip_path, "r") as zf:
                return zf.read(self.pathname)
        elif self.file_path:
            with open(self.file_path, "rb") as f:
                return f.read()
        return b""


def list_available_backups() -> List[Dict[str, Any]]:
    search_patterns = ["./backups/*.zip", "./backups/*_files_*", "./*.zip"]
    results = []
    seen = set()
    for pattern in search_patterns:
        for p in glob.glob(pattern):
            abs_p = os.path.abspath(p)
            if abs_p in seen:
                continue
            seen.add(abs_p)
            is_zip = os.path.isfile(p) and (p.endswith(".zip") or zipfile.is_zipfile(p))
            is_dir = os.path.isdir(p)
            if not is_zip and not is_dir:
                continue

            stat = os.stat(p)
            file_count = 0
            total_bytes = stat.st_size if is_zip else 0

            if is_zip:
                try:
                    with zipfile.ZipFile(p, "r") as zf:
                        file_count = len([i for i in zf.infolist() if not i.is_dir() and i.filename != "manifest.json"])
                except Exception:
                    file_count = 0
            elif is_dir:
                for root, _, files in os.walk(p):
                    for f in files:
                        if f != "manifest.json":
                            file_count += 1
                            total_bytes += os.path.getsize(os.path.join(root, f))

            results.append({
                "path": abs_p,
                "relative_path": os.path.relpath(abs_p, os.getcwd()),
                "filename": os.path.basename(abs_p),
                "type": "zip" if is_zip else "folder",
                "size_bytes": total_bytes,
                "size_formatted": format_bytes(total_bytes),
                "file_count": file_count,
                "modified_time": datetime.datetime.fromtimestamp(stat.st_mtime).isoformat(),
            })

    results.sort(key=lambda x: x["modified_time"], reverse=True)
    return results


def load_backup_source(source_path: str, filter_prefix: Optional[str] = None) -> Tuple[List[BackupItem], Optional[Dict[str, Any]]]:
    items = []
    manifest = None
    if not os.path.exists(source_path):
        raise FileNotFoundError(f"Backup source not found: {source_path}")

    if os.path.isfile(source_path) and (source_path.endswith(".zip") or zipfile.is_zipfile(source_path)):
        with zipfile.ZipFile(source_path, "r") as zf:
            manifest_map = {}
            if "manifest.json" in zf.namelist():
                try:
                    manifest_data = zf.read("manifest.json").decode("utf-8")
                    manifest = json.loads(manifest_data)
                    for b in manifest.get("blobs", []):
                        manifest_map[b.get("pathname")] = b
                except Exception:
                    pass

            for info in zf.infolist():
                if info.is_dir() or info.filename == "manifest.json" or info.filename.startswith("__MACOSX"):
                    continue
                if filter_prefix and not info.filename.startswith(filter_prefix):
                    continue

                meta = manifest_map.get(info.filename, {})
                content_type = meta.get("contentType") or mimetypes.guess_type(info.filename)[0]

                items.append(
                    BackupItem(
                        pathname=info.filename,
                        size=info.file_size,
                        content_type=content_type,
                        zip_path=source_path,
                    )
                )

    elif os.path.isdir(source_path):
        manifest_path = os.path.join(source_path, "manifest.json")
        manifest_map = {}
        if os.path.isfile(manifest_path):
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                    for b in manifest.get("blobs", []):
                        manifest_map[b.get("pathname")] = b
            except Exception:
                pass

        for root, _, files in os.walk(source_path):
            for file in files:
                if file in ["manifest.json", ".DS_Store", "Thumbs.db"]:
                    continue
                abs_path = os.path.join(root, file)
                rel_path = os.path.relpath(abs_path, source_path).replace("\\", "/")
                if filter_prefix and not rel_path.startswith(filter_prefix):
                    continue

                meta = manifest_map.get(rel_path, {})
                content_type = meta.get("contentType") or mimetypes.guess_type(rel_path)[0]
                size = os.path.getsize(abs_path)

                items.append(
                    BackupItem(
                        pathname=rel_path,
                        size=size,
                        content_type=content_type,
                        file_path=abs_path,
                    )
                )
    else:
        raise ValueError(f"Unsupported backup source type: {source_path}")

    return items, manifest


def upload_single_item(
    item: BackupItem,
    dest_provider: str,
    vercel_client: Optional[VercelBlobClient],
    s3_client: Optional[S3Client],
    target_prefix: Optional[str],
    add_random_suffix: bool,
    progress: ProcessTracker,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[bool, Optional[str]]:
    if cancel_event and cancel_event.is_set():
        return False, "Cancelled"

    dest_pathname = f"{target_prefix.rstrip('/')}/{item.pathname}" if target_prefix else item.pathname

    try:
        content = item.read_bytes()
        if cancel_event and cancel_event.is_set():
            return False, "Cancelled"

        if dest_provider == "s3" and s3_client:
            s3_client.upload_object(
                key=dest_pathname,
                content=content,
                content_type=item.content_type,
            )
        elif vercel_client:
            vercel_client.upload_blob(
                pathname=dest_pathname,
                content=content,
                content_type=item.content_type,
                add_random_suffix=add_random_suffix,
            )
        progress.update(len(content), filename=dest_pathname)
        return True, None
    except Exception as e:
        progress.update(0, failed=True, filename=dest_pathname)
        return False, f"Error restoring {dest_pathname}: {e}"


def perform_restore(
    dest_provider: str = "vercel",
    token: Optional[str] = None,
    s3_config: Optional[Dict[str, Any]] = None,
    source: str = "",
    concurrency: int = DEFAULT_CONCURRENCY,
    target_prefix: Optional[str] = None,
    filter_prefix: Optional[str] = None,
    skip_mode: str = "smart",
    add_random_suffix: bool = False,
    clean_target: bool = False,
    limit: Optional[int] = None,
    dry_run: bool = False,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    log_callback: Optional[Callable[[str, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    abs_source = os.path.abspath(source)
    source_type = "ZIP Archive" if (os.path.isfile(abs_source) and zipfile.is_zipfile(abs_source)) else "Folder"

    def emit_log(msg: str, level: str = "info"):
        if log_callback:
            try:
                log_callback(msg, level)
            except Exception:
                pass

    provider_label = "Railway Bucket (S3)" if dest_provider == "s3" else "Vercel Blob"
    emit_log(f"Starting Restore from: {abs_source} ({source_type}) ➔ {provider_label}")
    emit_log(f"⚡ Concurrency: {concurrency} workers")
    if target_prefix:
        emit_log(f"🎯 Target Prefix: '{target_prefix}'")
    if filter_prefix:
        emit_log(f"🔍 Source Filter: '{filter_prefix}'")
    emit_log(f"🔄 Sync Strategy: {skip_mode.upper()}")
    if dest_provider == "vercel":
        emit_log(f"🏷️ Random Suffix: {'Enabled' if add_random_suffix else 'Disabled (exact paths)'}")

    emit_log("🔍 Scanning backup source & inspecting contents...")
    try:
        items, manifest = load_backup_source(abs_source, filter_prefix=filter_prefix)
    except Exception as e:
        emit_log(f"❌ Error loading backup: {e}", "error")
        return {"success": False, "error": str(e)}

    if limit and limit > 0:
        items = items[:limit]

    total_files = len(items)
    total_bytes = sum(item.size for item in items)
    emit_log(f"✅ Found {total_files:,} files to restore (Total: {format_bytes(total_bytes)}).")
    if manifest:
        emit_log(f"ℹ️ Backup Manifest Date: {manifest.get('backup_date', 'unknown')} (Origin: {manifest.get('provider', 'vercel')})")

    if total_files == 0:
        emit_log("ℹ️ No matching files found to restore.")
        return {"success": True, "total_files": 0, "total_bytes": 0}

    vercel_client = None
    s3_client = None

    if dest_provider == "s3":
        if not s3_config:
            return {"success": False, "error": "S3 configuration is required"}
        s3_client = S3Client(
            endpoint_url=s3_config.get("endpoint_url", ""),
            access_key_id=s3_config.get("access_key_id", ""),
            secret_access_key=s3_config.get("secret_access_key", ""),
            bucket_name=s3_config.get("bucket_name", ""),
            region=s3_config.get("region", "auto"),
        )
    else:
        if not token:
            return {"success": False, "error": "Vercel Blob token is required"}
        vercel_client = VercelBlobClient(token)

    if clean_target:
        emit_log(f"🧹 Fetching existing items in destination {provider_label} to clean...")
        if dest_provider == "s3" and s3_client:
            existing = s3_client.list_all_objects()
            if existing:
                keys = [b["pathname"] for b in existing if b.get("pathname")]
                emit_log(f"⚠️ Deleting {len(keys)} existing object(s) from S3...", "warning")
                s3_client.delete_objects(keys)
                emit_log("✅ S3 Bucket cleaned.")
        elif vercel_client:
            existing_blobs = vercel_client.list_all_blobs()
            if existing_blobs:
                urls_to_delete = [b["url"] for b in existing_blobs if "url" in b]
                emit_log(f"⚠️ Deleting {len(urls_to_delete)} existing blob(s)...", "warning")
                vercel_client.delete_blobs(urls_to_delete)
                emit_log("✅ Vercel Store cleaned.")

    to_upload = []
    skipped_items = []
    updated_items = []
    new_items = []

    if skip_mode != "overwrite" and not clean_target:
        emit_log(f"🔍 Checking existing {provider_label} catalog for incremental sync...")
        existing_map = {}
        if dest_provider == "s3" and s3_client:
            existing_map = s3_client.list_all_objects_dict()
        elif vercel_client:
            existing_map = vercel_client.list_all_blobs_dict()

        for item in items:
            dest = f"{target_prefix.rstrip('/')}/{item.pathname}" if target_prefix else item.pathname
            if dest in existing_map:
                dest_size = existing_map[dest].get("size")
                if skip_mode == "smart":
                    if dest_size == item.size:
                        skipped_items.append(item)
                    else:
                        updated_items.append(item)
                        to_upload.append(item)
                elif skip_mode == "always_skip":
                    skipped_items.append(item)
            else:
                new_items.append(item)
                to_upload.append(item)

        if skipped_items:
            emit_log(f"⏩ Found {len(skipped_items):,} up-to-date files in destination (skipping).")
        if updated_items:
            emit_log(f"🔄 Found {len(updated_items):,} modified files to update.")
        if new_items:
            emit_log(f"✨ Found {len(new_items):,} new files to upload.")
    else:
        to_upload = items
        new_items = items

    skipped_count = len(skipped_items)
    skipped_bytes = sum(i.size for i in skipped_items)

    if dry_run:
        emit_log("🔎 [DRY RUN] Restore Plan Summary:")
        emit_log(f"  • Total files in backup   : {total_files:,}")
        emit_log(f"  • Files to be uploaded    : {len(to_upload):,} ({format_bytes(sum(i.size for i in to_upload))})")
        emit_log(f"  • Up-to-date (skipped)    : {skipped_count:,} ({format_bytes(skipped_bytes)})")
        for idx, item in enumerate(to_upload[:10], 1):
            dest = f"{target_prefix.rstrip('/')}/{item.pathname}" if target_prefix else item.pathname
            tag = "UPDATE" if item in updated_items else "NEW"
            emit_log(f"  {idx:2d}. [{tag}] {dest} ({format_bytes(item.size)})")
        if len(to_upload) > 10:
            emit_log(f"  ... and {len(to_upload) - 10} more files to upload.")
        return {
            "success": True,
            "dry_run": True,
            "total_files": total_files,
            "to_upload": len(to_upload),
            "skipped_files": skipped_count,
        }

    emit_log(f"🚀 Restoring {len(to_upload)} files to {provider_label} ({format_bytes(sum(i.size for i in to_upload))})...")
    start_time = time.time()
    progress = ProcessTracker(total_files=total_files, total_bytes=total_bytes, callback=progress_callback)

    if skipped_count > 0:
        for _ in range(skipped_count):
            progress.update(0, skipped=True)
        progress.update_bytes_stream(skipped_bytes)

    errors = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = {
            executor.submit(
                upload_single_item,
                item,
                dest_provider,
                vercel_client,
                s3_client,
                target_prefix,
                add_random_suffix,
                progress,
                cancel_event,
            ): item
            for item in to_upload
        }
        for future in concurrent.futures.as_completed(futures):
            if cancel_event and cancel_event.is_set():
                break
            success, err = future.result()
            if not success and err:
                errors.append(err)
                emit_log(f"⚠️ {err}", "warning")

    elapsed = max(0.1, time.time() - start_time)
    uploaded_bytes = sum(item.size for item in to_upload)

    if cancel_event and cancel_event.is_set():
        emit_log("🛑 Restore cancelled by user.", "warning")
        return {"success": False, "cancelled": True, "error": "Operation cancelled."}

    if errors:
        emit_log(f"⚠️ Restore completed with {len(errors)} error(s) in {format_seconds(elapsed)}", "warning")
    else:
        emit_log(f"🎉 Restore successfully completed in {format_seconds(elapsed)}!", "success")

    emit_log(f"📊 Processed: {len(to_upload) - len(errors) + skipped_count}/{total_files} files ({format_bytes(uploaded_bytes + skipped_bytes)})")
    if skipped_count > 0:
        emit_log(f"⏩ Skipped: {skipped_count} already existing files")
    if len(to_upload) > 0:
        emit_log(f"📥 Uploaded: {len(to_upload) - len(errors)} files")

    return {
        "success": len(errors) == 0,
        "total_files": total_files,
        "restored_files": len(to_upload) - len(errors),
        "skipped_files": skipped_count,
        "errors": errors,
        "elapsed_seconds": elapsed,
    }


# =============================================================================
# DIRECT CLOUD-TO-CLOUD MIGRATION ENGINE
# =============================================================================
def migrate_single_item(
    item: Dict[str, Any],
    source_provider: str,
    source_vercel: Optional[VercelBlobClient],
    source_s3: Optional[S3Client],
    dest_provider: str,
    dest_vercel: Optional[VercelBlobClient],
    dest_s3: Optional[S3Client],
    target_prefix: Optional[str],
    progress: ProcessTracker,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[bool, Optional[str]]:
    if cancel_event and cancel_event.is_set():
        return False, "Cancelled"

    raw_path = item.get("pathname", "blob")
    dest_pathname = f"{target_prefix.rstrip('/')}/{raw_path}" if target_prefix else raw_path
    content_type = item.get("contentType") or mimetypes.guess_type(dest_pathname)[0] or "application/octet-stream"

    try:
        if source_provider == "s3" and source_s3:
            content = source_s3.get_object_bytes(raw_path)
        else:
            req = urllib.request.Request(item["url"], headers={"User-Agent": f"VercelBlobStudio/{VERSION}"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                content = resp.read()

        if cancel_event and cancel_event.is_set():
            return False, "Cancelled"

        if dest_provider == "s3" and dest_s3:
            dest_s3.upload_object(key=dest_pathname, content=content, content_type=content_type)
        elif dest_vercel:
            dest_vercel.upload_blob(pathname=dest_pathname, content=content, content_type=content_type, add_random_suffix=False)

        progress.update(len(content), filename=dest_pathname)
        return True, None
    except Exception as e:
        progress.update(0, failed=True, filename=dest_pathname)
        return False, f"Error migrating {dest_pathname}: {e}"


def perform_migration(
    source_provider: str,
    source_token: Optional[str] = None,
    source_s3_config: Optional[Dict[str, Any]] = None,
    dest_provider: str = "s3",
    dest_token: Optional[str] = None,
    dest_s3_config: Optional[Dict[str, Any]] = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    target_prefix: Optional[str] = None,
    filter_prefix: Optional[str] = None,
    skip_mode: str = "smart",
    clean_target: bool = False,
    limit: Optional[int] = None,
    dry_run: bool = False,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    log_callback: Optional[Callable[[str, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    def emit_log(msg: str, level: str = "info"):
        if log_callback:
            try:
                log_callback(msg, level)
            except Exception:
                pass

    src_label = "Railway Bucket (S3)" if source_provider == "s3" else "Vercel Blob"
    dst_label = "Railway Bucket (S3)" if dest_provider == "s3" else "Vercel Blob"

    emit_log(f"🚀 Initializing Direct Cloud-to-Cloud Migration: {src_label} ➔ {dst_label}")
    emit_log(f"⚡ Concurrency: {concurrency} workers")
    if target_prefix:
        emit_log(f"🎯 Target Prefix: '{target_prefix}'")
    if filter_prefix:
        emit_log(f"🔍 Source Filter: '{filter_prefix}'")
    emit_log(f"🔄 Sync Strategy: {skip_mode.upper()}")

    source_vercel = None
    source_s3 = None
    dest_vercel = None
    dest_s3 = None

    emit_log(f"Connecting to source {src_label}...")
    if source_provider == "s3":
        if not source_s3_config:
            return {"success": False, "error": "Source S3 configuration missing"}
        source_s3 = S3Client(
            endpoint_url=source_s3_config.get("endpoint_url", ""),
            access_key_id=source_s3_config.get("access_key_id", ""),
            secret_access_key=source_s3_config.get("secret_access_key", ""),
            bucket_name=source_s3_config.get("bucket_name", ""),
            region=source_s3_config.get("region", "auto"),
        )
        try:
            items = source_s3.list_all_objects(prefix=filter_prefix, limit_total=limit)
        except Exception as e:
            emit_log(f"❌ Error fetching source S3 objects: {e}", "error")
            return {"success": False, "error": str(e)}
    else:
        if not source_token:
            return {"success": False, "error": "Source Vercel token missing"}
        source_vercel = VercelBlobClient(source_token)
        try:
            items = source_vercel.list_all_blobs(prefix=filter_prefix, limit_total=limit)
        except Exception as e:
            emit_log(f"❌ Error fetching source Vercel blobs: {e}", "error")
            return {"success": False, "error": str(e)}

    emit_log(f"Connecting to destination {dst_label}...")
    if dest_provider == "s3":
        if not dest_s3_config:
            return {"success": False, "error": "Destination S3 configuration missing"}
        dest_s3 = S3Client(
            endpoint_url=dest_s3_config.get("endpoint_url", ""),
            access_key_id=dest_s3_config.get("access_key_id", ""),
            secret_access_key=dest_s3_config.get("secret_access_key", ""),
            bucket_name=dest_s3_config.get("bucket_name", ""),
            region=dest_s3_config.get("region", "auto"),
        )
    else:
        if not dest_token:
            return {"success": False, "error": "Destination Vercel token missing"}
        dest_vercel = VercelBlobClient(dest_token)

    total_files = len(items)
    total_bytes = sum(item.get("size", 0) for item in items)
    emit_log(f"✅ Found {total_files:,} items in source ({format_bytes(total_bytes)}).")

    if total_files == 0:
        emit_log("ℹ️ No items found to migrate.")
        return {"success": True, "total_files": 0, "total_bytes": 0}

    if clean_target:
        emit_log(f"🧹 Wiping destination {dst_label} before migration...")
        if dest_provider == "s3" and dest_s3:
            existing = dest_s3.list_all_objects()
            if existing:
                keys = [b["pathname"] for b in existing if b.get("pathname")]
                emit_log(f"⚠️ Deleting {len(keys)} existing object(s) from target S3...", "warning")
                dest_s3.delete_objects(keys)
        elif dest_vercel:
            existing_blobs = dest_vercel.list_all_blobs()
            if existing_blobs:
                urls_to_delete = [b["url"] for b in existing_blobs if "url" in b]
                emit_log(f"⚠️ Deleting {len(urls_to_delete)} existing blob(s)...", "warning")
                dest_vercel.delete_blobs(urls_to_delete)
        emit_log("✅ Destination cleaned.")

    to_migrate = []
    skipped_items = []
    updated_items = []
    new_items = []

    if skip_mode != "overwrite" and not clean_target:
        emit_log(f"🔍 Checking existing {dst_label} catalog for incremental sync...")
        existing_map = {}
        if dest_provider == "s3" and dest_s3:
            existing_map = dest_s3.list_all_objects_dict()
        elif dest_vercel:
            existing_map = dest_vercel.list_all_blobs_dict()

        for item in items:
            raw_path = item.get("pathname", "")
            dest = f"{target_prefix.rstrip('/')}/{raw_path}" if target_prefix else raw_path
            src_size = item.get("size", 0)

            if dest in existing_map:
                dest_size = existing_map[dest].get("size", 0)
                if skip_mode == "smart":
                    if dest_size == src_size:
                        skipped_items.append(item)
                    else:
                        updated_items.append(item)
                        to_migrate.append(item)
                elif skip_mode == "always_skip":
                    skipped_items.append(item)
            else:
                new_items.append(item)
                to_migrate.append(item)

        if skipped_items:
            emit_log(f"⏩ Found {len(skipped_items):,} up-to-date files in destination (skipping).")
        if updated_items:
            emit_log(f"🔄 Found {len(updated_items):,} modified files to update.")
        if new_items:
            emit_log(f"✨ Found {len(new_items):,} new files to transfer.")
    else:
        to_migrate = items
        new_items = items

    skipped_count = len(skipped_items)
    skipped_bytes = sum(i.get("size", 0) for i in skipped_items)

    if dry_run:
        emit_log("🔎 [DRY RUN] Migration Plan Summary:")
        emit_log(f"  • Total files in source    : {total_files:,}")
        emit_log(f"  • Files to be transferred  : {len(to_migrate):,} ({format_bytes(sum(i.get('size', 0) for i in to_migrate))})")
        emit_log(f"  • Up-to-date (skipped)     : {skipped_count:,} ({format_bytes(skipped_bytes)})")
        for idx, item in enumerate(to_migrate[:10], 1):
            raw_path = item.get("pathname", "")
            dest = f"{target_prefix.rstrip('/')}/{raw_path}" if target_prefix else raw_path
            tag = "UPDATE" if item in updated_items else "NEW"
            emit_log(f"  {idx:2d}. [{tag}] {raw_path} ➔ {dest} ({format_bytes(item.get('size', 0))})")
        if len(to_migrate) > 10:
            emit_log(f"  ... and {len(to_migrate) - 10} more files to transfer.")
        return {
            "success": True,
            "dry_run": True,
            "total_files": total_files,
            "to_migrate": len(to_migrate),
            "skipped_files": skipped_count,
        }

    emit_log(f"🚀 Streaming {len(to_migrate)} files directly to {dst_label}...")
    start_time = time.time()
    progress = ProcessTracker(total_files=total_files, total_bytes=total_bytes, callback=progress_callback)

    if skipped_count > 0:
        for _ in range(skipped_count):
            progress.update(0, skipped=True)
        progress.update_bytes_stream(skipped_bytes)

    errors = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = {
            executor.submit(
                migrate_single_item,
                item,
                source_provider,
                source_vercel,
                source_s3,
                dest_provider,
                dest_vercel,
                dest_s3,
                target_prefix,
                progress,
                cancel_event,
            ): item
            for item in to_migrate
        }
        for future in concurrent.futures.as_completed(futures):
            if cancel_event and cancel_event.is_set():
                break
            success, err = future.result()
            if not success and err:
                errors.append(err)
                emit_log(f"⚠️ {err}", "warning")

    elapsed = max(0.1, time.time() - start_time)
    migrated_bytes = sum(item.get("size", 0) for item in to_migrate)

    if cancel_event and cancel_event.is_set():
        emit_log("🛑 Migration cancelled by user.", "warning")
        return {"success": False, "cancelled": True, "error": "Operation cancelled."}

    if errors:
        emit_log(f"⚠️ Migration completed with {len(errors)} error(s) in {format_seconds(elapsed)}", "warning")
    else:
        emit_log(f"🎉 Direct Migration successfully completed in {format_seconds(elapsed)}!", "success")

    emit_log(f"📊 Processed: {len(to_migrate) - len(errors) + skipped_count}/{total_files} files ({format_bytes(migrated_bytes + skipped_bytes)})")
    if skipped_count > 0:
        emit_log(f"⏩ Skipped: {skipped_count} up-to-date files")
    if len(to_migrate) > 0:
        emit_log(f"📥 Transferred: {len(to_migrate) - len(errors)} files")

    return {
        "success": len(errors) == 0,
        "total_files": total_files,
        "migrated_files": len(to_migrate) - len(errors),
        "skipped_files": skipped_count,
        "errors": errors,
        "elapsed_seconds": elapsed,
    }


# =============================================================================
# GLOBAL TASK MANAGER (UI STATE)
# =============================================================================
class TaskManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.status = "idle"
        self.task_type = None
        self.cancel_event = threading.Event()
        self.stats = {}
        self.logs = []
        self.error = None
        self.result = None
        self.subscribers = []

    def start_task(self, task_type: str) -> bool:
        with self.lock:
            if self.status == "running":
                return False
            self.status = "running"
            self.task_type = task_type
            self.cancel_event.clear()
            self.stats = {
                "total_files": 0,
                "completed_files": 0,
                "transferred_files": 0,
                "skipped_files": 0,
                "failed_files": 0,
                "total_bytes": 0,
                "completed_bytes": 0,
                "percentage": 0.0,
                "speed_formatted": "0 B/s",
                "eta_formatted": "--:--",
                "elapsed_seconds": 0.0,
                "current_file": "",
            }
            self.logs = []
            self.error = None
            self.result = None
            self.broadcast({"type": "status", "status": self.status, "task_type": self.task_type})
            return True

    def cancel_current_task(self):
        with self.lock:
            if self.status == "running":
                self.cancel_event.set()
                self.add_log("Cancellation requested by user...", "warning")

    def update_stats(self, stats: Dict[str, Any]):
        with self.lock:
            self.stats.update(stats)
            self.broadcast({"type": "stats", "stats": self.stats})

    def add_log(self, message: str, level: str = "info"):
        with self.lock:
            timestamp = datetime.datetime.now().strftime("%H:%M:%S")
            entry = {"time": timestamp, "message": message, "level": level}
            self.logs.append(entry)
            if len(self.logs) > 500:
                self.logs.pop(0)
            self.broadcast({"type": "log", "log": entry})

    def finish_task(self, success: bool, result: Optional[Dict[str, Any]] = None, error: Optional[str] = None):
        with self.lock:
            if self.cancel_event.is_set():
                self.status = "cancelled"
            elif success:
                self.status = "completed"
            else:
                self.status = "error"
            self.result = result
            self.error = error
            self.broadcast({
                "type": "finished",
                "status": self.status,
                "result": result,
                "error": error,
            })

    def get_snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "status": self.status,
                "task_type": self.task_type,
                "stats": self.stats,
                "logs": self.logs[-100:],
                "error": self.error,
                "result": self.result,
            }

    def subscribe(self, queue):
        with self.lock:
            self.subscribers.append(queue)

    def unsubscribe(self, queue):
        with self.lock:
            if queue in self.subscribers:
                self.subscribers.remove(queue)

    def broadcast(self, event: Dict[str, Any]):
        msg = json.dumps(event)
        for q in list(self.subscribers):
            try:
                q(msg)
            except Exception:
                pass


task_mgr = TaskManager()


# =============================================================================
# SINGLE PAGE WEB UI (HTML / Tailwind / Vanilla JS)
# =============================================================================
HTML_PAGE = """<!DOCTYPE html>
<html lang="en" class="dark">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Vercel Blob & Railway S3 Studio | Backup, Restore & Migrate</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script>
    tailwind.config = {
      darkMode: 'class',
      theme: {
        extend: {
          colors: {
            brand: {
              50: '#f0fdf4',
              500: '#10b981',
              600: '#059669',
              700: '#047857',
            }
          }
        }
      }
    }
  </script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    body { font-family: 'Plus Jakarta Sans', sans-serif; }
    code, pre, .font-mono { font-family: 'JetBrains Mono', monospace; }
    .custom-scrollbar::-webkit-scrollbar { width: 6px; height: 6px; }
    .custom-scrollbar::-webkit-scrollbar-track { background: rgba(0,0,0,0.1); }
    .custom-scrollbar::-webkit-scrollbar-thumb { background: rgba(255,255,255,0.2); border-radius: 3px; }
    .custom-scrollbar::-webkit-scrollbar-thumb:hover { background: rgba(255,255,255,0.35); }
  </style>
</head>
<body class="bg-slate-950 text-slate-100 min-h-screen antialiased flex flex-col selection:bg-emerald-500 selection:text-white">

  <!-- Header -->
  <header class="border-b border-slate-800 bg-slate-900/60 backdrop-blur-md sticky top-0 z-40">
    <div class="max-w-6xl mx-auto px-4 sm:px-6 h-16 flex items-center justify-between">
      <div class="flex items-center gap-3">
        <div class="h-9 w-9 rounded-xl bg-gradient-to-tr from-emerald-500 to-indigo-500 flex items-center justify-center shadow-lg shadow-emerald-500/20 ring-1 ring-white/20">
          <svg class="w-5 h-5 text-slate-950" viewBox="0 0 24 24" fill="currentColor">
            <path d="M12 2L2 19.7778H22L12 2Z"/>
          </svg>
        </div>
        <div>
          <h1 class="font-bold text-lg leading-none tracking-tight flex items-center gap-2">
            Storage <span class="bg-gradient-to-r from-emerald-400 via-teal-300 to-indigo-400 bg-clip-text text-transparent">Studio</span>
          </h1>
          <span class="text-[11px] text-slate-400 font-mono">Vercel Blob &bull; Railway Bucket (S3)</span>
        </div>
      </div>

      <!-- Navigation Tabs -->
      <div class="flex bg-slate-800/80 p-1 rounded-xl border border-slate-700/60 text-sm font-medium">
        <button id="tab-btn-backup" onclick="switchTab('backup')" class="flex items-center gap-2 px-3 sm:px-4 py-1.5 rounded-lg transition-all duration-200 bg-emerald-500 text-slate-950 font-semibold shadow-md shadow-emerald-500/20 text-xs sm:text-sm">
          <span>📦</span> Backup
        </button>
        <button id="tab-btn-restore" onclick="switchTab('restore')" class="flex items-center gap-2 px-3 sm:px-4 py-1.5 rounded-lg transition-all duration-200 text-slate-400 hover:text-slate-200 text-xs sm:text-sm">
          <span>♻️</span> Restore
        </button>
        <button id="tab-btn-migrate" onclick="switchTab('migrate')" class="flex items-center gap-2 px-3 sm:px-4 py-1.5 rounded-lg transition-all duration-200 text-slate-400 hover:text-slate-200 text-xs sm:text-sm">
          <span>🚀</span> Migrate
        </button>
      </div>
    </div>
  </header>

  <!-- Main Container -->
  <main class="flex-1 max-w-6xl w-full mx-auto px-4 sm:px-6 py-8">

    <!-- ========================================================================= -->
    <!-- TAB 1: BACKUP -->
    <!-- ========================================================================= -->
    <div id="tab-backup" class="space-y-6">
      
      <!-- Source Storage Provider Card -->
      <div class="bg-slate-900/80 border border-slate-800 rounded-2xl p-6 shadow-xl space-y-4">
        <div class="flex items-center justify-between">
          <div class="flex items-center gap-2">
            <div class="h-7 w-7 rounded-lg bg-emerald-500/10 text-emerald-400 flex items-center justify-center font-semibold text-xs border border-emerald-500/20">1</div>
            <h2 class="font-bold text-slate-100 text-base">Select Source Storage Provider</h2>
          </div>
          <span id="backup-auth-status" class="text-xs font-mono px-2.5 py-1 rounded-full bg-slate-800 text-slate-400 border border-slate-700">Not verified</span>
        </div>

        <div class="grid grid-cols-2 gap-3 max-w-md">
          <label class="cursor-pointer">
            <input type="radio" name="backup-provider" value="vercel" checked class="peer sr-only" onchange="onBackupProviderChange()">
            <div class="p-3 rounded-xl border border-slate-800 bg-slate-950/60 peer-checked:border-emerald-500 peer-checked:bg-emerald-950/20 peer-checked:ring-1 peer-checked:ring-emerald-500/40 text-center transition">
              <span class="text-lg block mb-1">▲</span>
              <span class="text-xs font-bold text-slate-200">Vercel Blob</span>
            </div>
          </label>
          <label class="cursor-pointer">
            <input type="radio" name="backup-provider" value="s3" class="peer sr-only" onchange="onBackupProviderChange()">
            <div class="p-3 rounded-xl border border-slate-800 bg-slate-950/60 peer-checked:border-emerald-500 peer-checked:bg-emerald-950/20 peer-checked:ring-1 peer-checked:ring-emerald-500/40 text-center transition">
              <span class="text-lg block mb-1">🚂</span>
              <span class="text-xs font-bold text-slate-200">Railway S3 Bucket</span>
            </div>
          </label>
        </div>

        <!-- Vercel Form -->
        <div id="backup-vercel-form" class="space-y-2 pt-2">
          <label class="block text-xs font-medium text-slate-300">Vercel Read/Write Token</label>
          <div class="flex gap-2">
            <div class="relative flex-1">
              <input type="password" id="backup-token" placeholder="vercel_blob_rw_..." class="w-full bg-slate-950 border border-slate-700 rounded-xl px-4 py-2.5 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-emerald-500/50 text-slate-200 placeholder:text-slate-600">
              <button onclick="togglePassword('backup-token')" class="absolute right-3 top-2.5 text-slate-500 hover:text-slate-300 text-xs py-0.5 px-1.5 rounded">👁️</button>
            </div>
            <button onclick="testVercelToken('backup')" class="px-4 py-2.5 bg-slate-800 hover:bg-slate-700 active:scale-95 text-slate-200 font-medium text-sm rounded-xl border border-slate-700 transition flex items-center gap-2 shrink-0">
              <span id="backup-test-spin" class="hidden animate-spin">⏳</span> Test Token
            </button>
          </div>
        </div>

        <!-- Railway S3 Form -->
        <div id="backup-s3-form" class="hidden space-y-3 pt-2">
          <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">S3 Endpoint URL (e.g. Railway / Tigris)</label>
              <input type="text" id="backup-s3-endpoint" placeholder="https://storage.railway.app or https://fly.storage.tigris.dev" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200 placeholder:text-slate-600">
            </div>
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Bucket Name</label>
              <input type="text" id="backup-s3-bucket" placeholder="my-railway-bucket" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200 placeholder:text-slate-600">
            </div>
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Access Key ID (AWS_ACCESS_KEY_ID)</label>
              <input type="text" id="backup-s3-key" placeholder="tid_... or access key" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200 placeholder:text-slate-600">
            </div>
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Secret Access Key (AWS_SECRET_ACCESS_KEY)</label>
              <div class="relative">
                <input type="password" id="backup-s3-secret" placeholder="tsec_... or secret" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200 placeholder:text-slate-600">
                <button onclick="togglePassword('backup-s3-secret')" class="absolute right-3 top-2 text-slate-500 hover:text-slate-300 text-xs">👁️</button>
              </div>
            </div>
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Region</label>
              <input type="text" id="backup-s3-region" value="auto" placeholder="auto or us-east-1" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200">
            </div>
            <div class="flex items-end">
              <button onclick="testS3Credentials('backup')" class="w-full py-2.5 bg-slate-800 hover:bg-slate-700 active:scale-95 text-slate-200 font-medium text-sm rounded-xl border border-slate-700 transition flex items-center justify-center gap-2">
                <span id="backup-s3-test-spin" class="hidden animate-spin">⏳</span> Test S3 Connection
              </button>
            </div>
          </div>
          <p class="text-[11px] text-slate-400">💡 Tip: In Railway dashboard, copy variables: <code class="text-emerald-400">AWS_ENDPOINT_URL_S3</code>, <code class="text-emerald-400">AWS_ACCESS_KEY_ID</code>, <code class="text-emerald-400">AWS_SECRET_ACCESS_KEY</code>, and <code class="text-emerald-400">BUCKET_NAME</code>.</p>
        </div>

      </div>

      <!-- Format & Location Card -->
      <div class="bg-slate-900/80 border border-slate-800 rounded-2xl p-6 shadow-xl space-y-6">
        <div class="flex items-center gap-2">
          <div class="h-7 w-7 rounded-lg bg-emerald-500/10 text-emerald-400 flex items-center justify-center font-semibold text-xs border border-emerald-500/20">2</div>
          <h2 class="font-bold text-slate-100 text-base">Backup Format & Location</h2>
        </div>

        <div class="grid grid-cols-1 md:grid-cols-3 gap-4">
          <label class="cursor-pointer">
            <input type="radio" name="backup-mode" value="zip" checked class="peer sr-only" onchange="onBackupModeChange()">
            <div class="p-4 rounded-xl border border-slate-800 bg-slate-950/60 peer-checked:border-emerald-500 peer-checked:bg-emerald-950/10 peer-checked:ring-1 peer-checked:ring-emerald-500/40 transition hover:border-slate-700 h-full flex flex-col justify-between">
              <div class="space-y-2">
                <div class="h-8 w-8 rounded-lg bg-blue-500/10 text-blue-400 flex items-center justify-center text-lg">🗜️</div>
                <h3 class="font-bold text-slate-200 text-sm">Single ZIP Archive</h3>
                <p class="text-xs text-slate-400 leading-relaxed">Compressed single file (.zip) with embedded manifest.json.</p>
              </div>
              <span class="mt-3 text-[11px] font-mono text-emerald-400 font-semibold">Recommended</span>
            </div>
          </label>

          <label class="cursor-pointer">
            <input type="radio" name="backup-mode" value="files" class="peer sr-only" onchange="onBackupModeChange()">
            <div class="p-4 rounded-xl border border-slate-800 bg-slate-950/60 peer-checked:border-emerald-500 peer-checked:bg-emerald-950/10 peer-checked:ring-1 peer-checked:ring-emerald-500/40 transition hover:border-slate-700 h-full flex flex-col justify-between">
              <div class="space-y-2">
                <div class="h-8 w-8 rounded-lg bg-emerald-500/10 text-emerald-400 flex items-center justify-center text-lg">📁</div>
                <h3 class="font-bold text-slate-200 text-sm">Individual Files</h3>
                <p class="text-xs text-slate-400 leading-relaxed">Extracts every single asset into a local directory tree.</p>
              </div>
              <span class="mt-3 text-[11px] font-mono text-slate-500">Extracted Folder</span>
            </div>
          </label>

          <label class="cursor-pointer">
            <input type="radio" name="backup-mode" value="both" class="peer sr-only" onchange="onBackupModeChange()">
            <div class="p-4 rounded-xl border border-slate-800 bg-slate-950/60 peer-checked:border-emerald-500 peer-checked:bg-emerald-950/10 peer-checked:ring-1 peer-checked:ring-emerald-500/40 transition hover:border-slate-700 h-full flex flex-col justify-between">
              <div class="space-y-2">
                <div class="h-8 w-8 rounded-lg bg-purple-500/10 text-purple-400 flex items-center justify-center text-lg">🗂️</div>
                <h3 class="font-bold text-slate-200 text-sm">Both (Folder + ZIP)</h3>
                <p class="text-xs text-slate-400 leading-relaxed">Saves extracted folder and bundles a companion .zip.</p>
              </div>
              <span class="mt-3 text-[11px] font-mono text-slate-500">Folder + Archive</span>
            </div>
          </label>
        </div>

        <div class="space-y-2">
          <label class="block text-xs font-semibold text-slate-300 uppercase tracking-wider">Save Destination</label>
          <div class="flex gap-2">
            <input type="text" id="backup-output-path" class="flex-1 bg-slate-950 border border-slate-700 rounded-xl px-4 py-2.5 text-sm font-mono text-slate-200 focus:outline-none focus:ring-2 focus:ring-emerald-500/50">
            <button onclick="openFilePicker('backup-output-path', 'dir')" class="px-4 py-2.5 bg-slate-800 hover:bg-slate-700 text-slate-200 text-sm font-medium rounded-xl border border-slate-700 flex items-center gap-2">
              📂 Browse...
            </button>
          </div>
        </div>

        <!-- Advanced Options -->
        <details class="group bg-slate-950/40 rounded-xl border border-slate-800/80 p-4 transition">
          <summary class="text-xs font-semibold text-slate-400 uppercase tracking-wider cursor-pointer select-none flex items-center justify-between">
            <span>⚙️ Advanced Options (Sync Mode, Threads, Prefix Filter)</span>
            <span class="text-slate-500 group-open:rotate-180 transition-transform">▼</span>
          </summary>
          
          <div class="grid grid-cols-1 md:grid-cols-2 gap-4 mt-4 pt-4 border-t border-slate-800/80">
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Sync Strategy (Skip Existing)</label>
              <select id="backup-skip-mode" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200 focus:ring-emerald-500/50">
                <option value="smart" selected>🌟 Smart Sync (Skip unchanged files by size)</option>
                <option value="always_skip">⏭️ Skip If Present (Skip any existing local file)</option>
                <option value="overwrite">🔁 Overwrite Everything (Re-download all)</option>
              </select>
            </div>

            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Subfolder / Prefix Filter</label>
              <input type="text" id="backup-prefix" placeholder="e.g. avatars/ or 2026/" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200 placeholder:text-slate-600">
            </div>

            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Download Worker Threads</label>
              <div class="flex items-center gap-3 pt-1">
                <input type="range" id="backup-concurrency" min="1" max="32" value="8" class="flex-1 accent-emerald-500" oninput="document.getElementById('backup-conc-val').innerText = this.value">
                <span id="backup-conc-val" class="font-mono text-sm text-emerald-400 font-bold w-6 text-right">8</span>
              </div>
            </div>

            <div class="flex items-center gap-3 pt-4">
              <input type="checkbox" id="backup-dryrun" class="h-4 w-4 rounded bg-slate-950 border-slate-700 text-emerald-500 focus:ring-emerald-500/50">
              <label for="backup-dryrun" class="text-xs text-slate-300 select-none">
                <span class="font-semibold text-slate-200">Dry Run</span> (Simulate and analyze without downloading)
              </label>
            </div>
          </div>
        </details>

        <!-- Actions -->
        <div class="flex items-center justify-end gap-3 pt-2">
          <button id="backup-cancel-btn" onclick="cancelTask()" class="hidden px-5 py-3 rounded-xl bg-red-500/20 hover:bg-red-500/30 text-red-300 font-semibold text-sm border border-red-500/30 transition flex items-center gap-2">
            🛑 Cancel Operation
          </button>
          <button id="backup-start-btn" onclick="startBackup()" class="px-6 py-3 rounded-xl bg-gradient-to-r from-emerald-500 to-teal-500 hover:from-emerald-400 hover:to-teal-400 text-slate-950 font-bold text-sm shadow-lg shadow-emerald-500/20 active:scale-95 transition flex items-center gap-2">
            <span>🚀 Start Backup</span>
          </button>
        </div>
      </div>

    </div>

    <!-- ========================================================================= -->
    <!-- TAB 2: RESTORE -->
    <!-- ========================================================================= -->
    <div id="tab-restore" class="hidden space-y-6">

      <!-- Destination Provider Card -->
      <div class="bg-slate-900/80 border border-slate-800 rounded-2xl p-6 shadow-xl space-y-4">
        <div class="flex items-center justify-between">
          <div class="flex items-center gap-2">
            <div class="h-7 w-7 rounded-lg bg-teal-500/10 text-teal-400 flex items-center justify-center font-semibold text-xs border border-teal-500/20">1</div>
            <h2 class="font-bold text-slate-100 text-base">Select Destination Storage Provider</h2>
          </div>
          <span id="restore-auth-status" class="text-xs font-mono px-2.5 py-1 rounded-full bg-slate-800 text-slate-400 border border-slate-700">Not verified</span>
        </div>

        <div class="grid grid-cols-2 gap-3 max-w-md">
          <label class="cursor-pointer">
            <input type="radio" name="restore-provider" value="vercel" checked class="peer sr-only" onchange="onRestoreProviderChange()">
            <div class="p-3 rounded-xl border border-slate-800 bg-slate-950/60 peer-checked:border-teal-500 peer-checked:bg-teal-950/20 peer-checked:ring-1 peer-checked:ring-teal-500/40 text-center transition">
              <span class="text-lg block mb-1">▲</span>
              <span class="text-xs font-bold text-slate-200">Vercel Blob</span>
            </div>
          </label>
          <label class="cursor-pointer">
            <input type="radio" name="restore-provider" value="s3" class="peer sr-only" onchange="onRestoreProviderChange()">
            <div class="p-3 rounded-xl border border-slate-800 bg-slate-950/60 peer-checked:border-teal-500 peer-checked:bg-teal-950/20 peer-checked:ring-1 peer-checked:ring-teal-500/40 text-center transition">
              <span class="text-lg block mb-1">🚂</span>
              <span class="text-xs font-bold text-slate-200">Railway S3 Bucket</span>
            </div>
          </label>
        </div>

        <!-- Destination Vercel Form -->
        <div id="restore-vercel-form" class="space-y-2 pt-2">
          <label class="block text-xs font-medium text-slate-300">Destination Vercel Blob Token</label>
          <div class="flex gap-2">
            <div class="relative flex-1">
              <input type="password" id="restore-token" placeholder="vercel_blob_rw_..." class="w-full bg-slate-950 border border-slate-700 rounded-xl px-4 py-2.5 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-teal-500/50 text-slate-200 placeholder:text-slate-600">
              <button onclick="togglePassword('restore-token')" class="absolute right-3 top-2.5 text-slate-500 hover:text-slate-300 text-xs py-0.5 px-1.5 rounded">👁️</button>
            </div>
            <button onclick="testVercelToken('restore')" class="px-4 py-2.5 bg-slate-800 hover:bg-slate-700 active:scale-95 text-slate-200 font-medium text-sm rounded-xl border border-slate-700 transition flex items-center gap-2 shrink-0">
              <span id="restore-test-spin" class="hidden animate-spin">⏳</span> Test Token
            </button>
          </div>
        </div>

        <!-- Destination Railway S3 Form -->
        <div id="restore-s3-form" class="hidden space-y-3 pt-2">
          <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">S3 Endpoint URL</label>
              <input type="text" id="restore-s3-endpoint" placeholder="https://storage.railway.app" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200">
            </div>
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Target Bucket Name</label>
              <input type="text" id="restore-s3-bucket" placeholder="target-bucket-name" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200">
            </div>
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Access Key ID</label>
              <input type="text" id="restore-s3-key" placeholder="Access key" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200">
            </div>
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Secret Access Key</label>
              <div class="relative">
                <input type="password" id="restore-s3-secret" placeholder="Secret key" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200">
                <button onclick="togglePassword('restore-s3-secret')" class="absolute right-3 top-2 text-slate-500 hover:text-slate-300 text-xs">👁️</button>
              </div>
            </div>
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Region</label>
              <input type="text" id="restore-s3-region" value="auto" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200">
            </div>
            <div class="flex items-end">
              <button onclick="testS3Credentials('restore')" class="w-full py-2.5 bg-slate-800 hover:bg-slate-700 active:scale-95 text-slate-200 font-medium text-sm rounded-xl border border-slate-700 transition flex items-center justify-center gap-2">
                <span id="restore-s3-test-spin" class="hidden animate-spin">⏳</span> Test S3 Connection
              </button>
            </div>
          </div>
        </div>

      </div>

      <!-- Backup Selection Card -->
      <div class="bg-slate-900/80 border border-slate-800 rounded-2xl p-6 shadow-xl space-y-6">
        <div class="flex items-center justify-between">
          <div class="flex items-center gap-2">
            <div class="h-7 w-7 rounded-lg bg-teal-500/10 text-teal-400 flex items-center justify-center font-semibold text-xs border border-teal-500/20">2</div>
            <h2 class="font-bold text-slate-100 text-base">Select Backup to Restore</h2>
          </div>
          <button onclick="refreshBackupsList()" class="text-xs text-slate-400 hover:text-slate-200 flex items-center gap-1">
            🔄 Refresh List
          </button>
        </div>

        <!-- Available Backups Grid -->
        <div class="space-y-2">
          <label class="block text-xs font-semibold text-slate-400 uppercase tracking-wider">Detected Backups on System</label>
          <div id="available-backups-list" class="max-h-48 overflow-y-auto custom-scrollbar space-y-2 pr-1">
            <div class="text-xs text-slate-500 p-4 border border-dashed border-slate-800 rounded-xl text-center">Scanning backups...</div>
          </div>
        </div>

        <!-- Custom Path -->
        <div class="space-y-2 pt-2 border-t border-slate-800">
          <label class="block text-xs font-semibold text-slate-300 uppercase tracking-wider">Or Enter Custom ZIP / Folder Path</label>
          <div class="flex gap-2">
            <input type="text" id="restore-source-path" placeholder="/path/to/backup.zip or /path/to/folder/" class="flex-1 bg-slate-950 border border-slate-700 rounded-xl px-4 py-2.5 text-sm font-mono text-slate-200 focus:outline-none focus:ring-2 focus:ring-teal-500/50">
            <button onclick="openFilePicker('restore-source-path', 'both')" class="px-4 py-2.5 bg-slate-800 hover:bg-slate-700 text-slate-200 text-sm font-medium rounded-xl border border-slate-700 flex items-center gap-2">
              📂 Browse...
            </button>
          </div>
        </div>

        <!-- Restore Options -->
        <details class="group bg-slate-950/40 rounded-xl border border-slate-800/80 p-4 transition">
          <summary class="text-xs font-semibold text-slate-400 uppercase tracking-wider cursor-pointer select-none flex items-center justify-between">
            <span>⚙️ Restore Options (Sync Mode, Prefix, Suffix, Clean Store)</span>
            <span class="text-slate-500 group-open:rotate-180 transition-transform">▼</span>
          </summary>
          
          <div class="grid grid-cols-1 md:grid-cols-2 gap-4 mt-4 pt-4 border-t border-slate-800/80">
            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Sync Strategy (Skip Existing in Store)</label>
              <select id="restore-skip-mode" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200 focus:ring-teal-500/50">
                <option value="smart" selected>🌟 Smart Sync (Skip identical files, update changed)</option>
                <option value="always_skip">⏭️ Skip If Present (Never overwrite existing files)</option>
                <option value="overwrite">🔁 Overwrite Everything (Force upload all)</option>
              </select>
            </div>

            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Prepend Subfolder Prefix in Store</label>
              <input type="text" id="restore-target-prefix" placeholder="e.g. restored/ (leave empty for root)" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200 placeholder:text-slate-600">
            </div>

            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Filter Files in Backup</label>
              <input type="text" id="restore-filter-prefix" placeholder="e.g. avatars/ (only restore this folder)" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200 placeholder:text-slate-600">
            </div>

            <div>
              <label class="block text-xs font-medium text-slate-300 mb-1">Upload Worker Threads</label>
              <div class="flex items-center gap-3 pt-1">
                <input type="range" id="restore-concurrency" min="1" max="32" value="8" class="flex-1 accent-teal-500" oninput="document.getElementById('restore-conc-val').innerText = this.value">
                <span id="restore-conc-val" class="font-mono text-sm text-teal-400 font-bold w-6 text-right">8</span>
              </div>
            </div>

            <div class="space-y-2 pt-2 md:col-span-2">
              <div id="restore-suffix-container" class="flex items-center gap-3">
                <input type="checkbox" id="restore-random-suffix" class="h-4 w-4 rounded bg-slate-950 border-slate-700 text-teal-500 focus:ring-teal-500/50">
                <label for="restore-random-suffix" class="text-xs text-slate-300 select-none">
                  <span class="font-semibold text-slate-200">Append random hash suffix</span> (Vercel only)
                </label>
              </div>
            </div>

            <div class="md:col-span-2 pt-3 border-t border-slate-800/80 flex items-center justify-between">
              <div class="flex items-center gap-3">
                <input type="checkbox" id="restore-clean" class="h-4 w-4 rounded bg-slate-950 border-red-500/50 text-red-500 focus:ring-red-500/50">
                <label for="restore-clean" class="text-xs text-red-300 select-none">
                  <span class="font-bold text-red-400">⚠️ Wipe destination store first</span> (Deletes all existing files before restore)
                </label>
              </div>

              <div class="flex items-center gap-3">
                <input type="checkbox" id="restore-dryrun" class="h-4 w-4 rounded bg-slate-950 border-slate-700 text-teal-500 focus:ring-teal-500/50">
                <label for="restore-dryrun" class="text-xs text-slate-300 select-none">
                  <span class="font-semibold text-slate-200">Dry Run</span> (Preview sync analysis without uploading)
                </label>
              </div>
            </div>
          </div>
        </details>

        <!-- Actions -->
        <div class="flex items-center justify-end gap-3 pt-2">
          <button id="restore-cancel-btn" onclick="cancelTask()" class="hidden px-5 py-3 rounded-xl bg-red-500/20 hover:bg-red-500/30 text-red-300 font-semibold text-sm border border-red-500/30 transition flex items-center gap-2">
            🛑 Cancel Operation
          </button>
          <button id="restore-start-btn" onclick="startRestore()" class="px-6 py-3 rounded-xl bg-gradient-to-r from-teal-500 to-emerald-500 hover:from-teal-400 hover:to-emerald-400 text-slate-950 font-bold text-sm shadow-lg shadow-teal-500/20 active:scale-95 transition flex items-center gap-2">
            <span>♻️ Start Restore</span>
          </button>
        </div>
      </div>

    </div>

    <!-- ========================================================================= -->
    <!-- TAB 3: CLOUD MIGRATION (DIRECT CLOUD-TO-CLOUD) -->
    <!-- ========================================================================= -->
    <div id="tab-migrate" class="hidden space-y-6">
      
      <div class="grid grid-cols-1 md:grid-cols-2 gap-6">
        
        <!-- Source Config -->
        <div class="bg-slate-900/80 border border-slate-800 rounded-2xl p-6 shadow-xl space-y-4">
          <div class="flex items-center gap-2 border-b border-slate-800 pb-3">
            <span class="text-lg">📤</span>
            <h2 class="font-bold text-slate-100 text-base">Origin (Source Cloud)</h2>
          </div>

          <div class="grid grid-cols-2 gap-2">
            <label class="cursor-pointer">
              <input type="radio" name="migrate-src-provider" value="vercel" checked class="peer sr-only" onchange="onMigrateProviderChange()">
              <div class="p-2.5 rounded-xl border border-slate-800 bg-slate-950 peer-checked:border-indigo-500 peer-checked:bg-indigo-950/20 text-center text-xs font-bold transition">▲ Vercel Blob</div>
            </label>
            <label class="cursor-pointer">
              <input type="radio" name="migrate-src-provider" value="s3" class="peer sr-only" onchange="onMigrateProviderChange()">
              <div class="p-2.5 rounded-xl border border-slate-800 bg-slate-950 peer-checked:border-indigo-500 peer-checked:bg-indigo-950/20 text-center text-xs font-bold transition">🚂 Railway S3</div>
            </label>
          </div>

          <!-- Vercel Source -->
          <div id="migrate-src-vercel-box" class="space-y-2">
            <label class="block text-xs font-medium text-slate-300">Source Vercel Token</label>
            <input type="password" id="migrate-src-token" placeholder="vercel_blob_rw_..." class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200">
          </div>

          <!-- S3 Source -->
          <div id="migrate-src-s3-box" class="hidden space-y-2">
            <input type="text" id="migrate-src-s3-endpoint" placeholder="Endpoint: https://storage.railway.app" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200">
            <input type="text" id="migrate-src-s3-bucket" placeholder="Source Bucket Name" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200">
            <input type="text" id="migrate-src-s3-key" placeholder="Access Key ID" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200">
            <input type="password" id="migrate-src-s3-secret" placeholder="Secret Access Key" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200">
          </div>
        </div>

        <!-- Destination Config -->
        <div class="bg-slate-900/80 border border-slate-800 rounded-2xl p-6 shadow-xl space-y-4">
          <div class="flex items-center gap-2 border-b border-slate-800 pb-3">
            <span class="text-lg">📥</span>
            <h2 class="font-bold text-slate-100 text-base">Destination (Target Cloud)</h2>
          </div>

          <div class="grid grid-cols-2 gap-2">
            <label class="cursor-pointer">
              <input type="radio" name="migrate-dst-provider" value="s3" checked class="peer sr-only" onchange="onMigrateProviderChange()">
              <div class="p-2.5 rounded-xl border border-slate-800 bg-slate-950 peer-checked:border-indigo-500 peer-checked:bg-indigo-950/20 text-center text-xs font-bold transition">🚂 Railway S3</div>
            </label>
            <label class="cursor-pointer">
              <input type="radio" name="migrate-dst-provider" value="vercel" class="peer sr-only" onchange="onMigrateProviderChange()">
              <div class="p-2.5 rounded-xl border border-slate-800 bg-slate-950 peer-checked:border-indigo-500 peer-checked:bg-indigo-950/20 text-center text-xs font-bold transition">▲ Vercel Blob</div>
            </label>
          </div>

          <!-- S3 Dest -->
          <div id="migrate-dst-s3-box" class="space-y-2">
            <input type="text" id="migrate-dst-s3-endpoint" placeholder="Endpoint: https://storage.railway.app" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200">
            <input type="text" id="migrate-dst-s3-bucket" placeholder="Target Bucket Name" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200">
            <input type="text" id="migrate-dst-s3-key" placeholder="Access Key ID" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200">
            <input type="password" id="migrate-dst-s3-secret" placeholder="Secret Access Key" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200">
          </div>

          <!-- Vercel Dest -->
          <div id="migrate-dst-vercel-box" class="hidden space-y-2">
            <label class="block text-xs font-medium text-slate-300">Destination Vercel Token</label>
            <input type="password" id="migrate-dst-token" placeholder="vercel_blob_rw_..." class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-sm font-mono text-slate-200">
          </div>
        </div>

      </div>

      <!-- Migration Settings & Start -->
      <div class="bg-slate-900/80 border border-slate-800 rounded-2xl p-6 shadow-xl space-y-4">
        <div class="grid grid-cols-1 md:grid-cols-3 gap-4">
          <div>
            <label class="block text-xs font-medium text-slate-300 mb-1">Sync Strategy (Skip Existing)</label>
            <select id="migrate-skip-mode" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200 focus:ring-indigo-500/50">
              <option value="smart" selected>🌟 Smart Sync (Skip identical files, update changed)</option>
              <option value="always_skip">⏭️ Skip If Present (Never overwrite destination files)</option>
              <option value="overwrite">🔁 Overwrite Everything (Force re-transfer all)</option>
            </select>
          </div>
          <div>
            <label class="block text-xs font-medium text-slate-300 mb-1">Target Subfolder Prefix</label>
            <input type="text" id="migrate-target-prefix" placeholder="e.g. vercel-backup/ (optional)" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200">
          </div>
          <div>
            <label class="block text-xs font-medium text-slate-300 mb-1">Source Filter Prefix</label>
            <input type="text" id="migrate-filter-prefix" placeholder="e.g. images/ (optional)" class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200">
          </div>
        </div>

        <div class="grid grid-cols-1 md:grid-cols-2 gap-4 pt-2">
          <div>
            <label class="block text-xs font-medium text-slate-300 mb-1">Worker Threads</label>
            <div class="flex items-center gap-3 pt-1">
              <input type="range" id="migrate-concurrency" min="1" max="32" value="8" class="flex-1 accent-indigo-500" oninput="document.getElementById('migrate-conc-val').innerText = this.value">
              <span id="migrate-conc-val" class="font-mono text-sm text-indigo-400 font-bold w-6 text-right">8</span>
            </div>
          </div>

          <div class="flex items-center justify-end gap-4 pt-4">
            <label class="flex items-center gap-2 text-xs text-red-300 cursor-pointer select-none">
              <input type="checkbox" id="migrate-clean" class="rounded bg-slate-950 text-red-500"> Wipe Target First
            </label>
            <label class="flex items-center gap-2 text-xs text-slate-300 cursor-pointer select-none">
              <input type="checkbox" id="migrate-dryrun" class="rounded bg-slate-950 text-indigo-500"> Dry Run Analysis
            </label>
          </div>
        </div>

        <div class="flex items-center justify-end gap-3 pt-3 border-t border-slate-800">
          <button id="migrate-cancel-btn" onclick="cancelTask()" class="hidden px-5 py-2.5 rounded-xl bg-red-500/20 text-red-300 font-semibold text-xs border border-red-500/30">🛑 Cancel</button>
          <button id="migrate-start-btn" onclick="startMigration()" class="px-6 py-2.5 rounded-xl bg-gradient-to-r from-indigo-500 to-purple-500 hover:from-indigo-400 hover:to-purple-400 text-white font-bold text-sm shadow-lg shadow-indigo-500/20 active:scale-95 transition">
            🚀 Start Direct Migration
          </button>
        </div>
      </div>

    </div>

    <!-- ========================================================================= -->
    <!-- LIVE PROCESS DASHBOARD -->
    <!-- ========================================================================= -->
    <div id="process-dashboard" class="mt-8 bg-slate-900/90 border border-slate-800 rounded-2xl p-6 shadow-2xl space-y-6">
      <div class="flex items-center justify-between">
        <div class="flex items-center gap-3">
          <div id="status-indicator-dot" class="h-3 w-3 rounded-full bg-slate-600 animate-pulse"></div>
          <h3 class="font-bold text-slate-100 text-base">Live Process Monitor</h3>
          <span id="task-badge" class="text-xs font-mono px-2.5 py-0.5 rounded-full bg-slate-800 text-slate-400 border border-slate-700">Idle</span>
        </div>
        <div class="text-xs font-mono text-slate-400" id="stat-elapsed">00m 00s</div>
      </div>

      <!-- Main Progress Bar -->
      <div class="space-y-2">
        <div class="flex items-center justify-between text-xs font-mono text-slate-400">
          <span id="stat-current-file" class="truncate max-w-md text-slate-300">Ready</span>
          <span id="stat-percentage" class="text-emerald-400 font-bold text-sm">0.0%</span>
        </div>
        <div class="h-3.5 w-full bg-slate-950 rounded-full overflow-hidden p-0.5 border border-slate-800">
          <div id="progress-bar-fill" class="h-full bg-gradient-to-r from-emerald-500 via-teal-400 to-indigo-500 rounded-full transition-all duration-300 w-0"></div>
        </div>
      </div>

      <!-- Stats Grid -->
      <div class="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <div class="p-3 bg-slate-950/60 rounded-xl border border-slate-800/80">
          <span class="text-[10px] font-semibold text-slate-500 uppercase tracking-wider block">Transferred</span>
          <span id="stat-bytes" class="text-sm sm:text-base font-bold font-mono text-slate-200">0 B / 0 B</span>
        </div>

        <div class="p-3 bg-slate-950/60 rounded-xl border border-slate-800/80">
          <span class="text-[10px] font-semibold text-slate-500 uppercase tracking-wider block">Files Status</span>
          <span id="stat-files" class="text-sm sm:text-base font-bold font-mono text-slate-200">0 / 0</span>
        </div>

        <div class="p-3 bg-slate-950/60 rounded-xl border border-slate-800/80">
          <span class="text-[10px] font-semibold text-slate-500 uppercase tracking-wider block">Speed</span>
          <span id="stat-speed" class="text-sm sm:text-base font-bold font-mono text-emerald-400">0 B/s</span>
        </div>

        <div class="p-3 bg-slate-950/60 rounded-xl border border-slate-800/80">
          <span class="text-[10px] font-semibold text-slate-500 uppercase tracking-wider block">Estimated Time</span>
          <span id="stat-eta" class="text-sm sm:text-base font-bold font-mono text-teal-400">--:--</span>
        </div>
      </div>

      <!-- Terminal Logs -->
      <div class="space-y-2">
        <div class="flex items-center justify-between text-xs text-slate-400">
          <span class="font-semibold uppercase tracking-wider text-[10px]">Console Output</span>
          <div class="flex items-center gap-3">
            <label class="flex items-center gap-1.5 cursor-pointer text-[11px]">
              <input type="checkbox" id="autoscroll-toggle" checked class="h-3 w-3 rounded bg-slate-950 text-emerald-500"> Auto-scroll
            </label>
            <button onclick="clearLogs()" class="hover:text-slate-200 text-[11px]">Clear</button>
          </div>
        </div>
        <div id="console-logs" class="h-44 bg-slate-950 border border-slate-800 rounded-xl p-3 font-mono text-xs overflow-y-auto custom-scrollbar space-y-1 text-slate-300">
          <div class="text-slate-600 italic">No activity yet. Configure parameters above and start a task.</div>
        </div>
      </div>
    </div>

  </main>

  <!-- Modal Picker -->
  <div id="picker-modal" class="fixed inset-0 z-50 bg-slate-950/80 backdrop-blur-sm hidden flex items-center justify-center p-4">
    <div class="bg-slate-900 border border-slate-800 rounded-2xl max-w-xl w-full p-6 shadow-2xl space-y-4">
      <div class="flex items-center justify-between border-b border-slate-800 pb-3">
        <h3 class="font-bold text-slate-100 text-sm flex items-center gap-2">
          <span>📂 Select Directory or File</span>
        </h3>
        <button onclick="closeFilePicker()" class="text-slate-400 hover:text-slate-200 text-lg leading-none">&times;</button>
      </div>

      <div class="flex items-center gap-2 bg-slate-950 px-3 py-2 rounded-xl border border-slate-800 text-xs font-mono text-slate-300 truncate" id="picker-current-path">
        /
      </div>

      <div id="picker-list" class="h-64 overflow-y-auto custom-scrollbar space-y-1 bg-slate-950/50 p-2 rounded-xl border border-slate-800/80 text-xs font-mono">
        <div class="text-slate-500 p-2 text-center">Loading...</div>
      </div>

      <div class="flex items-center justify-between pt-2 border-t border-slate-800">
        <button onclick="pickerNavigateUp()" class="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-300 text-xs rounded-lg border border-slate-700">
          ⬆️ Up One Level
        </button>
        <div class="flex gap-2">
          <button onclick="closeFilePicker()" class="px-4 py-2 bg-slate-800 hover:bg-slate-700 text-slate-300 text-xs font-medium rounded-xl">
            Cancel
          </button>
          <button onclick="confirmPickerSelection()" class="px-4 py-2 bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-bold text-xs rounded-xl shadow">
            Select This Path
          </button>
        </div>
      </div>
    </div>
  </div>

  <script>
    let currentTab = 'backup';
    let pickerTargetInputId = null;
    let pickerMode = 'both';
    let pickerCurrentDir = '';
    let pickerSelectedPath = '';

    window.addEventListener('DOMContentLoaded', () => {
      loadSavedSettings();
      onBackupProviderChange();
      onRestoreProviderChange();
      onMigrateProviderChange();
      onBackupModeChange();
      refreshBackupsList();
      initSSE();
    });

    function loadSavedSettings() {
      const get = (k, id) => {
        const v = localStorage.getItem(k);
        if (v && document.getElementById(id)) document.getElementById(id).value = v;
      };
      get('vercel_blob_token_backup', 'backup-token');
      get('vercel_blob_token_restore', 'restore-token');
      get('s3_backup_endpoint', 'backup-s3-endpoint');
      get('s3_backup_bucket', 'backup-s3-bucket');
      get('s3_backup_key', 'backup-s3-key');
      get('s3_backup_secret', 'backup-s3-secret');
      get('s3_backup_region', 'backup-s3-region');

      get('s3_restore_endpoint', 'restore-s3-endpoint');
      get('s3_restore_bucket', 'restore-s3-bucket');
      get('s3_restore_key', 'restore-s3-key');
      get('s3_restore_secret', 'restore-s3-secret');
      get('s3_restore_region', 'restore-s3-region');

      get('migrate_src_token', 'migrate-src-token');
      get('migrate_src_s3_endpoint', 'migrate-src-s3-endpoint');
      get('migrate_src_s3_bucket', 'migrate-src-s3-bucket');
      get('migrate_src_s3_key', 'migrate-src-s3-key');
      get('migrate_src_s3_secret', 'migrate-src-s3-secret');

      get('migrate_dst_token', 'migrate-dst-token');
      get('migrate_dst_s3_endpoint', 'migrate-dst-s3-endpoint');
      get('migrate_dst_s3_bucket', 'migrate-dst-s3-bucket');
      get('migrate_dst_s3_key', 'migrate-dst-s3-key');
      get('migrate_dst_s3_secret', 'migrate-dst-s3-secret');
    }

    function switchTab(tab) {
      currentTab = tab;
      ['backup', 'restore', 'migrate'].forEach(t => {
        const view = document.getElementById(`tab-${t}`);
        const btn = document.getElementById(`tab-btn-${t}`);
        if (t === tab) {
          view.classList.remove('hidden');
          const color = t === 'backup' ? 'bg-emerald-500' : (t === 'restore' ? 'bg-teal-500' : 'bg-indigo-500');
          btn.className = `flex items-center gap-2 px-3 sm:px-4 py-1.5 rounded-lg transition-all duration-200 ${color} text-slate-950 font-semibold shadow-md text-xs sm:text-sm`;
        } else {
          view.classList.add('hidden');
          btn.className = 'flex items-center gap-2 px-3 sm:px-4 py-1.5 rounded-lg transition-all duration-200 text-slate-400 hover:text-slate-200 text-xs sm:text-sm';
        }
      });
      if (tab === 'restore') refreshBackupsList();
    }

    function togglePassword(inputId) {
      const input = document.getElementById(inputId);
      input.type = input.type === 'password' ? 'text' : 'password';
    }

    function onBackupProviderChange() {
      const p = document.querySelector('input[name="backup-provider"]:checked').value;
      document.getElementById('backup-vercel-form').classList.toggle('hidden', p !== 'vercel');
      document.getElementById('backup-s3-form').classList.toggle('hidden', p !== 's3');
      onBackupModeChange();
    }

    function onRestoreProviderChange() {
      const p = document.querySelector('input[name="restore-provider"]:checked').value;
      document.getElementById('restore-vercel-form').classList.toggle('hidden', p !== 'vercel');
      document.getElementById('restore-s3-form').classList.toggle('hidden', p !== 's3');
      document.getElementById('restore-suffix-container').classList.toggle('hidden', p !== 'vercel');
    }

    function onMigrateProviderChange() {
      const srcP = document.querySelector('input[name="migrate-src-provider"]:checked').value;
      const dstP = document.querySelector('input[name="migrate-dst-provider"]:checked').value;
      document.getElementById('migrate-src-vercel-box').classList.toggle('hidden', srcP !== 'vercel');
      document.getElementById('migrate-src-s3-box').classList.toggle('hidden', srcP !== 's3');
      document.getElementById('migrate-dst-s3-box').classList.toggle('hidden', dstP !== 's3');
      document.getElementById('migrate-dst-vercel-box').classList.toggle('hidden', dstP !== 'vercel');
    }

    function onBackupModeChange() {
      const mode = document.querySelector('input[name="backup-mode"]:checked').value;
      const provider = document.querySelector('input[name="backup-provider"]:checked').value;
      const prefix = provider === 's3' ? 'railway_s3' : 'vercel_blob';
      const now = new Date();
      const pad = (n) => String(n).padStart(2, '0');
      const ts = `${now.getFullYear()}${pad(now.getMonth()+1)}${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
      
      const input = document.getElementById('backup-output-path');
      if (mode === 'zip') {
        input.value = `./backups/${prefix}_backup_${ts}.zip`;
      } else if (mode === 'files') {
        input.value = `./backups/${prefix}_files_${ts}`;
      } else {
        input.value = `./backups/${prefix}_backup_${ts}`;
      }
    }

    async function testVercelToken(tab) {
      const inputId = tab === 'backup' ? 'backup-token' : 'restore-token';
      const statusId = tab === 'backup' ? 'backup-auth-status' : 'restore-auth-status';
      const spinId = tab === 'backup' ? 'backup-test-spin' : 'restore-test-spin';
      const token = document.getElementById(inputId).value.trim();

      if (!token) {
        alert('Please enter a Vercel Blob token first.');
        return;
      }

      document.getElementById(spinId).classList.remove('hidden');
      const statusBadge = document.getElementById(statusId);
      statusBadge.innerText = 'Verifying...';
      statusBadge.className = 'text-xs font-mono px-2.5 py-1 rounded-full bg-yellow-500/20 text-yellow-300 border border-yellow-500/30';

      try {
        const res = await fetch('/api/token/verify', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ token })
        });
        const data = await res.json();
        if (data.valid) {
          statusBadge.innerText = '✅ Valid Token';
          statusBadge.className = 'text-xs font-mono px-2.5 py-1 rounded-full bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
          localStorage.setItem(`vercel_blob_token_${tab}`, token);
        } else {
          statusBadge.innerText = '❌ Invalid Token';
          statusBadge.className = 'text-xs font-mono px-2.5 py-1 rounded-full bg-red-500/20 text-red-300 border border-red-500/30';
          alert('Token error: ' + (data.error || 'Unauthorized'));
        }
      } catch (err) {
        statusBadge.innerText = '⚠️ Connection Error';
        statusBadge.className = 'text-xs font-mono px-2.5 py-1 rounded-full bg-red-500/20 text-red-300 border border-red-500/30';
      } finally {
        document.getElementById(spinId).classList.add('hidden');
      }
    }

    async function testS3Credentials(tab) {
      const prefix = tab === 'backup' ? 'backup-s3' : 'restore-s3';
      const statusId = tab === 'backup' ? 'backup-auth-status' : 'restore-auth-status';
      const spinId = tab === 'backup' ? 'backup-s3-test-spin' : 'restore-s3-test-spin';

      const endpoint = document.getElementById(`${prefix}-endpoint`).value.trim();
      const bucket = document.getElementById(`${prefix}-bucket`).value.trim();
      const key = document.getElementById(`${prefix}-key`).value.trim();
      const secret = document.getElementById(`${prefix}-secret`).value.trim();
      const region = document.getElementById(`${prefix}-region`).value.trim() || 'auto';

      if (!endpoint || !bucket || !key || !secret) {
        alert('Please fill in Endpoint, Bucket Name, Access Key, and Secret Key.');
        return;
      }

      document.getElementById(spinId).classList.remove('hidden');
      const statusBadge = document.getElementById(statusId);
      statusBadge.innerText = 'Verifying S3...';
      statusBadge.className = 'text-xs font-mono px-2.5 py-1 rounded-full bg-yellow-500/20 text-yellow-300 border border-yellow-500/30';

      try {
        const res = await fetch('/api/s3/verify', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            endpoint_url: endpoint,
            bucket_name: bucket,
            access_key_id: key,
            secret_access_key: secret,
            region: region
          })
        });
        const data = await res.json();
        if (data.valid) {
          statusBadge.innerText = `✅ Connected to '${data.bucket}'`;
          statusBadge.className = 'text-xs font-mono px-2.5 py-1 rounded-full bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
          localStorage.setItem(`s3_${tab}_endpoint`, endpoint);
          localStorage.setItem(`s3_${tab}_bucket`, bucket);
          localStorage.setItem(`s3_${tab}_key`, key);
          localStorage.setItem(`s3_${tab}_secret`, secret);
          localStorage.setItem(`s3_${tab}_region`, region);
        } else {
          statusBadge.innerText = '❌ S3 Error';
          statusBadge.className = 'text-xs font-mono px-2.5 py-1 rounded-full bg-red-500/20 text-red-300 border border-red-500/30';
          alert('S3 Error: ' + (data.error || 'Connection failed'));
        }
      } catch (err) {
        statusBadge.innerText = '⚠️ S3 Connection Error';
        statusBadge.className = 'text-xs font-mono px-2.5 py-1 rounded-full bg-red-500/20 text-red-300 border border-red-500/30';
      } finally {
        document.getElementById(spinId).classList.add('hidden');
      }
    }

    async function refreshBackupsList() {
      const container = document.getElementById('available-backups-list');
      container.innerHTML = '<div class="text-xs text-slate-500 p-3 text-center">Scanning backups...</div>';
      try {
        const res = await fetch('/api/backups');
        const data = await res.json();
        if (!data.backups || data.backups.length === 0) {
          container.innerHTML = '<div class="text-xs text-slate-500 p-4 border border-dashed border-slate-800 rounded-xl text-center">No existing backups found in ./backups. Create one using the Backup tab!</div>';
          return;
        }

        container.innerHTML = '';
        data.backups.forEach((b) => {
          const isZip = b.type === 'zip';
          const icon = isZip ? '🗜️' : '📁';
          const badgeColor = isZip ? 'bg-blue-500/10 text-blue-400 border-blue-500/20' : 'bg-emerald-500/10 text-emerald-400 border-emerald-500/20';
          
          const card = document.createElement('div');
          card.className = 'p-3 bg-slate-950/80 hover:bg-slate-900 border border-slate-800 hover:border-slate-700 rounded-xl flex items-center justify-between transition cursor-pointer group';
          card.onclick = () => {
            document.getElementById('restore-source-path').value = b.path;
            document.querySelectorAll('#available-backups-list > div').forEach(d => d.classList.remove('ring-1', 'ring-teal-500', 'border-teal-500'));
            card.classList.add('ring-1', 'ring-teal-500', 'border-teal-500');
          };

          card.innerHTML = `
            <div class="flex items-center gap-3">
              <span class="text-lg">${icon}</span>
              <div>
                <div class="text-xs font-bold text-slate-200 group-hover:text-teal-300 transition">${b.filename}</div>
                <div class="text-[10px] text-slate-500 font-mono">${b.relative_path}</div>
              </div>
            </div>
            <div class="text-right">
              <span class="text-[10px] font-mono font-semibold px-2 py-0.5 rounded border ${badgeColor}">${b.size_formatted}</span>
              <div class="text-[10px] text-slate-500 mt-1">${b.file_count} files</div>
            </div>
          `;
          container.appendChild(card);
        });
      } catch (err) {
        container.innerHTML = '<div class="text-xs text-red-400 p-2 text-center">Failed to load backups.</div>';
      }
    }

    async function startBackup() {
      const provider = document.querySelector('input[name="backup-provider"]:checked').value;
      const mode = document.querySelector('input[name="backup-mode"]:checked').value;
      const outputPath = document.getElementById('backup-output-path').value.trim();
      const concurrency = parseInt(document.getElementById('backup-concurrency').value, 10);
      const prefix = document.getElementById('backup-prefix').value.trim() || null;
      const skipMode = document.getElementById('backup-skip-mode').value;
      const dryRun = document.getElementById('backup-dryrun').checked;

      const payload = {
        provider,
        mode,
        output_dir: mode !== 'zip' ? outputPath : null,
        output_zip: mode !== 'files' ? outputPath : null,
        concurrency,
        prefix,
        skip_mode: skipMode,
        dry_run: dryRun,
      };

      if (provider === 'vercel') {
        const token = document.getElementById('backup-token').value.trim();
        if (!token) { alert('Please enter your Vercel Blob Token.'); return; }
        payload.token = token;
        localStorage.setItem('vercel_blob_token_backup', token);
      } else {
        const endpoint = document.getElementById('backup-s3-endpoint').value.trim();
        const bucket = document.getElementById('backup-s3-bucket').value.trim();
        const key = document.getElementById('backup-s3-key').value.trim();
        const secret = document.getElementById('backup-s3-secret').value.trim();
        const region = document.getElementById('backup-s3-region').value.trim() || 'auto';
        if (!endpoint || !bucket || !key || !secret) {
          alert('Please fill all S3/Railway connection details.'); return;
        }
        payload.s3_config = { endpoint_url: endpoint, bucket_name: bucket, access_key_id: key, secret_access_key: secret, region };
        localStorage.setItem('s3_backup_endpoint', endpoint);
        localStorage.setItem('s3_backup_bucket', bucket);
        localStorage.setItem('s3_backup_key', key);
        localStorage.setItem('s3_backup_secret', secret);
        localStorage.setItem('s3_backup_region', region);
      }

      try {
        const res = await fetch('/api/backup/start', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (!data.success) alert('Failed to start: ' + (data.error || 'Unknown error'));
      } catch (err) {
        alert('Error: ' + err);
      }
    }

    async function startRestore() {
      const provider = document.querySelector('input[name="restore-provider"]:checked').value;
      const source = document.getElementById('restore-source-path').value.trim();
      if (!source) {
        alert('Please select or specify a backup source.');
        return;
      }

      const cleanTarget = document.getElementById('restore-clean').checked;
      if (cleanTarget) {
        const confirm1 = confirm('⚠️ CRITICAL WARNING: You selected "Wipe destination store first".\\n\\nThis will PERMANENTLY DELETE all existing files before restoring!\\n\\nDo you wish to proceed?');
        if (!confirm1) return;
      }

      const concurrency = parseInt(document.getElementById('restore-concurrency').value, 10);
      const targetPrefix = document.getElementById('restore-target-prefix').value.trim() || null;
      const filterPrefix = document.getElementById('restore-filter-prefix').value.trim() || null;
      const skipMode = document.getElementById('restore-skip-mode').value;
      const addRandomSuffix = document.getElementById('restore-random-suffix').checked;
      const dryRun = document.getElementById('restore-dryrun').checked;

      const payload = {
        dest_provider: provider,
        source,
        concurrency,
        target_prefix: targetPrefix,
        filter_prefix: filterPrefix,
        skip_mode: skipMode,
        add_random_suffix: addRandomSuffix,
        clean_target: cleanTarget,
        dry_run: dryRun,
      };

      if (provider === 'vercel') {
        const token = document.getElementById('restore-token').value.trim();
        if (!token) { alert('Please enter your Destination Vercel Blob Token.'); return; }
        payload.token = token;
        localStorage.setItem('vercel_blob_token_restore', token);
      } else {
        const endpoint = document.getElementById('restore-s3-endpoint').value.trim();
        const bucket = document.getElementById('restore-s3-bucket').value.trim();
        const key = document.getElementById('restore-s3-key').value.trim();
        const secret = document.getElementById('restore-s3-secret').value.trim();
        const region = document.getElementById('restore-s3-region').value.trim() || 'auto';
        if (!endpoint || !bucket || !key || !secret) {
          alert('Please fill all destination S3 details.'); return;
        }
        payload.s3_config = { endpoint_url: endpoint, bucket_name: bucket, access_key_id: key, secret_access_key: secret, region };
        localStorage.setItem('s3_restore_endpoint', endpoint);
        localStorage.setItem('s3_restore_bucket', bucket);
        localStorage.setItem('s3_restore_key', key);
        localStorage.setItem('s3_restore_secret', secret);
        localStorage.setItem('s3_restore_region', region);
      }

      try {
        const res = await fetch('/api/restore/start', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (!data.success) alert('Failed to start: ' + (data.error || 'Unknown error'));
      } catch (err) {
        alert('Error: ' + err);
      }
    }

    async function startMigration() {
      const srcProvider = document.querySelector('input[name="migrate-src-provider"]:checked').value;
      const dstProvider = document.querySelector('input[name="migrate-dst-provider"]:checked').value;
      
      const cleanTarget = document.getElementById('migrate-clean').checked;
      if (cleanTarget) {
        const confirm1 = confirm('⚠️ WARNING: You selected "Wipe Target First". This will delete existing files in target destination! Continue?');
        if (!confirm1) return;
      }

      const payload = {
        source_provider: srcProvider,
        dest_provider: dstProvider,
        concurrency: parseInt(document.getElementById('migrate-concurrency').value, 10),
        target_prefix: document.getElementById('migrate-target-prefix').value.trim() || null,
        filter_prefix: document.getElementById('migrate-filter-prefix').value.trim() || null,
        skip_mode: document.getElementById('migrate-skip-mode').value,
        clean_target: cleanTarget,
        dry_run: document.getElementById('migrate-dryrun').checked,
      };

      if (srcProvider === 'vercel') {
        const token = document.getElementById('migrate-src-token').value.trim();
        if (!token) { alert('Please enter Source Vercel Token.'); return; }
        payload.source_token = token;
        localStorage.setItem('migrate_src_token', token);
      } else {
        const endpoint = document.getElementById('migrate-src-s3-endpoint').value.trim();
        const bucket = document.getElementById('migrate-src-s3-bucket').value.trim();
        const key = document.getElementById('migrate-src-s3-key').value.trim();
        const secret = document.getElementById('migrate-src-s3-secret').value.trim();
        if (!endpoint || !bucket || !key || !secret) { alert('Please fill all Source S3 fields.'); return; }
        payload.source_s3_config = { endpoint_url: endpoint, bucket_name: bucket, access_key_id: key, secret_access_key: secret, region: 'auto' };
        localStorage.setItem('migrate_src_s3_endpoint', endpoint);
        localStorage.setItem('migrate_src_s3_bucket', bucket);
        localStorage.setItem('migrate_src_s3_key', key);
        localStorage.setItem('migrate_src_s3_secret', secret);
      }

      if (dstProvider === 'vercel') {
        const token = document.getElementById('migrate-dst-token').value.trim();
        if (!token) { alert('Please enter Destination Vercel Token.'); return; }
        payload.dest_token = token;
        localStorage.setItem('migrate_dst_token', token);
      } else {
        const endpoint = document.getElementById('migrate-dst-s3-endpoint').value.trim();
        const bucket = document.getElementById('migrate-dst-s3-bucket').value.trim();
        const key = document.getElementById('migrate-dst-s3-key').value.trim();
        const secret = document.getElementById('migrate-dst-s3-secret').value.trim();
        if (!endpoint || !bucket || !key || !secret) { alert('Please fill all Destination S3 fields.'); return; }
        payload.dest_s3_config = { endpoint_url: endpoint, bucket_name: bucket, access_key_id: key, secret_access_key: secret, region: 'auto' };
        localStorage.setItem('migrate_dst_s3_endpoint', endpoint);
        localStorage.setItem('migrate_dst_s3_bucket', bucket);
        localStorage.setItem('migrate_dst_s3_key', key);
        localStorage.setItem('migrate_dst_s3_secret', secret);
      }

      try {
        const res = await fetch('/api/migrate/start', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (!data.success) alert('Failed to start migration: ' + (data.error || 'Unknown error'));
      } catch (err) {
        alert('Error: ' + err);
      }
    }

    async function cancelTask() {
      if (confirm('Are you sure you want to cancel the running operation?')) {
        try {
          await fetch('/api/task/cancel', { method: 'POST' });
        } catch (e) {}
      }
    }

    function clearLogs() {
      document.getElementById('console-logs').innerHTML = '<div class="text-slate-600 italic">Logs cleared.</div>';
    }

    function initSSE() {
      const eventSource = new EventSource('/api/events');
      eventSource.onmessage = (e) => {
        try {
          handleServerEvent(JSON.parse(e.data));
        } catch (err) {}
      };
      eventSource.onerror = () => setTimeout(initSSE, 3000);
    }

    function handleServerEvent(event) {
      const statusDot = document.getElementById('status-indicator-dot');
      const taskBadge = document.getElementById('task-badge');
      const backupStartBtn = document.getElementById('backup-start-btn');
      const backupCancelBtn = document.getElementById('backup-cancel-btn');
      const restoreStartBtn = document.getElementById('restore-start-btn');
      const restoreCancelBtn = document.getElementById('restore-cancel-btn');
      const migrateStartBtn = document.getElementById('migrate-start-btn');
      const migrateCancelBtn = document.getElementById('migrate-cancel-btn');

      if (event.type === 'status') {
        taskBadge.innerText = event.status.toUpperCase();
        if (event.status === 'running') {
          statusDot.className = 'h-3 w-3 rounded-full bg-emerald-400 animate-ping';
          taskBadge.className = 'text-xs font-mono px-2.5 py-0.5 rounded-full bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
          backupStartBtn.classList.add('opacity-50', 'pointer-events-none');
          backupCancelBtn.classList.remove('hidden');
          restoreStartBtn.classList.add('opacity-50', 'pointer-events-none');
          restoreCancelBtn.classList.remove('hidden');
          migrateStartBtn.classList.add('opacity-50', 'pointer-events-none');
          migrateCancelBtn.classList.remove('hidden');
        } else {
          statusDot.className = 'h-3 w-3 rounded-full bg-slate-600';
          taskBadge.className = 'text-xs font-mono px-2.5 py-0.5 rounded-full bg-slate-800 text-slate-400 border border-slate-700';
          backupStartBtn.classList.remove('opacity-50', 'pointer-events-none');
          backupCancelBtn.classList.add('hidden');
          restoreStartBtn.classList.remove('opacity-50', 'pointer-events-none');
          restoreCancelBtn.classList.add('hidden');
          migrateStartBtn.classList.remove('opacity-50', 'pointer-events-none');
          migrateCancelBtn.classList.add('hidden');
        }
      }

      if (event.type === 'stats') {
        const s = event.stats;
        document.getElementById('stat-percentage').innerText = `${s.percentage}%`;
        document.getElementById('progress-bar-fill').style.width = `${s.percentage}%`;
        document.getElementById('stat-bytes').innerText = `${formatBytes(s.completed_bytes)} / ${formatBytes(s.total_bytes)}`;
        
        let fileStatus = `${s.completed_files} / ${s.total_files}`;
        if (s.skipped_files > 0) {
          fileStatus += ` (${s.skipped_files} skipped)`;
        }
        document.getElementById('stat-files').innerText = fileStatus;
        document.getElementById('stat-speed').innerText = s.speed_formatted || '0 B/s';
        document.getElementById('stat-eta').innerText = s.eta_formatted || '--:--';
        document.getElementById('stat-elapsed').innerText = formatSeconds(s.elapsed_seconds);
        if (s.current_file) document.getElementById('stat-current-file').innerText = s.current_file;
      }

      if (event.type === 'log') {
        appendConsoleLog(event.log);
      }

      if (event.type === 'finished') {
        taskBadge.innerText = event.status.toUpperCase();
        if (event.status === 'completed') {
          statusDot.className = 'h-3 w-3 rounded-full bg-emerald-400';
          taskBadge.className = 'text-xs font-mono px-2.5 py-0.5 rounded-full bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
          refreshBackupsList();
        } else if (event.status === 'error') {
          statusDot.className = 'h-3 w-3 rounded-full bg-red-400';
          taskBadge.className = 'text-xs font-mono px-2.5 py-0.5 rounded-full bg-red-500/20 text-red-300 border border-red-500/30';
        } else if (event.status === 'cancelled') {
          statusDot.className = 'h-3 w-3 rounded-full bg-yellow-400';
          taskBadge.className = 'text-xs font-mono px-2.5 py-0.5 rounded-full bg-yellow-500/20 text-yellow-300 border border-yellow-500/30';
        }
        backupStartBtn.classList.remove('opacity-50', 'pointer-events-none');
        backupCancelBtn.classList.add('hidden');
        restoreStartBtn.classList.remove('opacity-50', 'pointer-events-none');
        restoreCancelBtn.classList.add('hidden');
        migrateStartBtn.classList.remove('opacity-50', 'pointer-events-none');
        migrateCancelBtn.classList.add('hidden');
      }
    }

    function appendConsoleLog(log) {
      const logsBox = document.getElementById('console-logs');
      const entry = document.createElement('div');
      let colorClass = 'text-slate-300';
      if (log.level === 'error') colorClass = 'text-red-400 font-semibold';
      else if (log.level === 'warning') colorClass = 'text-yellow-300';
      else if (log.level === 'success') colorClass = 'text-emerald-400 font-semibold';

      entry.className = `flex gap-2 leading-relaxed ${colorClass}`;
      entry.innerHTML = `<span class="text-slate-600 select-none">[${log.time}]</span> <span>${escapeHtml(log.message)}</span>`;
      logsBox.appendChild(entry);

      if (document.getElementById('autoscroll-toggle').checked) {
        logsBox.scrollTop = logsBox.scrollHeight;
      }
    }

    function escapeHtml(str) {
      return str.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    }

    function formatBytes(bytes) {
      if (!bytes || bytes === 0) return '0 B';
      const k = 1024;
      const sizes = ['B', 'KB', 'MB', 'GB'];
      const i = Math.floor(Math.log(bytes) / Math.log(k));
      return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
    }

    function formatSeconds(secs) {
      if (!secs || secs < 0) return '00m 00s';
      const m = Math.floor(secs / 60);
      const s = Math.floor(secs % 60);
      return `${String(m).padStart(2,'0')}m ${String(s).padStart(2,'0')}s`;
    }

    async function openFilePicker(targetInputId, mode) {
      pickerTargetInputId = targetInputId;
      pickerMode = mode;
      document.getElementById('picker-modal').classList.remove('hidden');
      await navigatePicker('');
    }

    function closeFilePicker() {
      document.getElementById('picker-modal').classList.add('hidden');
    }

    async function navigatePicker(dirPath) {
      pickerCurrentDir = dirPath;
      document.getElementById('picker-current-path').innerText = dirPath || 'Workspace Root';
      const listEl = document.getElementById('picker-list');
      listEl.innerHTML = '<div class="text-slate-500 p-2 text-center">Loading...</div>';

      try {
        const res = await fetch(`/api/browse?dir=${encodeURIComponent(dirPath)}&mode=${pickerMode}`);
        const data = await res.json();
        listEl.innerHTML = '';

        if (data.parent !== null) {
          const upRow = document.createElement('div');
          upRow.className = 'p-2 hover:bg-slate-800 rounded-lg cursor-pointer text-slate-400 flex items-center gap-2';
          upRow.innerHTML = '<span>📁</span> <span>.. (Parent Directory)</span>';
          upRow.onclick = () => navigatePicker(data.parent);
          listEl.appendChild(upRow);
        }

        if (data.items.length === 0) {
          listEl.innerHTML += '<div class="text-slate-600 p-3 text-center">No files or folders here.</div>';
          return;
        }

        data.items.forEach(item => {
          const row = document.createElement('div');
          row.className = 'p-2 hover:bg-slate-800 rounded-lg cursor-pointer text-slate-200 flex items-center justify-between transition group';
          const icon = item.is_dir ? '📁' : '🗜️';
          row.innerHTML = `
            <div class="flex items-center gap-2 truncate">
              <span>${icon}</span>
              <span class="truncate">${item.name}</span>
            </div>
            <span class="text-[10px] text-slate-500 font-mono">${item.size_formatted || ''}</span>
          `;
          row.onclick = () => {
            if (item.is_dir) {
              navigatePicker(item.path);
            } else {
              pickerSelectedPath = item.path;
              document.querySelectorAll('#picker-list > div').forEach(d => d.classList.remove('bg-emerald-950/40', 'border', 'border-emerald-500'));
              row.classList.add('bg-emerald-950/40', 'border', 'border-emerald-500');
            }
          };
          listEl.appendChild(row);
        });
      } catch (err) {
        listEl.innerHTML = '<div class="text-red-400 p-2 text-center">Error browsing directory.</div>';
      }
    }

    function pickerNavigateUp() {
      const up = pickerCurrentDir ? pickerCurrentDir.split('/').slice(0, -1).join('/') : '';
      navigatePicker(up);
    }

    function confirmPickerSelection() {
      const finalPath = pickerSelectedPath || pickerCurrentDir;
      if (pickerTargetInputId && finalPath) {
        document.getElementById(pickerTargetInputId).value = finalPath;
      }
      closeFilePicker();
    }
  </script>
</body>
</html>
"""


# =============================================================================
# HTTP REQUEST HANDLER
# =============================================================================
class VercelBlobUIHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def send_json(self, data: Dict[str, Any], status: int = 200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()

            snapshot = task_mgr.get_snapshot()
            self.wfile.write(f"data: {json.dumps({'type': 'status', 'status': snapshot['status'], 'task_type': snapshot['task_type']})}\n\n".encode("utf-8"))
            self.wfile.write(f"data: {json.dumps({'type': 'stats', 'stats': snapshot['stats']})}\n\n".encode("utf-8"))
            for log in snapshot["logs"]:
                self.wfile.write(f"data: {json.dumps({'type': 'log', 'log': log})}\n\n".encode("utf-8"))
            self.wfile.flush()

            q = threading.Event()
            lock = threading.Lock()
            pending_messages = []

            def listener(msg_str):
                with lock:
                    pending_messages.append(msg_str)
                    q.set()

            task_mgr.subscribe(listener)
            try:
                while True:
                    q.wait(timeout=1.0)
                    with lock:
                        messages = list(pending_messages)
                        pending_messages.clear()
                        q.clear()

                    for m in messages:
                        self.wfile.write(f"data: {m}\n\n".encode("utf-8"))

                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except Exception:
                pass
            finally:
                task_mgr.unsubscribe(listener)
            return

        if path == "/api/status":
            self.send_json(task_mgr.get_snapshot())
            return

        if path == "/api/backups":
            self.send_json({"success": True, "backups": list_available_backups()})
            return

        if path == "/api/browse":
            target_dir = query.get("dir", [""])[0]
            if not target_dir:
                target_dir = os.getcwd()
            else:
                target_dir = os.path.abspath(target_dir)

            if not os.path.isdir(target_dir):
                target_dir = os.getcwd()

            items = []
            try:
                for entry in sorted(os.listdir(target_dir)):
                    if entry.startswith(".") and entry != "..":
                        continue
                    full_p = os.path.join(target_dir, entry)
                    is_d = os.path.isdir(full_p)
                    is_zip = entry.endswith(".zip")
                    if is_d or is_zip:
                        sz = os.path.getsize(full_p) if not is_d else 0
                        items.append({
                            "name": entry,
                            "path": full_p,
                            "is_dir": is_d,
                            "size_bytes": sz,
                            "size_formatted": format_bytes(sz) if not is_d else "",
                        })
            except Exception:
                pass

            parent = os.path.dirname(target_dir) if target_dir != "/" else None
            self.send_json({
                "current": target_dir,
                "parent": parent,
                "items": items,
            })
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception:
            data = {}

        if path == "/api/token/verify":
            token = data.get("token", "").strip()
            if not token:
                self.send_json({"valid": False, "error": "No token provided"})
                return
            client = VercelBlobClient(token)
            self.send_json(client.test_connection())
            return

        if path == "/api/s3/verify":
            endpoint = data.get("endpoint_url", "").strip()
            bucket = data.get("bucket_name", "").strip()
            key = data.get("access_key_id", "").strip()
            secret = data.get("secret_access_key", "").strip()
            region = data.get("region", "auto").strip() or "auto"
            if not endpoint or not bucket or not key or not secret:
                self.send_json({"valid": False, "error": "Missing required S3 credentials"})
                return
            client = S3Client(endpoint_url=endpoint, access_key_id=key, secret_access_key=secret, bucket_name=bucket, region=region)
            self.send_json(client.test_connection())
            return

        if path == "/api/task/cancel":
            task_mgr.cancel_current_task()
            self.send_json({"success": True})
            return

        if path == "/api/backup/start":
            provider = data.get("provider", "vercel")
            token = data.get("token", "").strip() if provider == "vercel" else None
            s3_config = data.get("s3_config") if provider == "s3" else None

            if provider == "vercel" and not token:
                self.send_json({"success": False, "error": "Vercel Token is required"}, 400)
                return
            if provider == "s3" and not s3_config:
                self.send_json({"success": False, "error": "S3 Configuration is required"}, 400)
                return

            if not task_mgr.start_task("backup"):
                self.send_json({"success": False, "error": "Another task is already running"}, 409)
                return

            skip_mode = data.get("skip_mode")
            if not skip_mode:
                skip_mode = "smart" if data.get("skip_existing", True) else "overwrite"

            def run_backup_worker():
                try:
                    res = perform_backup(
                        provider=provider,
                        token=token,
                        s3_config=s3_config,
                        mode=data.get("mode", "zip"),
                        output_dir=data.get("output_dir"),
                        output_zip=data.get("output_zip"),
                        concurrency=data.get("concurrency", 8),
                        prefix=data.get("prefix"),
                        skip_mode=skip_mode,
                        dry_run=data.get("dry_run", False),
                        progress_callback=task_mgr.update_stats,
                        log_callback=task_mgr.add_log,
                        cancel_event=task_mgr.cancel_event,
                    )
                    task_mgr.finish_task(res.get("success", False), result=res, error=res.get("error"))
                except Exception as e:
                    task_mgr.add_log(f"Fatal error: {e}", "error")
                    task_mgr.finish_task(False, error=str(e))

            t = threading.Thread(target=run_backup_worker, daemon=True)
            t.start()
            self.send_json({"success": True})
            return

        if path == "/api/restore/start":
            dest_provider = data.get("dest_provider", "vercel")
            token = data.get("token", "").strip() if dest_provider == "vercel" else None
            s3_config = data.get("s3_config") if dest_provider == "s3" else None
            source = data.get("source", "").strip()

            if not source:
                self.send_json({"success": False, "error": "Source path is required"}, 400)
                return

            if dest_provider == "vercel" and not token:
                self.send_json({"success": False, "error": "Destination Vercel Token is required"}, 400)
                return
            if dest_provider == "s3" and not s3_config:
                self.send_json({"success": False, "error": "Destination S3 Configuration is required"}, 400)
                return

            if not task_mgr.start_task("restore"):
                self.send_json({"success": False, "error": "Another task is already running"}, 409)
                return

            skip_mode = data.get("skip_mode")
            if not skip_mode:
                skip_mode = "smart" if data.get("skip_existing", True) else "overwrite"

            def run_restore_worker():
                try:
                    res = perform_restore(
                        dest_provider=dest_provider,
                        token=token,
                        s3_config=s3_config,
                        source=source,
                        concurrency=data.get("concurrency", 8),
                        target_prefix=data.get("target_prefix"),
                        filter_prefix=data.get("filter_prefix"),
                        skip_mode=skip_mode,
                        add_random_suffix=data.get("add_random_suffix", False),
                        clean_target=data.get("clean_target", False),
                        dry_run=data.get("dry_run", False),
                        progress_callback=task_mgr.update_stats,
                        log_callback=task_mgr.add_log,
                        cancel_event=task_mgr.cancel_event,
                    )
                    task_mgr.finish_task(res.get("success", False), result=res, error=res.get("error"))
                except Exception as e:
                    task_mgr.add_log(f"Fatal error: {e}", "error")
                    task_mgr.finish_task(False, error=str(e))

            t = threading.Thread(target=run_restore_worker, daemon=True)
            t.start()
            self.send_json({"success": True})
            return

        if path == "/api/migrate/start":
            source_provider = data.get("source_provider", "vercel")
            dest_provider = data.get("dest_provider", "s3")

            if not task_mgr.start_task("migrate"):
                self.send_json({"success": False, "error": "Another task is already running"}, 409)
                return

            skip_mode = data.get("skip_mode")
            if not skip_mode:
                skip_mode = "smart" if data.get("skip_existing", True) else "overwrite"

            def run_migrate_worker():
                try:
                    res = perform_migration(
                        source_provider=source_provider,
                        source_token=data.get("source_token"),
                        source_s3_config=data.get("source_s3_config"),
                        dest_provider=dest_provider,
                        dest_token=data.get("dest_token"),
                        dest_s3_config=data.get("dest_s3_config"),
                        concurrency=data.get("concurrency", 8),
                        target_prefix=data.get("target_prefix"),
                        filter_prefix=data.get("filter_prefix"),
                        skip_mode=skip_mode,
                        clean_target=data.get("clean_target", False),
                        dry_run=data.get("dry_run", False),
                        progress_callback=task_mgr.update_stats,
                        log_callback=task_mgr.add_log,
                        cancel_event=task_mgr.cancel_event,
                    )
                    task_mgr.finish_task(res.get("success", False), result=res, error=res.get("error"))
                except Exception as e:
                    task_mgr.add_log(f"Fatal error: {e}", "error")
                    task_mgr.finish_task(False, error=str(e))

            t = threading.Thread(target=run_migrate_worker, daemon=True)
            t.start()
            self.send_json({"success": True})
            return

        self.send_response(404)
        self.end_headers()


def start_server(port: int = PORT, host: str = DEFAULT_HOST, open_browser: bool = True):
    actual_port = port
    for p in range(port, port + 20):
        try:
            httpd = socketserver.ThreadingTCPServer((host, p), VercelBlobUIHandler)
            actual_port = p
            break
        except OSError:
            continue
    else:
        print(f"❌ Error: Unable to bind to ports {port}-{port+20}", file=sys.stderr)
        sys.exit(1)

    url = f"http://{host}:{actual_port}"
    print("=" * 72)
    print("  🚀 VERCEL BLOB & RAILWAY S3 STUDIO (WEB UI)")
    print("=" * 72)
    print(f"🌐 Dashboard URL : {url}")
    print("✨ Features      : Backup Tab, Restore Tab, Direct Cloud Migration,")
    print("                   Incremental Sync (Skip Identical / Update New),")
    print("                   Railway S3 / Tigris Support, Vercel Blob API,")
    print("                   Local Directory Browser, Live Telemetry Monitor.")
    print("🛑 To Stop       : Press Ctrl + C in this terminal.")
    print("=" * 72)

    if open_browser:
        def _open():
            time.sleep(0.6)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Server stopped.")
        sys.exit(0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Start Storage Studio Web UI")
    parser.add_argument("--port", "-p", type=int, default=PORT, help=f"Server port (default: {PORT})")
    parser.add_argument("--host", "-H", type=str, default=DEFAULT_HOST, help=f"Server host (default: {DEFAULT_HOST})")
    parser.add_argument("--no-browser", action="store_true", help="Do not automatically open browser")
    args = parser.parse_args()

    start_server(port=args.port, host=args.host, open_browser=not args.no_browser)

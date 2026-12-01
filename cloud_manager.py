"""Azure Blob Storage integration for SecureFlow.

This module provides a minimal, UI-agnostic bridge between the vault and
Azure Blob Storage using a container-scoped SAS token over HTTPS.
"""
from __future__ import annotations

import io
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import List, Optional

from dotenv import load_dotenv


class CloudManagerError(Exception):
    """Raised when cloud operations fail in a user-visible way."""


logger = logging.getLogger(__name__)


class CloudManager:
    """Simple Azure Blob Storage interface for SecureFlow (SAS-authenticated)."""

    def __init__(self) -> None:
        load_dotenv(override=True)

        sas_url = (os.getenv("AZURE_BLOB_SAS_URL") or "").strip()
        account = (os.getenv("AZURE_STORAGE_ACCOUNT") or "").strip()
        container = (os.getenv("AZURE_CONTAINER_NAME") or "").strip()
        sas_token = (os.getenv("AZURE_SAS_TOKEN") or "").strip().lstrip("?")

        if sas_url and not (account and container and sas_token):
            parsed = urllib.parse.urlparse(sas_url)
            host_parts = parsed.netloc.split(".")
            if host_parts:
                account = account or host_parts[0]
            path_parts = [p for p in parsed.path.split("/") if p]
            if path_parts:
                container = container or path_parts[0]
            if parsed.query:
                sas_token = sas_token or parsed.query.lstrip("?")

        if not account or not container or not sas_token:
            logger.error("Missing Azure Blob Storage credentials in .env")
            raise CloudManagerError(
                "Azure cloud config missing. Set AZURE_STORAGE_ACCOUNT, "
                "AZURE_CONTAINER_NAME, and AZURE_SAS_TOKEN in .env."
            )

        self._account = account
        self._bucket = container  # kept as _bucket for compatibility
        self._sas_token = sas_token
        self._base_url = f"https://{self._account}.blob.core.windows.net/{self._bucket}"

    @property
    def bucket(self) -> str:
        """Return the Azure Blob container name."""
        return self._bucket

    def _sanitize_key(self, raw_key: str) -> str:
        # Replace any character outside A-Z a-z 0-9 . _ - with underscore
        # so blob names stay clean and consistent across desktop and mobile.
        key = re.sub(r"[^A-Za-z0-9._-]", "_", raw_key)
        if key != raw_key:
            logger.info("Blob name sanitised: '%s' -> '%s'", raw_key, key)
        return key

    def _blob_url(self, object_name: str) -> str:
        encoded = urllib.parse.quote(object_name, safe="")
        return f"{self._base_url}/{encoded}?{self._sas_token}"

    def _list_url(self, marker: Optional[str] = None) -> str:
        url = f"{self._base_url}?restype=container&comp=list&{self._sas_token}"
        if marker:
            url += f"&marker={urllib.parse.quote(marker, safe='')}"
        return url

    @staticmethod
    def _format_http_error(exc: urllib.error.HTTPError) -> str:
        try:
            body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            body = ""
        msg_match = re.search(r"<Message>([^<]+)</Message>", body)
        detail = msg_match.group(1).splitlines()[0] if msg_match else (body[:200] or exc.reason)
        return f"HTTP {exc.code}: {detail}"

    def upload_vault_file(
        self,
        local_filepath: str,
        object_name: Optional[str] = None,
        delete_local: bool = False,
    ) -> None:
        """Upload a local .enc file to Azure Blob Storage."""
        if not os.path.isfile(local_filepath):
            raise CloudManagerError(f"Local file not found: {local_filepath}")

        raw_key = object_name or os.path.basename(local_filepath)
        with open(local_filepath, "rb") as f:
            data = f.read()

        self.upload_vault_bytes(data, raw_key)

        if delete_local:
            try:
                os.remove(local_filepath)
            except OSError as exc:
                logger.exception("Local delete failed after upload")
                raise CloudManagerError(f"Upload succeeded, but delete failed: {exc}") from exc

    def upload_vault_bytes(self, data: bytes, object_name: str) -> None:
        """Upload encrypted bytes directly to Azure Blob Storage without writing to disk."""
        key = self._sanitize_key(object_name)
        req = urllib.request.Request(
            self._blob_url(key),
            data=data,
            method="PUT",
            headers={
                "x-ms-blob-type": "BlockBlob",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(data)),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                if resp.status not in (200, 201):
                    raise CloudManagerError(f"Upload failed with HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            logger.exception("Azure Blob upload failed")
            raise CloudManagerError(f"Upload failed: {self._format_http_error(exc)}") from exc
        except urllib.error.URLError as exc:
            logger.exception("Azure Blob network error during upload")
            raise CloudManagerError(f"Upload failed: {exc.reason}") from exc

    def get_vault_inventory(self) -> List[str]:
        """Return a sorted list of blob names currently in the Azure container."""
        keys: List[str] = []
        marker: Optional[str] = None

        try:
            while True:
                req = urllib.request.Request(self._list_url(marker), method="GET")
                with urllib.request.urlopen(req, timeout=30) as resp:
                    xml_bytes = resp.read()

                root = ET.fromstring(xml_bytes)
                for blob in root.findall("./Blobs/Blob"):
                    name_el = blob.find("Name")
                    if name_el is not None and name_el.text:
                        keys.append(name_el.text)

                next_marker_el = root.find("NextMarker")
                if next_marker_el is not None and next_marker_el.text:
                    marker = next_marker_el.text
                else:
                    break
        except urllib.error.HTTPError as exc:
            logger.exception("Azure Blob list failed")
            raise CloudManagerError(f"Unable to list container: {self._format_http_error(exc)}") from exc
        except urllib.error.URLError as exc:
            logger.exception("Azure Blob network error during list")
            raise CloudManagerError(f"Unable to list container: {exc.reason}") from exc
        except ET.ParseError as exc:
            logger.exception("Failed to parse Azure list response")
            raise CloudManagerError(f"Invalid response from Azure: {exc}") from exc

        return sorted(keys)

    def download_to_buffer(self, object_name: str) -> io.BytesIO:
        """Download a blob directly into a RAM buffer (no disk writes)."""
        req = urllib.request.Request(self._blob_url(object_name), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
        except urllib.error.HTTPError as exc:
            logger.exception("Azure Blob download failed")
            raise CloudManagerError(f"Download failed: {self._format_http_error(exc)}") from exc
        except urllib.error.URLError as exc:
            logger.exception("Azure Blob network error during download")
            raise CloudManagerError(f"Download failed: {exc.reason}") from exc

        buffer = io.BytesIO(data)
        buffer.seek(0)
        return buffer

    def delete_vault_file(self, object_name: str) -> None:
        """Delete a blob from Azure Blob Storage."""
        req = urllib.request.Request(self._blob_url(object_name), method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status not in (200, 202, 204):
                    raise CloudManagerError(f"Delete failed with HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            logger.exception("Azure Blob delete failed")
            raise CloudManagerError(f"Delete failed: {self._format_http_error(exc)}") from exc
        except urllib.error.URLError as exc:
            logger.exception("Azure Blob network error during delete")
            raise CloudManagerError(f"Delete failed: {exc.reason}") from exc

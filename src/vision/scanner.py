"""Malware scanning contracts and offline/ClamAV implementations."""

import hashlib
import re
import socket
from datetime import datetime, timezone
from enum import Enum
from typing import Protocol

from pydantic import BaseModel

from src.common.config import AppSettings, settings


class MalwareScanStatus(str, Enum):
    CLEAN = "CLEAN"
    INFECTED = "INFECTED"
    SCAN_ERROR = "SCAN_ERROR"
    UNAVAILABLE = "UNAVAILABLE"


class MalwareScanResult(BaseModel):
    status: MalwareScanStatus
    scanner_id: str
    scanner_version: str
    threat_name: str | None = None
    sha256_checksum: str
    scanned_at: datetime


class MalwareScanner(Protocol):
    def scan(
        self, content: bytes, *, filename: str, content_type: str
    ) -> MalwareScanResult: ...


_SIGNATURES = (
    (b"%PDF-", "application/pdf", {".pdf"}),
    (b"\x89PNG\r\n\x1a\n", "image/png", {".png"}),
    (b"\xff\xd8\xff", "image/jpeg", {".jpg", ".jpeg"}),
)
_EICAR = re.compile(
    rb"X5O!P%@AP\[4\\PZX54\(P\^\)7CC\)7\}\$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!\$H\+H\*",
    re.IGNORECASE,
)
_ACTIVE_PDF_ACTION = re.compile(rb"/(?:JavaScript|JS|Launch)\b", re.IGNORECASE)
_EMBEDDED_EXECUTABLE = re.compile(
    rb"/(?:EmbeddedFile|OpenAction)\b[\s\S]{0,1024}"
    rb"(?:/JavaScript\b|/JS\b|/Launch\b|/Win\b|/Unix\b|javascript:)",
    re.IGNORECASE,
)


def _checksum(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _signature(content: bytes) -> tuple[str, set[str]] | None:
    for magic, content_type, extensions in _SIGNATURES:
        if content.startswith(magic):
            return content_type, extensions
    return None


class BuiltinHeuristicScanner:
    scanner_id = "builtin-heuristic"
    scanner_version = "1"

    def scan(
        self, content: bytes, *, filename: str, content_type: str
    ) -> MalwareScanResult:
        checksum = _checksum(content)
        detected = _signature(content)
        threat_name: str | None = None
        if detected is None or content_type != detected[0]:
            threat_name = "file_type_mismatch"
        else:
            extension = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
            if extension not in detected[1]:
                threat_name = "file_extension_mismatch"
            elif _EICAR.search(content):
                threat_name = "EICAR-Test-File"
            elif detected[0] == "application/pdf" and (
                _ACTIVE_PDF_ACTION.search(content) or _EMBEDDED_EXECUTABLE.search(content)
            ):
                threat_name = "suspicious_pdf_active_content"

        return MalwareScanResult(
            status=MalwareScanStatus.INFECTED if threat_name else MalwareScanStatus.CLEAN,
            scanner_id=self.scanner_id,
            scanner_version=self.scanner_version,
            threat_name=threat_name,
            sha256_checksum=checksum,
            scanned_at=datetime.now(timezone.utc),
        )


class ClamAVScanner:
    scanner_id = "clamav"
    scanner_version = "tcp-instream-v1"

    def __init__(self, host: str, port: int = 3310, timeout_seconds: float = 10.0):
        self._host = host
        self._port = port
        self._timeout_seconds = timeout_seconds

    def health_check(self) -> bool:
        timeout = min(self._timeout_seconds, 2.0)
        try:
            with socket.create_connection((self._host, self._port), timeout=timeout) as connection:
                connection.settimeout(timeout)
                connection.sendall(b"PING\n")
                return connection.recv(16).strip() == b"PONG"
        except (OSError, TimeoutError):
            return False

    def scan(
        self, content: bytes, *, filename: str, content_type: str
    ) -> MalwareScanResult:
        checksum = _checksum(content)
        metadata_check = BuiltinHeuristicScanner().scan(
            content, filename=filename, content_type=content_type
        )
        if metadata_check.status == MalwareScanStatus.INFECTED:
            return metadata_check.model_copy(
                update={
                    "scanner_id": self.scanner_id,
                    "scanner_version": self.scanner_version,
                }
            )

        scanned_at = datetime.now(timezone.utc)
        try:
            with socket.create_connection(
                (self._host, self._port), timeout=self._timeout_seconds
            ) as connection:
                connection.settimeout(self._timeout_seconds)
                connection.sendall(b"zINSTREAM\0")
                for offset in range(0, len(content), 64 * 1024):
                    chunk = content[offset : offset + 64 * 1024]
                    connection.sendall(len(chunk).to_bytes(4, "big") + chunk)
                connection.sendall(b"\0\0\0\0")
                response = bytearray()
                while len(response) <= 4096:
                    part = connection.recv(1024)
                    if not part:
                        break
                    response.extend(part)
                    if b"\0" in part:
                        break
        except (OSError, TimeoutError):
            return MalwareScanResult(
                status=MalwareScanStatus.UNAVAILABLE,
                scanner_id=self.scanner_id,
                scanner_version=self.scanner_version,
                sha256_checksum=checksum,
                scanned_at=scanned_at,
            )

        message = bytes(response).rstrip(b"\0").decode("utf-8", errors="replace")
        if message.endswith(": OK"):
            status, threat_name = MalwareScanStatus.CLEAN, None
        elif message.endswith(" FOUND"):
            status = MalwareScanStatus.INFECTED
            threat_name = message.rsplit(": ", 1)[-1].removesuffix(" FOUND")
        else:
            status, threat_name = MalwareScanStatus.SCAN_ERROR, None
        return MalwareScanResult(
            status=status,
            scanner_id=self.scanner_id,
            scanner_version=self.scanner_version,
            threat_name=threat_name,
            sha256_checksum=checksum,
            scanned_at=scanned_at,
        )


class UnavailableMalwareScanner:
    scanner_id = "unconfigured"
    scanner_version = "none"

    def scan(
        self, content: bytes, *, filename: str, content_type: str
    ) -> MalwareScanResult:
        return MalwareScanResult(
            status=MalwareScanStatus.UNAVAILABLE,
            scanner_id=self.scanner_id,
            scanner_version=self.scanner_version,
            sha256_checksum=_checksum(content),
            scanned_at=datetime.now(timezone.utc),
        )


def create_malware_scanner(cfg: AppSettings | None = None) -> MalwareScanner:
    cfg = cfg or settings
    if cfg.clamav_host:
        return ClamAVScanner(
            cfg.clamav_host, cfg.clamav_port, cfg.clamav_timeout_seconds
        )
    if cfg.environment in {"development", "test"}:
        return BuiltinHeuristicScanner()
    return UnavailableMalwareScanner()


def detect_content_type(content: bytes) -> str | None:
    detected = _signature(content)
    return detected[0] if detected else None

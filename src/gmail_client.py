"""Gmail IMAP client for fetching KKP Dime! Confirmation Note and Monthly Statement PDFs.

Uses a two-phase IMAP fetch to minimize bandwidth:
1. Fetch headers only via ``BODY.PEEK[HEADER.FIELDS (SUBJECT MESSAGE-ID DATE)]``.
2. Filter by subject + optional ``skip_message_ids`` check.
3. Download full ``(RFC822)`` payloads ONLY for matching unprocessed emails.
"""

from __future__ import annotations

import email
import hashlib
import imaplib
from collections.abc import Callable, Container, Iterator
from dataclasses import dataclass
from datetime import date
from email.header import decode_header

from src.config import (
    DEFAULT_DIME_SENDER, DEFAULT_GMAIL_IMAP_HOST, DEFAULT_GMAIL_IMAP_PORT,
    DEFAULT_GMAIL_MAILBOX, Config,
)

CONFIRMATION_SUBJECT_KEYWORDS = ("confirmation note", "ใบยืนยันการซื้อขาย")
MONTHLY_STATEMENT_SUBJECT_KEYWORDS = ("monthly statement", "สรุปข้อมูลการลงทุน")
HEADER_FETCH_QUERY = "(BODY.PEEK[HEADER.FIELDS (SUBJECT MESSAGE-ID DATE)])"

_IMAP_MONTHS = (
    "",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


@dataclass(frozen=True)
class PdfAttachment:
    """Raw PDF attachment extracted from an email message."""

    filename: str
    data: bytes


@dataclass(frozen=True)
class ConfirmationEmail:
    """Decoded Dime! email (Confirmation Note or Monthly Statement) with PDF attachments."""

    message_id: str
    subject: str
    date: str | None
    attachments: tuple[PdfAttachment, ...]


DimeEmail = ConfirmationEmail


def format_imap_since(since: str | date) -> str:
    """Convert an ISO YYYY-MM-DD string or date to IMAP DD-Mon-YYYY format."""
    parsed = date.fromisoformat(since) if isinstance(since, str) else since
    return f"{parsed.day:02d}-{_IMAP_MONTHS[parsed.month]}-{parsed.year}"


def decode_mime_header(raw_value: str | None) -> str:
    """Decode RFC 2047 MIME-encoded headers (including UTF-8 Thai subjects)."""
    if not raw_value:
        return ""

    parts: list[str] = []
    for chunk, charset in decode_header(raw_value):
        if isinstance(chunk, bytes):
            encoding = charset or "utf-8"
            try:
                parts.append(chunk.decode(encoding, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def is_confirmation_subject(subject: str) -> bool:
    """Return True if decoded subject matches Dime! Confirmation Note filters."""
    lowered = subject.lower()
    return any(keyword in lowered for keyword in CONFIRMATION_SUBJECT_KEYWORDS)


def is_monthly_statement_subject(subject: str) -> bool:
    """Return True if decoded subject matches Dime! Monthly Statement filters."""
    lowered = subject.lower()
    return any(keyword in lowered for keyword in MONTHLY_STATEMENT_SUBJECT_KEYWORDS)


def _extract_fetch_bytes(msg_data: list[object] | None) -> bytes | None:
    if not msg_data:
        return None
    for item in msg_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def _should_skip_message(
    message_id: str,
    skip_message_ids: Callable[[str], bool] | Container[str] | None,
) -> bool:
    if skip_message_ids is None or not message_id:
        return False
    if callable(skip_message_ids):
        return bool(skip_message_ids(message_id))
    return message_id in skip_message_ids


def _parse_dime_email(
    raw_bytes: bytes,
    *,
    subject_predicate: Callable[[str], bool],
) -> ConfirmationEmail | None:
    msg = email.message_from_bytes(raw_bytes)
    subject = decode_mime_header(msg.get("Subject"))
    if not subject_predicate(subject):
        return None

    raw_message_id = decode_mime_header(msg.get("Message-ID"))
    if raw_message_id:
        message_id = raw_message_id
    else:
        digest = hashlib.sha256(raw_bytes).hexdigest()
        message_id = f"<sha256:{digest}@dime.local>"

    date_header = decode_mime_header(msg.get("Date")) or None

    attachments: list[PdfAttachment] = []
    pdf_index = 1
    for part in msg.walk():
        if part.is_multipart():
            continue

        raw_filename = part.get_filename()
        filename = decode_mime_header(raw_filename) if raw_filename else ""
        content_type = (part.get_content_type() or "").lower()

        is_pdf = filename.lower().endswith(".pdf") or content_type == "application/pdf"
        if not is_pdf:
            continue

        payload = part.get_payload(decode=True)
        if not payload:
            continue

        attachments.append(
            PdfAttachment(
                filename=filename or f"attachment_{pdf_index}.pdf",
                data=bytes(payload),
            )
        )
        pdf_index += 1

    return ConfirmationEmail(
        message_id=message_id,
        subject=subject,
        date=date_header,
        attachments=tuple(attachments),
    )


def parse_confirmation_email(raw_bytes: bytes) -> ConfirmationEmail | None:
    """Parse raw RFC822 email bytes into a ConfirmationEmail if subject matches."""
    return _parse_dime_email(raw_bytes, subject_predicate=is_confirmation_subject)


def parse_monthly_statement_email(raw_bytes: bytes) -> ConfirmationEmail | None:
    """Parse raw RFC822 email bytes into a DimeEmail if subject matches Monthly Statement."""
    return _parse_dime_email(raw_bytes, subject_predicate=is_monthly_statement_subject)


class GmailClient:
    """Read-only Gmail IMAP client for fetching Dime! Confirmation Note and Statement PDFs."""

    def __init__(
        self,
        email_address: str,
        app_password: str,
        *,
        host: str = DEFAULT_GMAIL_IMAP_HOST,
        port: int = DEFAULT_GMAIL_IMAP_PORT,
        imap_factory: Callable[..., imaplib.IMAP4_SSL] | None = None,
    ) -> None:
        self.email_address = email_address.strip()
        self.app_password = app_password.strip()
        self.host = host
        self.port = port
        self._imap_factory = imap_factory
        self._conn: imaplib.IMAP4_SSL | None = None

    @classmethod
    def from_config(cls, config: Config) -> GmailClient:
        return cls(
            config.gmail_address, config.gmail_app_password,
            host=config.gmail_imap_host, port=config.gmail_imap_port,
        )

    def connect(self) -> None:
        if not self.email_address or not self.app_password:
            raise ValueError(
                "Missing Gmail credentials: set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in .env."
            )
        factory = self._imap_factory or imaplib.IMAP4_SSL
        conn = factory(self.host, self.port)
        conn.login(self.email_address, self.app_password)
        self._conn = conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.logout()
            finally:
                self._conn = None

    def __enter__(self) -> GmailClient:
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _iter_matching_emails(
        self,
        *,
        subject_predicate: Callable[[str], bool],
        since: str | date | None = None,
        mailbox: str = DEFAULT_GMAIL_MAILBOX,
        sender: str = DEFAULT_DIME_SENDER,
        skip_message_ids: Callable[[str], bool] | Container[str] | None = None,
        on_skipped: Callable[[str, str], None] | None = None,
        newest_first: bool = False,
        latest_only: bool = False,
    ) -> Iterator[ConfirmationEmail]:
        if self._conn is None:
            self.connect()
        assert self._conn is not None

        status, _ = self._conn.select(mailbox, readonly=True)
        if status != "OK":
            raise RuntimeError(f"Failed to select IMAP mailbox {mailbox!r}: {status}")

        criteria: list[str] = ["FROM", f'"{sender}"']
        if since is not None:
            criteria.extend(["SINCE", format_imap_since(since)])

        status, data = self._conn.search(None, *criteria)
        if status != "OK":
            raise RuntimeError(f"IMAP search failed with status {status}")

        raw_ids = data[0] if data and data[0] else b""
        msg_nums = raw_ids.split()
        if newest_first or latest_only:
            msg_nums = list(reversed(msg_nums))

        for msg_num in msg_nums:
            # Phase 1: Lightweight header peek
            hdr_status, hdr_data = self._conn.fetch(msg_num, HEADER_FETCH_QUERY)
            if hdr_status != "OK":
                continue

            raw_headers = _extract_fetch_bytes(hdr_data)
            if raw_headers is None:
                continue

            header_msg = email.message_from_bytes(raw_headers)
            subject = decode_mime_header(header_msg.get("Subject"))
            if not subject_predicate(subject):
                continue

            header_message_id = decode_mime_header(header_msg.get("Message-ID"))
            if header_message_id and _should_skip_message(header_message_id, skip_message_ids):
                if on_skipped is not None:
                    on_skipped(header_message_id, subject)
                if latest_only:
                    return
                continue

            # Phase 2: Full RFC822 download only for matching unprocessed emails
            fetch_status, msg_data = self._conn.fetch(msg_num, "(RFC822)")
            if fetch_status != "OK":
                continue

            raw_email = _extract_fetch_bytes(msg_data)
            if raw_email is None:
                continue

            parsed = _parse_dime_email(raw_email, subject_predicate=subject_predicate)
            if parsed is None:
                continue

            if not header_message_id and _should_skip_message(parsed.message_id, skip_message_ids):
                if on_skipped is not None:
                    on_skipped(parsed.message_id, parsed.subject)
                if latest_only:
                    return
                continue

            yield parsed
            if latest_only:
                return

    def iter_confirmation_emails(
        self,
        *,
        since: str | date | None = None,
        mailbox: str = DEFAULT_GMAIL_MAILBOX,
        sender: str = DEFAULT_DIME_SENDER,
        skip_message_ids: Callable[[str], bool] | Container[str] | None = None,
        on_skipped: Callable[[str, str], None] | None = None,
    ) -> Iterator[ConfirmationEmail]:
        """Yield unprocessed Dime! Confirmation Note emails in mailbox order."""
        return self._iter_matching_emails(
            subject_predicate=is_confirmation_subject,
            since=since,
            mailbox=mailbox,
            sender=sender,
            skip_message_ids=skip_message_ids,
            on_skipped=on_skipped,
        )

    def fetch_confirmation_emails(
        self,
        *,
        since: str | date | None = None,
        limit: int | None = None,
        mailbox: str = DEFAULT_GMAIL_MAILBOX,
        sender: str = DEFAULT_DIME_SENDER,
        skip_message_ids: Callable[[str], bool] | Container[str] | None = None,
        on_skipped: Callable[[str, str], None] | None = None,
    ) -> list[ConfirmationEmail]:
        """Return up to ``limit`` matching unprocessed Confirmation Note emails."""
        if limit is not None and limit < 1:
            raise ValueError("--limit must be a positive integer.")

        results: list[ConfirmationEmail] = []
        for confirmation in self.iter_confirmation_emails(
            since=since,
            mailbox=mailbox,
            sender=sender,
            skip_message_ids=skip_message_ids,
            on_skipped=on_skipped,
        ):
            results.append(confirmation)
            if limit is not None and len(results) >= limit:
                break
        return results

    def iter_monthly_statement_emails(
        self,
        *,
        since: str | date | None = None,
        mailbox: str = DEFAULT_GMAIL_MAILBOX,
        sender: str = DEFAULT_DIME_SENDER,
        skip_message_ids: Callable[[str], bool] | Container[str] | None = None,
        on_skipped: Callable[[str, str], None] | None = None,
        latest_only: bool = False,
    ) -> Iterator[ConfirmationEmail]:
        """Yield unprocessed Dime! Monthly Statement emails (or only the most recent when ``latest_only=True``)."""
        return self._iter_matching_emails(
            subject_predicate=is_monthly_statement_subject,
            since=since,
            mailbox=mailbox,
            sender=sender,
            skip_message_ids=skip_message_ids,
            on_skipped=on_skipped,
            newest_first=latest_only,
            latest_only=latest_only,
        )

    def fetch_monthly_statement_emails(
        self,
        *,
        since: str | date | None = None,
        limit: int | None = None,
        mailbox: str = DEFAULT_GMAIL_MAILBOX,
        sender: str = DEFAULT_DIME_SENDER,
        skip_message_ids: Callable[[str], bool] | Container[str] | None = None,
        on_skipped: Callable[[str, str], None] | None = None,
        latest_only: bool = False,
    ) -> list[ConfirmationEmail]:
        """Return matching unprocessed Monthly Statement emails."""
        if limit is not None and limit < 1:
            raise ValueError("--limit must be a positive integer.")

        results: list[ConfirmationEmail] = []
        for stmt in self.iter_monthly_statement_emails(
            since=since,
            mailbox=mailbox,
            sender=sender,
            skip_message_ids=skip_message_ids,
            on_skipped=on_skipped,
            latest_only=latest_only,
        ):
            results.append(stmt)
            if limit is not None and len(results) >= limit:
                break
        return results

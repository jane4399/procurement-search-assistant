"""Bounded, GET-only Microsoft Graph ingestion transport.

This module does not provision credentials, write mail, or persist messages.
The caller must commit each returned batch and its state in one SQL transaction.
An exception returns no checkpoint, so a failed page is retried rather than lost.

Graph message delta is NOT supported in the 21Vianet China cloud according to
Microsoft's message-delta documentation. China therefore uses resumable full
metadata scans and local content-version deduplication, not a received-date
watermark (which would miss an old message marked read later). A scan is not a
snapshot: concurrent moves can be recovered by the next full scan.

References (verified 2026-10-05):
https://learn.microsoft.com/en-us/graph/api/message-delta?view=graph-rest-1.0
https://learn.microsoft.com/en-us/graph/deployments
https://learn.microsoft.com/en-us/graph/api/mailfolder-get?view=graph-rest-1.0
https://learn.microsoft.com/en-us/graph/outlook-immutable-id
"""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import os
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlsplit
from uuid import UUID

import httpx


ALLOWED_MAILBOXES = frozenset({
    "purchase@procure.example", "invoice@procure.example",
})
GRAPH_ROOTS = {
    "global": "https://graph.microsoft.com/v1.0",
    "china": "https://microsoftgraph.chinacloudapi.cn/v1.0",
}
DEFAULT_FOLDER_ROOTS = (
    "Inbox", "PURCHACE ORDERS", "Purchase Orders", "Invoice", "Invoices",
    "Quotation", "Quotations", "Conflicts",
)
MESSAGE_FIELDS = (
    "id,internetMessageId,receivedDateTime,lastModifiedDateTime,changeKey,"
    "sender,from,subject,isRead,isDraft,hasAttachments,parentFolderId"
)
FOLDER_FIELDS = "id,displayName,childFolderCount"
SUPPORTED_ATTACHMENTS = frozenset({".xlsx", ".csv", ".tsv"})


class MailReaderError(RuntimeError):
    """Safe error text: no bearer tokens, response bodies, or pagination URLs."""

    code = "mail_read_failed"


# Public CLI-facing alias. Specific subclasses keep their stable error codes.
GraphReadError = MailReaderError


class MailAccessError(MailReaderError):
    code = "mail_access_denied"


class MailLimitError(MailReaderError):
    code = "mail_resource_limit"


class MailCheckpointExpired(MailReaderError):
    """Caller should explicitly reset scan state, retaining imported evidence."""

    code = "mail_checkpoint_expired"


class _RedactGraphRequests(logging.Filter):
    def filter(self, record):
        # httpx's ordinary INFO log includes the entire URL (including opaque
        # delta tokens). Redact only this transport's Graph requests.
        if record.name == "httpx" and record.args:
            args = record.args if isinstance(record.args, tuple) else ()
            if any(isinstance(arg, httpx.URL) and arg.host in {
                "graph.microsoft.com", "microsoftgraph.chinacloudapi.cn",
            } and "/users/" in arg.path for arg in args):
                record.msg = "Read-only procurement mailbox HTTP request completed"
                record.args = ()
        return True


@dataclass(frozen=True)
class ReaderConfig:
    cloud: str
    tenant_id: str
    mailboxes: tuple[str, ...]
    folder_roots: tuple[str, ...] = DEFAULT_FOLDER_ROOTS
    read_only_messages: bool = True
    page_size: int = 25
    max_folders: int = 2000
    max_folder_pages: int = 400
    max_seen_messages: int = 100000
    max_response_bytes: int = 4 * 1024 * 1024
    max_body_bytes: int = 200000
    max_attachment_bytes: int = 8 * 1024 * 1024
    max_batch_attachment_bytes: int = 24 * 1024 * 1024
    max_attachments_per_message: int = 20

    def __post_init__(self):
        if self.cloud not in GRAPH_ROOTS:
            raise MailReaderError("Configure MAIL_GRAPH_CLOUD explicitly as global or china.")
        try:
            UUID(self.tenant_id)
        except (ValueError, TypeError, AttributeError):
            raise MailReaderError("Configure the authorized Microsoft tenant UUID explicitly.") from None
        if (not self.mailboxes or len(set(self.mailboxes)) != len(self.mailboxes)
                or not set(self.mailboxes) <= ALLOWED_MAILBOXES):
            raise MailReaderError("Configure only the explicitly authorized procurement mailboxes.")
        if (not self.folder_roots or any(not isinstance(root, str) or not root.strip()
                                       or len(root) > 250 for root in self.folder_roots)):
            raise MailReaderError("At least one explicit procurement folder root is required.")
        if self.read_only_messages is not True:
            raise MailReaderError("Unread messages must remain excluded from this procurement reader.")
        for field in ("max_folders", "max_folder_pages", "max_seen_messages", "max_response_bytes",
                      "max_body_bytes", "max_attachment_bytes", "max_batch_attachment_bytes",
                      "max_attachments_per_message"):
            if type(getattr(self, field)) is not int or getattr(self, field) <= 0:
                raise MailReaderError("Mailbox resource limits must be positive integers.")
        if type(self.page_size) is not int or not 1 <= self.page_size <= 100:
            raise MailReaderError("Mailbox page size must be between 1 and 100.")

    @classmethod
    def from_env(cls) -> "ReaderConfig":
        boxes = tuple(value.strip().lower() for value in os.environ.get("MAIL_GRAPH_MAILBOXES", "").split(",") if value.strip())
        roots_text = os.environ.get("MAIL_GRAPH_FOLDER_ROOTS")
        roots = tuple(value.strip() for value in roots_text.split("|") if value.strip()) if roots_text is not None else DEFAULT_FOLDER_ROOTS
        return cls(cloud=os.environ.get("MAIL_GRAPH_CLOUD", ""),
                   tenant_id=os.environ.get("MAIL_GRAPH_TENANT_ID", ""),
                   mailboxes=boxes, folder_roots=roots)


def _text(value: Any, maximum: int, label: str, *, required=False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or len(value.encode("utf-8")) > maximum or (required and not value):
        raise MailReaderError(f"Mailbox returned an invalid {label}; checkpoint retained.")
    return value


def _identifier(value: Any) -> str:
    result = _text(value, 2048, "identifier", required=True)
    if any(ord(char) < 32 for char in result):
        raise MailReaderError("Mailbox returned an invalid identifier; checkpoint retained.")
    return result


def _fingerprint(message: dict) -> str:
    # isRead must participate: a previously unread old message becomes eligible.
    fields = {key: message.get(key) for key in MESSAGE_FIELDS.split(",") if key != "parentFolderId"}
    return sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class GraphMailReader:
    """An access token is externally supplied and is never saved or refreshed here.

    tenant_id namespaces the local checkpoint; Microsoft Graph validates the
    supplied token. Provisioning must obtain the token from that tenant/cloud.
    This class does not decode unverified JWT claims as an authentication proof.
    """

    def __init__(self, config: ReaderConfig, token: str, *, transport=None):
        if not isinstance(token, str) or not token.strip() or any(char.isspace() for char in token):
            raise MailAccessError("An authorized mailbox access token is required.")
        self.config = config
        self.root = GRAPH_ROOTS[config.cloud]
        self._client = httpx.Client(
            timeout=httpx.Timeout(25), follow_redirects=False, trust_env=False,
            transport=transport,
            headers={"Authorization": "Bearer " + token,
                     "Prefer": f'IdType="ImmutableId", odata.maxpagesize={config.page_size}',
                     "Accept": "application/json", "User-Agent": "ProcureReadOnlyMail/1.0"},
        )
        logger = logging.getLogger("httpx")
        if not any(isinstance(item, _RedactGraphRequests) for item in logger.filters):
            logger.addFilter(_RedactGraphRequests())

    def close(self):
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _mailbox_path(self, mailbox: str) -> str:
        if mailbox not in self.config.mailboxes or mailbox not in ALLOWED_MAILBOXES:
            raise MailAccessError("This mailbox is not in the configured procurement allowlist.")
        return "/v1.0/users/" + quote(mailbox, safe="@")

    def _url(self, path: str, params: dict | None = None) -> str:
        return self.root.removesuffix("/v1.0") + path + ("?" + urlencode(params) if params else "")

    def _validate_url(self, url: str, expected_path: str):
        try:
            parsed = urlsplit(url)
            valid = (parsed.scheme == "https" and parsed.hostname == urlsplit(self.root).hostname
                     and parsed.port in (None, 443) and parsed.username is None and parsed.password is None
                     and not parsed.fragment and unquote(parsed.path) == unquote(expected_path)
                     and not any(ord(char) < 32 for char in url))
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise MailReaderError("Mailbox pagination left its approved resource; checkpoint retained.")

    def _get_bytes(self, url: str, expected_path: str, limit: int) -> bytes:
        self._validate_url(url, expected_path)
        try:
            with self._client.stream("GET", url) as response:
                if response.status_code in (401, 403):
                    raise MailAccessError("Mailbox authorization failed. Reauthorize the exact company mailbox; no fallback inbox was used.")
                if response.status_code == 410:
                    raise MailCheckpointExpired("Mailbox checkpoint expired. Restart a full scan without deleting existing evidence.")
                if response.status_code in (429, 502, 503, 504):
                    raise MailReaderError("Mailbox service is temporarily unavailable; retry later with the same checkpoint.")
                if response.status_code != 200:
                    raise MailReaderError(f"Read-only mailbox request failed (HTTP {response.status_code}); checkpoint retained.")
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > limit:
                        raise MailLimitError("Mailbox response exceeds the safe size limit; checkpoint retained.")
                return bytes(data)
        except httpx.HTTPError:
            raise MailReaderError("Read-only mailbox request failed; checkpoint retained.") from None

    def _get_json(self, url: str, path: str) -> dict:
        try:
            value = json.loads(self._get_bytes(url, path, self.config.max_response_bytes))
        except (UnicodeDecodeError, ValueError):
            raise MailReaderError("Mailbox returned invalid JSON; checkpoint retained.") from None
        if not isinstance(value, dict):
            raise MailReaderError("Mailbox returned an invalid response; checkpoint retained.")
        return value

    def _values(self, page: dict, limit: int) -> list[dict]:
        values = page.get("value")
        if not isinstance(values, list) or not all(isinstance(item, dict) for item in values):
            raise MailReaderError("Mailbox returned an incomplete collection; checkpoint retained.")
        if len(values) > limit:
            raise MailLimitError("Mailbox collection exceeds the configured page limit; checkpoint retained.")
        return values

    def _next(self, page: dict, path: str) -> str | None:
        value = page.get("@odata.nextLink")
        if value is not None:
            if not isinstance(value, str) or len(value) > 32768:
                raise MailReaderError("Mailbox returned an invalid page link; checkpoint retained.")
            self._validate_url(value, path)
        return value

    def _folders(self, mailbox: str) -> list[dict]:
        base = self._mailbox_path(mailbox)
        # Probe the exact mailbox path with a mail permission, not User.Read.All.
        # Never use /me or silently fall back to the token owner's mailbox.
        probe_path = base + "/mailFolders/inbox"
        _identifier(self._get_json(self._url(probe_path, {"$select": "id"}), probe_path).get("id"))
        roots = {value.strip().casefold() for value in self.config.folder_roots}
        queue = deque([(base + "/mailFolders", "", False, 0)])
        seen_ids, seen_links, folders, page_count = set(), set(), [], 0
        while queue:
            path, parent, inherited, depth = queue.popleft()
            if depth > 20:
                raise MailLimitError("Mailbox folder nesting exceeds the safe limit.")
            url = self._url(path, {"$select": FOLDER_FIELDS, "$top": 100, "includeHiddenFolders": "true"})
            while url:
                if url in seen_links or page_count >= self.config.max_folder_pages:
                    raise MailLimitError("Mailbox folder discovery is incomplete; checkpoint retained.")
                seen_links.add(url)
                page_count += 1
                page = self._get_json(url, path)
                for item in self._values(page, 100):
                    folder_id = _identifier(item.get("id"))
                    if folder_id in seen_ids:
                        raise MailReaderError("Mailbox returned a repeated folder; checkpoint retained.")
                    seen_ids.add(folder_id)
                    if len(seen_ids) > self.config.max_folders:
                        raise MailLimitError("Mailbox folder count exceeds the safe limit.")
                    name = _text(item.get("displayName"), 1024, "folder name", required=True)
                    folder_path = parent + "/" + name if parent else name
                    selected = inherited or name.strip().casefold() in roots or folder_path.casefold() in roots
                    is_search = str(item.get("@odata.type", "")).endswith("mailSearchFolder")
                    if selected and not is_search:
                        folders.append({"id": folder_id, "path": folder_path})
                    count = item.get("childFolderCount", 0)
                    if type(count) is not int or count < 0:
                        raise MailReaderError("Mailbox returned an invalid folder count.")
                    if count and not is_search:
                        queue.append((base + "/mailFolders/" + quote(folder_id, safe="") + "/childFolders",
                                      folder_path, selected, depth + 1))
                url = self._next(page, path)
        if not folders:
            raise MailReaderError("None of the explicitly configured procurement folders was found.")
        return sorted(folders, key=lambda item: (item["path"].casefold(), item["id"]))

    def _attachments(self, mailbox: str, message_id: str, budget: list[int]) -> list[dict]:
        path = self._mailbox_path(mailbox) + "/messages/" + quote(message_id, safe="") + "/attachments"
        url = self._url(path, {"$select": "id,name,contentType,size,isInline", "$top": self.config.max_attachments_per_message})
        attachments, links = [], set()
        while url:
            if url in links:
                raise MailReaderError("Mailbox repeated an attachment page; checkpoint retained.")
            links.add(url)
            page = self._get_json(url, path)
            for item in self._values(page, self.config.max_attachments_per_message):
                if len(attachments) >= self.config.max_attachments_per_message:
                    raise MailLimitError("Message has too many attachments; checkpoint retained.")
                attachment_id = _identifier(item.get("id"))
                name = _text(item.get("name"), 255, "attachment name", required=True)
                size = item.get("size")
                if type(size) is not int or size < 0:
                    raise MailReaderError("Attachment size is unavailable; checkpoint retained.")
                normalized = {"id": attachment_id, "name": name,
                              "content_type": _text(item.get("contentType"), 250, "attachment content type"),
                              "size": size}
                attachment_type = str(item.get("@odata.type", "")).lstrip("#")
                if item.get("isInline"):
                    normalized["skipped_reason"] = "inline_attachment"
                elif attachment_type != "microsoft.graph.fileAttachment":
                    normalized["skipped_reason"] = "unsupported_attachment_type"
                elif PurePosixPath(name).suffix.lower() not in SUPPORTED_ATTACHMENTS:
                    normalized["skipped_reason"] = "unsupported_attachment_format"
                elif size > self.config.max_attachment_bytes:
                    normalized["skipped_reason"] = "attachment_size_limit"
                else:
                    if budget[0] + size > self.config.max_batch_attachment_bytes:
                        raise MailLimitError("Batch attachments exceed the safe limit; retry with fewer pages.")
                    value_path = path + "/" + quote(attachment_id, safe="") + "/$value"
                    data = self._get_bytes(self._url(value_path), value_path, self.config.max_attachment_bytes)
                    budget[0] += len(data)
                    if budget[0] > self.config.max_batch_attachment_bytes:
                        raise MailLimitError("Batch attachments exceed the safe limit; retry with fewer pages.")
                    normalized["data"] = data
                attachments.append(normalized)
            url = self._next(page, path)
        return attachments

    def _message(self, mailbox: str, metadata: dict, folder_path: str, budget: list[int]) -> dict | None:
        message_id = _identifier(metadata.get("id"))
        path = self._mailbox_path(mailbox) + "/messages/" + quote(message_id, safe="")
        # Metadata already proved read. Recheck isRead in the full response in
        # case another employee marked it unread between the two GET requests.
        message = self._get_json(self._url(path, {"$select": MESSAGE_FIELDS + ",body"}), path)
        if message.get("id") != message_id:
            raise MailReaderError("Mailbox returned a different message; checkpoint retained.")
        if self.config.read_only_messages and message.get("isRead") is not True:
            return None
        if message.get("isDraft"):
            return None
        body = message.get("body")
        if not isinstance(body, dict):
            raise MailReaderError("Message body is unavailable; checkpoint retained.")
        sender = message.get("sender") or message.get("from") or {}
        address = sender.get("emailAddress", {}) if isinstance(sender, dict) else {}
        if not isinstance(address, dict):
            raise MailReaderError("Message sender is unavailable; checkpoint retained.")
        normalized = {
            "mailbox": mailbox, "message_id": message_id,
            "internet_message_id": _text(message.get("internetMessageId"), 2048, "Internet Message ID", required=True),
            "received_at": _text(message.get("receivedDateTime"), 100, "received timestamp", required=True),
            "sender": {"address": _text(address.get("address"), 320, "sender address"),
                       "name": _text(address.get("name"), 1000, "sender name")},
            "subject": _text(message.get("subject"), 2000, "subject"),
            "body": _text(body.get("content"), self.config.max_body_bytes, "message body"),
            "content_type": _text(body.get("contentType"), 40, "body content type"),
            "is_read": message.get("isRead") is True,
            "folder_path": _text(folder_path, 4000, "folder path"), "attachments": [],
        }
        if message.get("hasAttachments") is True:
            normalized["attachments"] = self._attachments(mailbox, message_id, budget)
        return normalized

    def consume_mailbox(self, mailbox: str, state: dict | None = None, *, max_pages: int = 10) -> dict:
        """Return a bounded batch plus proposed checkpoint; never mutate input.

        ``complete`` means all selected folders were visited in this cycle, not
        that the mailbox cannot change afterward. Commit state only together
        with the returned messages. Repeated imports must be idempotent.
        """
        self._mailbox_path(mailbox)
        if type(max_pages) is not int or not 1 <= max_pages <= 100:
            raise MailReaderError("max_pages must be between 1 and 100.")
        scope = {"version": 1, "mailbox": mailbox, "cloud": self.config.cloud,
                 "tenant_id": self.config.tenant_id, "folder_roots": list(self.config.folder_roots),
                 "read_only_messages": self.config.read_only_messages}
        if state is not None and not isinstance(state, dict):
            raise MailReaderError("Mailbox checkpoint is invalid.")
        if state and any(state.get(key) != value for key, value in scope.items()):
            raise MailReaderError("Mailbox checkpoint belongs to a different configuration.")
        working = deepcopy(state) if state else {**scope, "folders": {}, "seen": {}, "remaining": []}
        if not isinstance(working.get("folders"), dict) or not isinstance(working.get("seen"), dict) or not isinstance(working.get("remaining"), list):
            raise MailReaderError("Mailbox checkpoint is invalid.")
        folders = self._folders(mailbox)
        by_id = {item["id"]: item for item in folders}
        # Discover new vendor subfolders on each run; no old folder ID expands
        # scope if a folder is moved outside the selected roots.
        remaining = [value for value in working["remaining"] if value in by_id]
        if not working["remaining"]:
            remaining = list(by_id)
        else:
            remaining += [value for value in by_id if value not in working["folders"] and value not in remaining]
        working["folders"] = {key: value for key, value in working["folders"].items() if key in by_id}
        messages, page_links, budget = [], set(), [0]
        stats = {"pages": 0, "metadata_messages": 0, "skipped_unread": 0, "unchanged": 0,
                 "removed_or_moved": 0, "downloaded_attachments": 0, "selected_folders": len(folders)}
        while remaining and stats["pages"] < max_pages:
            folder_id = remaining[0]
            folder = by_id[folder_id]
            item_state = working["folders"].setdefault(folder_id, {})
            if not isinstance(item_state, dict):
                raise MailReaderError("Mailbox folder checkpoint is invalid.")
            path = self._mailbox_path(mailbox) + "/mailFolders/" + quote(folder_id, safe="") + "/messages"
            if self.config.cloud == "global":
                path += "/delta"
            url = item_state.get("next_link") or item_state.get("delta_link") or self._url(path, {
                "$select": MESSAGE_FIELDS, "$top": self.config.page_size,
            })
            if url in page_links:
                raise MailReaderError("Mailbox repeated a message page; checkpoint retained.")
            page_links.add(url)
            page = self._get_json(url, path)
            next_link = self._next(page, path)
            if next_link == url:
                raise MailReaderError("Mailbox repeated a message page; checkpoint retained.")
            delta_link = page.get("@odata.deltaLink")
            if delta_link is not None:
                self._validate_url(delta_link, path)
            if self.config.cloud == "global" and (bool(next_link) == bool(delta_link)):
                raise MailReaderError("Delta response has no unambiguous continuation checkpoint.")
            values = self._values(page, self.config.page_size)
            for metadata in values:
                message_id = _identifier(metadata.get("id"))
                stats["metadata_messages"] += 1
                if "@removed" in metadata:
                    # Retain historical observations. Removal may just be a
                    # move into a different vendor folder, not a retraction.
                    stats["removed_or_moved"] += 1
                    continue
                if "isRead" not in metadata or not (metadata.get("changeKey") or metadata.get("lastModifiedDateTime")):
                    metadata_path = self._mailbox_path(mailbox) + "/messages/" + quote(message_id, safe="")
                    metadata = self._get_json(self._url(metadata_path, {"$select": MESSAGE_FIELDS}), metadata_path)
                    if metadata.get("id") != message_id:
                        raise MailReaderError("Mailbox returned a different message; checkpoint retained.")
                fingerprint = _fingerprint(metadata)
                has_content_version = bool(metadata.get("changeKey") or metadata.get("lastModifiedDateTime"))
                if self.config.read_only_messages and metadata.get("isRead") is not True:
                    stats["skipped_unread"] += 1
                elif has_content_version and working["seen"].get(message_id) == fingerprint:
                    stats["unchanged"] += 1
                elif not metadata.get("isDraft"):
                    message = self._message(mailbox, metadata, folder["path"], budget)
                    if message is not None:
                        messages.append(message)
                        stats["downloaded_attachments"] += sum("data" in item for item in message["attachments"])
                    else:
                        # A read/unread race must not mark the read fingerprint
                        # imported, otherwise a later read could be missed.
                        fingerprint = "skipped_during_fetch"
                if message_id not in working["seen"] and len(working["seen"]) >= self.config.max_seen_messages:
                    raise MailLimitError("Mailbox deduplication index exceeds the configured limit.")
                working["seen"][message_id] = fingerprint
            # Only completed message+attachment pages can advance. Failure
            # anywhere above means the caller receives no proposed checkpoint.
            stats["pages"] += 1
            if next_link:
                item_state["next_link"] = next_link
            else:
                item_state.pop("next_link", None)
                if delta_link:
                    item_state["delta_link"] = delta_link
                remaining.pop(0)
        working["remaining"] = remaining
        return {"messages": messages, "state": working, "complete": not remaining, "stats": stats}


def consume_mailbox(reader: GraphMailReader, mailbox: str, state: dict | None = None, *, max_pages: int = 10) -> dict:
    """Functional alias for CLI/worker callers."""
    return reader.consume_mailbox(mailbox, state, max_pages=max_pages)

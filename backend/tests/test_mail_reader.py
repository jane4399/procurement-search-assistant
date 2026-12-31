"""Synthetic transport-only tests. Never connect to a real mailbox."""
from copy import deepcopy
import logging
from urllib.parse import unquote

import httpx
import pytest

from backend.app.mail_reader import (
    GraphMailReader, GraphReadError, MailAccessError, MailCheckpointExpired,
    MailLimitError, ReaderConfig,
)


MAILBOX = "purchase@procure.example"
INVOICE = "invoice@procure.example"
TENANT = "00000000-0000-0000-0000-000000000001"


def configuration(cloud="china", **overrides):
    return ReaderConfig(cloud=cloud, tenant_id=TENANT, mailboxes=(MAILBOX, INVOICE), **overrides)


def message(message_id="m1", *, read=True, attachments=False, **updates):
    value = {"id": message_id, "internetMessageId": f"<{message_id}@synthetic.example>",
             "receivedDateTime": "2026-01-02T03:04:05Z", "lastModifiedDateTime": "2026-01-02T03:04:05Z",
             "changeKey": "v1", "isRead": read, "isDraft": False, "hasAttachments": attachments,
             "parentFolderId": "inbox-id", "subject": "Synthetic IMPA 123456 quotation",
             "sender": {"emailAddress": {"address": "vendor@synthetic.example", "name": "Synthetic Vendor"}},
             "body": {"contentType": "text", "content": "IMPA 123456: out of stock. Restock 2026-10-20."}}
    value.update(updates)
    return value


def attachment(name="quote.xlsx", attachment_id="a1", data=b"synthetic workbook", **updates):
    value = {"id": attachment_id, "name": name, "contentType": "application/octet-stream",
             "size": len(data), "isInline": False, "@odata.type": "#microsoft.graph.fileAttachment", "data": data}
    value.update(updates)
    return value


class SyntheticGraph:
    def __init__(self, cloud="china"):
        self.cloud = cloud
        self.root = "https://microsoftgraph.chinacloudapi.cn" if cloud == "china" else "https://graph.microsoft.com"
        self.base = "/v1.0/users/" + MAILBOX
        self.calls = []
        self.folder_rows = [{"id": "inbox-id", "displayName": "Inbox", "childFolderCount": 0}]
        self.children = {}
        self.mail = {"m1": message()}
        self.pages = {"inbox-id": [["m1"]]}
        self.files = {}
        self.override = None

    def link(self, folder_id="inbox-id", page=None, delta=False):
        path = self.base + "/mailFolders/" + folder_id + "/messages"
        if self.cloud == "global":
            path += "/delta"
        return self.root + path + ("?$deltatoken=opaque-private" if delta else f"?$skiptoken={page}")

    def handler(self, request):
        self.calls.append(request)
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer synthetic-secret-token"
        assert 'IdType="ImmutableId"' in request.headers["Prefer"]
        if self.override:
            response = self.override(request)
            if response is not None:
                return response
        path = unquote(request.url.path)
        if path == self.base + "/mailFolders/inbox":
            return httpx.Response(200, json={"id": "inbox-id"})
        if path == self.base + "/mailFolders":
            return httpx.Response(200, json={"value": self.folder_rows})
        if path.endswith("/childFolders"):
            return httpx.Response(200, json={"value": self.children.get(path.split("/")[-2], [])})
        if "/mailFolders/" in path and (path.endswith("/messages") or path.endswith("/delta")):
            folder_id = path.split("/mailFolders/")[1].split("/")[0]
            number = int(request.url.params.get("$skiptoken", "0"))
            pages = self.pages.get(folder_id, [[]])
            values = [{key: value for key, value in self.mail[mid].items() if key != "body"} for mid in pages[number]]
            result = {"value": values}
            if number < len(pages) - 1:
                result["@odata.nextLink"] = self.link(folder_id, number + 1)
            elif self.cloud == "global":
                result["@odata.deltaLink"] = self.link(folder_id, delta=True)
            return httpx.Response(200, json=result)
        if path.endswith("/attachments"):
            mid = path.split("/messages/")[1].split("/")[0]
            return httpx.Response(200, json={"value": [{key: value for key, value in item.items() if key != "data"}
                                                      for item in self.files.get(mid, [])]})
        if path.endswith("/$value"):
            mid = path.split("/messages/")[1].split("/")[0]
            aid = path.split("/attachments/")[1].removesuffix("/$value")
            item = next(item for item in self.files[mid] if item["id"] == aid)
            return httpx.Response(200, content=item["data"])
        if "/messages/" in path:
            mid = path.split("/messages/")[1]
            value = dict(self.mail[mid])
            if "body" not in request.url.params.get("$select", "").split(","):
                value.pop("body", None)
            return httpx.Response(200, json=value)
        pytest.fail("Unexpected synthetic mailbox request")

    def reader(self, **config_updates):
        return GraphMailReader(configuration(self.cloud, **config_updates), "synthetic-secret-token",
                               transport=httpx.MockTransport(self.handler))

    def body_calls(self):
        return [request for request in self.calls if "body" in request.url.params.get("$select", "").split(",")]


def test_cloud_tenant_and_company_allowlist_are_explicit():
    for args in [dict(cloud="", tenant_id=TENANT, mailboxes=(MAILBOX,)),
                 dict(cloud="china", tenant_id="common", mailboxes=(MAILBOX,)),
                 dict(cloud="china", tenant_id=TENANT, mailboxes=("personal@example.com",)),
                 dict(cloud="china", tenant_id=TENANT, mailboxes=())]:
        with pytest.raises(GraphReadError):
            ReaderConfig(**args)
    with pytest.raises(MailAccessError):
        GraphMailReader(configuration(), "")
    with pytest.raises(GraphReadError, match="Unread messages"):
        configuration(read_only_messages=False)


def test_environment_configuration_has_no_implicit_cloud_or_mailbox(monkeypatch):
    for key in ("MAIL_GRAPH_CLOUD", "MAIL_GRAPH_TENANT_ID", "MAIL_GRAPH_MAILBOXES"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(GraphReadError):
        ReaderConfig.from_env()
    monkeypatch.setenv("MAIL_GRAPH_CLOUD", "china")
    monkeypatch.setenv("MAIL_GRAPH_TENANT_ID", TENANT)
    monkeypatch.setenv("MAIL_GRAPH_MAILBOXES", MAILBOX + "," + INVOICE)
    monkeypatch.setenv("MAIL_GRAPH_FOLDER_ROOTS", "PURCHACE ORDERS|Invoice|Quotation|Conflicts")
    config = ReaderConfig.from_env()
    assert config.mailboxes == (MAILBOX, INVOICE)
    assert "Conflicts" in config.folder_roots
    assert "token" not in repr(config).lower()


def test_china_only_gets_exact_mailbox_and_skips_unread_bodies():
    graph = SyntheticGraph()
    graph.mail["old-unread"] = message("old-unread", read=False)
    graph.pages["inbox-id"][0].append("old-unread")
    original = {}
    with graph.reader() as reader:
        batch = reader.consume_mailbox(MAILBOX, original)
    assert original == {}
    assert batch["complete"]
    assert [item["message_id"] for item in batch["messages"]] == ["m1"]
    assert batch["stats"]["skipped_unread"] == 1
    assert len(graph.body_calls()) == 1
    for request in graph.calls:
        assert request.url.host == "microsoftgraph.chinacloudapi.cn"
        assert "/users/" + MAILBOX + "/" in unquote(request.url.path)
        assert not request.url.path.endswith("/delta")
        assert "$filter" not in request.url.params  # Not a fragile received-date watermark.


def test_china_rescan_detects_old_message_marked_read_and_changed_prices():
    graph = SyntheticGraph()
    graph.mail["m1"]["isRead"] = False
    with graph.reader() as reader:
        first = reader.consume_mailbox(MAILBOX)
        assert first["messages"] == []
        graph.mail["m1"]["isRead"] = True
        second = reader.consume_mailbox(MAILBOX, first["state"])
        assert len(second["messages"]) == 1
        third = reader.consume_mailbox(MAILBOX, second["state"])
        assert third["messages"] == []
        graph.mail["m1"]["changeKey"] = "v2"
        graph.mail["m1"]["body"]["content"] = "IMPA 123456: new price USD 12 / EA"
        fourth = reader.consume_mailbox(MAILBOX, third["state"])
        assert "USD 12" in fourth["messages"][0]["body"]
    assert len(graph.body_calls()) == 2


@pytest.mark.parametrize("cloud", ["china", "global"])
def test_one_page_checkpoint_is_resumable_and_not_end_of_cycle(cloud):
    graph = SyntheticGraph(cloud)
    graph.mail["m2"] = message("m2")
    graph.pages["inbox-id"] = [["m1"], ["m2"]]
    with graph.reader() as reader:
        first = reader.consume_mailbox(MAILBOX, max_pages=1)
        assert not first["complete"]
        assert first["state"]["folders"]["inbox-id"]["next_link"] == graph.link(page=1)
        original = deepcopy(first["state"])
        second = reader.consume_mailbox(MAILBOX, first["state"], max_pages=1)
        assert second["complete"]
        assert first["state"] == original
        assert [item["message_id"] for item in second["messages"]] == ["m2"]
        if cloud == "global":
            assert second["state"]["folders"]["inbox-id"]["delta_link"] == graph.link(delta=True)
            assert "next_link" not in second["state"]["folders"]["inbox-id"]


def test_recurses_purchase_vendor_subfolders_and_hidden_conflicts_only_within_scope():
    graph = SyntheticGraph()
    graph.folder_rows = [{"id": "orders", "displayName": "PURCHACE ORDERS", "childFolderCount": 1},
                         {"id": "system", "displayName": "Sync Issues", "childFolderCount": 1},
                         {"id": "private", "displayName": "Unrelated Personal", "childFolderCount": 0}]
    graph.children = {
        "orders": [{"id": "vendor", "displayName": "Synthetic Vendor", "childFolderCount": 0}],
        "system": [{"id": "conflicts", "displayName": "Conflicts", "childFolderCount": 0}],
    }
    graph.pages = {"vendor": [["m1"]]}
    with graph.reader() as reader:
        batch = reader.consume_mailbox(MAILBOX)
    assert batch["stats"]["selected_folders"] == 3
    assert batch["messages"][0]["folder_path"] == "PURCHACE ORDERS/Synthetic Vendor"
    assert not any("/private/messages" in request.url.path for request in graph.calls)
    folder_requests = [request for request in graph.calls if request.url.path.endswith(("/mailFolders", "/childFolders"))]
    assert all(request.url.params["includeHiddenFolders"] == "true" for request in folder_requests)


def test_attachment_metadata_first_and_only_spreadsheets_downloaded():
    graph = SyntheticGraph()
    graph.mail["m1"]["hasAttachments"] = True
    graph.files["m1"] = [attachment(), attachment("list.csv", "a2", b"IMPA,Status\n123456,Out of stock"),
                         attachment("legacy.xls", "a3"), attachment("quote.xlsx", "a4", **{"@odata.type": "#microsoft.graph.referenceAttachment"}),
                         attachment("logo.xlsx", "a5", isInline=True)]
    with graph.reader() as reader:
        batch = reader.consume_mailbox(MAILBOX)
    attachments = batch["messages"][0]["attachments"]
    assert ["data" in item for item in attachments] == [True, True, False, False, False]
    assert attachments[2]["skipped_reason"] == "unsupported_attachment_format"
    assert attachments[3]["skipped_reason"] == "unsupported_attachment_type"
    meta_index = next(index for index, request in enumerate(graph.calls) if request.url.path.endswith("/attachments"))
    value_indexes = [index for index, request in enumerate(graph.calls) if request.url.path.endswith("/$value")]
    assert len(value_indexes) == 2 and all(index > meta_index for index in value_indexes)


def test_oversized_attachment_has_explicit_issue_and_is_never_downloaded():
    graph = SyntheticGraph()
    graph.mail["m1"]["hasAttachments"] = True
    graph.files["m1"] = [attachment(size=20)]
    with graph.reader(max_attachment_bytes=10) as reader:
        batch = reader.consume_mailbox(MAILBOX)
    assert batch["messages"][0]["attachments"][0]["skipped_reason"] == "attachment_size_limit"
    assert not any(request.url.path.endswith("/$value") for request in graph.calls)


def test_attachment_failure_never_advances_input_checkpoint():
    graph = SyntheticGraph()
    graph.mail["m1"]["hasAttachments"] = True
    graph.files["m1"] = [attachment()]
    graph.override = lambda request: httpx.Response(503, text="PRIVATE body") if request.url.path.endswith("/$value") else None
    state = {}
    with graph.reader() as reader, pytest.raises(GraphReadError) as captured:
        reader.consume_mailbox(MAILBOX, state)
    assert state == {}
    assert "PRIVATE" not in str(captured.value)
    assert "token" not in str(captured.value)


@pytest.mark.parametrize("target", [
    "https://attacker.example/collect",
    "http://microsoftgraph.chinacloudapi.cn/v1.0/users/purchase@procure.example/mailFolders/inbox-id/messages",
    "https://microsoftgraph.chinacloudapi.cn/v1.0/users/personal@example.com/mailFolders/inbox-id/messages",
    "https://microsoftgraph.chinacloudapi.cn/v1.0/users/purchase@procure.example/messages/another",
    "https://attacker@microsoftgraph.chinacloudapi.cn/v1.0/users/purchase@procure.example/mailFolders/inbox-id/messages",
    "https://microsoftgraph.chinacloudapi.cn:8443/v1.0/users/purchase@procure.example/mailFolders/inbox-id/messages",
])
def test_pagination_cannot_exfiltrate_token_or_expand_scope(target):
    graph = SyntheticGraph()
    graph.override = lambda request: httpx.Response(200, json={"value": [], "@odata.nextLink": target}) if request.url.path.endswith("/messages") else None
    with graph.reader() as reader, pytest.raises(GraphReadError, match="approved resource"):
        reader.consume_mailbox(MAILBOX)
    assert len(graph.calls) == 3


def test_redirects_are_rejected_without_following_them():
    graph = SyntheticGraph()
    graph.override = lambda request: httpx.Response(302, headers={"Location": "https://attacker.example/collect"})
    with graph.reader() as reader, pytest.raises(GraphReadError, match="HTTP 302"):
        reader.consume_mailbox(MAILBOX)
    assert len(graph.calls) == 1


@pytest.mark.parametrize("status,exception", [(401, MailAccessError), (403, MailAccessError), (410, MailCheckpointExpired)])
def test_access_or_expired_cursor_fails_closed(status, exception):
    graph = SyntheticGraph()
    graph.override = lambda request: httpx.Response(status, json={"error": {"message": "PRIVATE details"}})
    with graph.reader() as reader, pytest.raises(exception) as captured:
        reader.consume_mailbox(MAILBOX)
    assert "PRIVATE" not in str(captured.value)
    assert captured.value.code
    assert len(graph.calls) == 1


def test_unauthorized_mailbox_and_foreign_checkpoint_are_rejected_before_http():
    graph = SyntheticGraph()
    with graph.reader() as reader:
        with pytest.raises(MailAccessError):
            reader.consume_mailbox("personal@example.com")
        with pytest.raises(GraphReadError, match="different configuration"):
            reader.consume_mailbox(MAILBOX, {"mailbox": INVOICE})
    assert graph.calls == []


def test_delta_requires_complete_continuation_and_retains_move_history():
    graph = SyntheticGraph("global")
    graph.override = lambda request: httpx.Response(200, json={"value": []}) if request.url.path.endswith("/delta") else None
    with graph.reader() as reader, pytest.raises(GraphReadError, match="continuation"):
        reader.consume_mailbox(MAILBOX)
    graph.override = lambda request: httpx.Response(200, json={"value": [{"id": "moved", "@removed": {"reason": "deleted"}}],
                                                            "@odata.deltaLink": graph.link(delta=True)}) if request.url.path.endswith("/delta") else None
    with graph.reader() as reader:
        batch = reader.consume_mailbox(MAILBOX)
    assert batch["complete"] and batch["stats"]["removed_or_moved"] == 1
    assert batch["messages"] == []


def test_read_state_race_does_not_mark_read_version_as_imported():
    graph = SyntheticGraph()
    def override(request):
        if "body" in request.url.params.get("$select", "").split(","):
            changed = deepcopy(graph.mail["m1"])
            changed["isRead"] = False
            return httpx.Response(200, json=changed)
    graph.override = override
    with graph.reader() as reader:
        first = reader.consume_mailbox(MAILBOX)
        assert not first["messages"]
        graph.override = None
        second = reader.consume_mailbox(MAILBOX, first["state"])
        assert len(second["messages"]) == 1


@pytest.mark.parametrize("config_update", [{"max_body_bytes": 10}, {"max_response_bytes": 10}])
def test_size_limits_reject_without_silent_truncation(config_update):
    graph = SyntheticGraph()
    with graph.reader(**config_update) as reader, pytest.raises(GraphReadError):
        reader.consume_mailbox(MAILBOX)


def test_graph_info_logs_do_not_expose_urls_mailboxes_or_tokens(caplog):
    graph = SyntheticGraph("global")
    with caplog.at_level(logging.INFO, logger="httpx"):
        with graph.reader() as reader:
            batch = reader.consume_mailbox(MAILBOX)
            reader.consume_mailbox(MAILBOX, batch["state"])
    text = caplog.text
    assert "Read-only procurement mailbox" in text
    assert MAILBOX not in text
    assert "opaque-private" not in text
    assert "synthetic-secret-token" not in text


def test_new_vendor_folder_is_discovered_without_resetting_seen_messages():
    graph = SyntheticGraph()
    with graph.reader() as reader:
        first = reader.consume_mailbox(MAILBOX)
        graph.folder_rows.append({"id": "conflicts", "displayName": "Conflicts", "childFolderCount": 0})
        graph.mail["m2"] = message("m2")
        graph.pages["conflicts"] = [["m2"]]
        second = reader.consume_mailbox(MAILBOX, first["state"])
    assert [item["message_id"] for item in second["messages"]] == ["m2"]
    assert second["stats"]["unchanged"] == 1


def test_repeated_next_link_cannot_loop_with_one_page_batches():
    graph = SyntheticGraph()
    graph.override = lambda request: httpx.Response(200, json={"value": [], "@odata.nextLink": str(request.url)}) if request.url.path.endswith("/messages") else None
    with graph.reader() as reader, pytest.raises(GraphReadError, match="repeated a message page"):
        reader.consume_mailbox(MAILBOX, max_pages=1)


def test_body_identity_fields_match_sql_importer_limits():
    graph = SyntheticGraph()
    graph.mail["m1"]["subject"] = "x" * 2001
    with graph.reader() as reader, pytest.raises(GraphReadError, match="subject"):
        reader.consume_mailbox(MAILBOX)
    graph.mail["m1"]["subject"] = "Synthetic quote"
    del graph.mail["m1"]["internetMessageId"]
    with graph.reader() as reader, pytest.raises(GraphReadError, match="Internet Message ID"):
        reader.consume_mailbox(MAILBOX)


def test_partial_delta_metadata_checks_read_status_without_fetching_unread_body():
    graph = SyntheticGraph("global")
    graph.mail["m1"]["isRead"] = False
    graph.override = lambda request: httpx.Response(200, json={"value": [{"id": "m1"}],
                                                            "@odata.deltaLink": graph.link(delta=True)}) if request.url.path.endswith("/delta") else None
    with graph.reader() as reader:
        result = reader.consume_mailbox(MAILBOX)
    assert result["messages"] == []
    assert result["stats"]["skipped_unread"] == 1
    assert graph.body_calls() == []


def test_multiple_attachment_pages_are_not_silently_truncated():
    graph = SyntheticGraph()
    graph.mail["m1"]["hasAttachments"] = True
    graph.files["m1"] = [attachment(), attachment("list.csv", "a2", b"synthetic")]
    def override(request):
        if request.url.path.endswith("/attachments"):
            second = request.url.params.get("$skiptoken") == "2"
            item = graph.files["m1"][1 if second else 0]
            result = {"value": [{key: value for key, value in item.items() if key != "data"}]}
            if not second:
                result["@odata.nextLink"] = graph.root + str(request.url.path) + "?$skiptoken=2"
            return httpx.Response(200, json=result)
    graph.override = override
    with graph.reader() as reader:
        result = reader.consume_mailbox(MAILBOX)
    assert len(result["messages"][0]["attachments"]) == 2


def test_batch_attachment_limit_fails_without_changing_checkpoint():
    graph = SyntheticGraph()
    graph.mail["m1"]["hasAttachments"] = True
    graph.files["m1"] = [attachment(data=b"12345678901")]
    state = {}
    with graph.reader(max_batch_attachment_bytes=10) as reader, pytest.raises(MailLimitError):
        reader.consume_mailbox(MAILBOX, state)
    assert state == {}
    assert not any(request.url.path.endswith("/$value") for request in graph.calls)


def test_resumed_cursor_for_another_mailbox_is_rejected_before_auth_leak():
    graph = SyntheticGraph()
    with graph.reader() as reader:
        result = reader.consume_mailbox(MAILBOX)
        tampered = result["state"]
        tampered["remaining"] = ["inbox-id"]
        tampered["folders"]["inbox-id"]["next_link"] = (
            graph.root + "/v1.0/users/" + INVOICE + "/mailFolders/inbox-id/messages?$skiptoken=private"
        )
        with pytest.raises(GraphReadError, match="approved resource"):
            reader.consume_mailbox(MAILBOX, tampered)
    assert not any(INVOICE in unquote(request.url.path) for request in graph.calls)


def test_missing_content_version_never_hides_later_body_changes():
    graph = SyntheticGraph("global")
    graph.mail["m1"].pop("changeKey")
    graph.mail["m1"].pop("lastModifiedDateTime")
    with graph.reader() as reader:
        first = reader.consume_mailbox(MAILBOX)
        graph.mail["m1"]["body"]["content"] = "IMPA 123456: revised price USD 21 / EA"
        second = reader.consume_mailbox(MAILBOX, first["state"])
    assert "USD 21" in second["messages"][0]["body"]

"""Synthetic PostgreSQL 17 acceptance tests. Never use an existing WorkMind database."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from apps.mcp_server import audit, email_analytics as analytics, server
from packages.database.base import Base
from packages.database.models import AgentActionLog, EmailLocation, EmailMessage, EmailRecipient, EmailThread, Mailbox

OWNER = "owner@example.test"
OTHER = "other@example.test"
MAILBOX_A = uuid.UUID(int=101)
MAILBOX_B = uuid.UUID(int=102)
MAILBOX_BULK = uuid.UUID(int=103)
MAILBOX_NAME = "Synthetic mailbox"
FIELDS = analytics.EmailAnalyticsFilters


def uid(n: int) -> uuid.UUID:
    return uuid.UUID(int=1000 + n)


def dt(value: str | None):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def message(n, received, sent, sender, *, mailbox=MAILBOX_A, folder="Canonical", subject=None, attached=False):
    return {
        "id": uid(n), "mailbox_id": mailbox, "outlook_entry_id": f"entry-{n}",
        "folder_path": folder, "subject": subject if subject is not None else f"Subject {n}",
        "sender_name": "Owner" if sender == OWNER else "External sender",
        "sender_email": sender, "sent_at": dt(sent), "received_at": dt(received),
        "body_text": "synthetic body that must not be returned", "content_hash": f"{n:064x}",
        "has_attachments": attached, "processing_status": "indexed",
    }


def recipient(n, address, name=None):
    return {"message_id": uid(n), "recipient_type": "to", "email": address, "display_name": name}


def location(n, path, entry):
    return {
        "message_id": uid(n), "outlook_store_id": f"store-{entry}",
        "store_display_name": f"Store {entry}", "outlook_entry_id": f"loc-{entry}",
        "folder_entry_id": f"folder-{entry}", "folder_path": path,
        "source_kind": "archive",
    }


@pytest.fixture(scope="module")
def isolated():
    url = os.environ.get("WORKMIND_ANALYTICS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Explicit isolated PostgreSQL analytics test database required")
    parsed = make_url(url)
    assert parsed.drivername == "postgresql+psycopg"
    assert parsed.host in {"localhost", "127.0.0.1", "::1"}
    assert parsed.database == "workmind_analytics_test"
    assert parsed.username == "analytics_test"
    admin = sa.create_engine(url)
    schema = f"analytics_test_{uuid.uuid4().hex}"
    created = False
    engine = None
    try:
        with admin.begin() as conn:
            version = int(conn.scalar(sa.text("SHOW server_version_num")))
            assert 170000 <= version < 180000
            conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        created = True
        engine = sa.create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
        tables = [
            Mailbox.__table__, EmailThread.__table__, EmailMessage.__table__,
            EmailRecipient.__table__, EmailLocation.__table__, AgentActionLog.__table__,
        ]
        Base.metadata.create_all(engine, tables=tables)
        with engine.begin() as conn:
            conn.execute(sa.insert(Mailbox), [
                {"id": MAILBOX_A, "name": MAILBOX_NAME},
                {"id": MAILBOX_B, "name": OTHER},
                {"id": MAILBOX_BULK, "name": "Synthetic bulk"},
            ])
            conn.execute(sa.insert(EmailMessage), [
                message(1, "2022-02-23T21:00:00Z", "2022-02-23T20:59:00Z",
                        "alice@example.test", folder="Stale canonical", subject="Literal %_ marker", attached=True),
                message(2, "2022-02-24T09:00:00Z", "2022-02-24T08:59:00Z", OWNER, folder="Sent"),
                message(3, "2022-02-24T09:00:00Z", "2022-02-24T08:58:00Z", "bob@example.test"),
                message(4, "2022-02-24T15:00:00Z", "2022-02-24T14:59:00Z", OWNER),
                message(5, "2022-02-24T20:59:59Z", "2022-02-24T20:58:00Z", "list@example.test", folder="Inbox"),
                message(6, "2022-02-24T21:00:00Z", "2022-02-24T20:59:00Z", "alice@example.test"),
                message(7, None, "2022-02-24T07:00:00Z", OWNER),
                message(8, None, None, None),
                message(9, None, None, "unknown-address"),
                message(10, "2022-02-23T20:59:59Z", "2022-02-23T20:58:00Z", "alice@example.test"),
                message(11, "2022-02-24T10:00:00Z", "2022-02-24T09:59:00Z",
                        "alice@example.test", mailbox=MAILBOX_B),
                message(12, "2022-10-30T00:30:00Z", "2022-10-30T00:29:00Z",
                        "alice@example.test", mailbox=MAILBOX_B),
                message(13, "2022-10-30T01:30:00Z", "2022-10-30T01:29:00Z",
                        "alice@example.test", mailbox=MAILBOX_B),
            ])
            conn.execute(sa.insert(EmailRecipient), [
                recipient(1, OWNER, "Owner"), recipient(1, "cc@example.test"),
                recipient(2, "bob@example.test"), recipient(3, OWNER),
                recipient(3, OWNER.upper()), recipient(4, OWNER),
                recipient(4, "bob@example.test"), recipient(5, "group@example.test"),
                recipient(6, OWNER), recipient(7, "bob@example.test"),
                recipient(10, OWNER), recipient(11, OTHER),
                recipient(12, OTHER), recipient(13, OTHER),
            ])
            conn.execute(sa.insert(EmailLocation), [
                location(1, "Primary/Inbox", "1"),
                location(1, "Archive/Inbox", "2"),
                location(1, "Archive/Inbox", "3"),
                location(4, "Primary/Inbox", "4"),
                location(4, "Primary/Sent", "5"),
            ])
        yield engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        if engine is not None:
            engine.dispose()
        if created:
            with admin.begin() as conn:
                conn.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.fixture
def archive(isolated, monkeypatch):
    engine, factory = isolated
    monkeypatch.setattr(analytics, "SessionLocal", factory)
    monkeypatch.setattr(audit, "SessionLocal", factory)
    monkeypatch.setattr(analytics, "get_settings", lambda: SimpleNamespace(
        outlook_account_smtp=OWNER, outlook_mailbox_name=MAILBOX_NAME,
    ))
    return engine


def day(**kwargs):
    values = {
        "mailbox": MAILBOX_NAME, "date_from": "2022-02-24", "date_to": "2022-02-25",
        "date_field": "received_at", "timezone": "Europe/Moscow",
    }
    values.update(kwargs)
    return FIELDS(**values)


def test_common_filter_contract():
    for value in [
        {"unexpected": True}, {"has_attachments": "false"},
        {"date_field": "created_at"}, {"direction": "guess"},
        {"sender": ""}, {"mailbox_address": "not-an-address"},
        {"timezone": "UTC; SELECT 1"},
    ]:
        with pytest.raises(ValidationError):
            FIELDS(**value)
    with pytest.raises(analytics.EmailAnalyticsError):
        analytics.list_emails(page_size=101)
    with pytest.raises(analytics.EmailAnalyticsError):
        analytics.aggregate_emails("arbitrary_sql")
    with pytest.raises(analytics.EmailAnalyticsError):
        analytics.aggregate_emails("sender", group_limit=201)


def test_count_time_filters_and_exact_dedup(archive):
    result = analytics.count_emails(day())
    assert result["count"] == 5
    assert result["date_from_utc"] == "2022-02-23T21:00:00+00:00"
    assert result["date_to_exclusive_utc"] == "2022-02-24T21:00:00+00:00"
    assert result["archive_only"] and not result["live_outlook_coverage_verified"]
    assert analytics.count_emails(day(date_field="archive_date"))["count"] == 6
    assert analytics.count_emails(day(date_field="sent_at"))["count"] == 6
    assert analytics.count_emails(day(sender="ALICE"))["count"] == 1
    assert analytics.count_emails(day(recipient=OWNER))["count"] == 3
    assert analytics.count_emails(day(folder="archive/"))["count"] == 1
    assert analytics.count_emails(day(folder="stale canonical"))["count"] == 0
    matched = analytics.list_emails(day(folder="archive/"))["results"][0]
    assert matched["folder_path"] == "Stale canonical"
    assert matched["folder_paths"] == ["Archive/Inbox"]
    assert matched["folder_paths_total"] == 1
    assert analytics.count_emails(day(folder="sent"))["count"] == 2
    assert analytics.count_emails(day(subject="%_"))["count"] == 1
    assert analytics.count_emails(day(subject="not found"))["count"] == 0
    assert analytics.count_emails(day(has_attachments=True))["count"] == 1
    assert analytics.count_emails(day(has_attachments=False))["count"] == 4
    explicit = day(date_from="2022-02-23T21:00:00+00:00", date_to="2022-02-24T21:00:00Z")
    assert analytics.count_emails(explicit)["count"] == 5


def test_direction_uses_identity_and_not_folder_names(archive):
    expected = {"incoming": 2, "outgoing": 1, "unknown": 1, "conflicting": 1}
    for direction, count in expected.items():
        result = analytics.count_emails(day(direction=direction))
        assert result["count"] == count
        assert result["direction_counts_before_filter"] == expected
        assert result["mailboxes"][0]["direction_identity_basis"] == "configured_account"
    result = analytics.aggregate_emails("direction", day())
    assert {g["value"]: g["count"] for g in result["groups"]} == expected
    # A mailbox name that looks like an address is not proof of ownership.
    b = day(mailbox=str(MAILBOX_B), direction="incoming")
    assert analytics.count_emails(b)["count"] == 0
    assert analytics.count_emails(b)["direction_counts_before_filter"]["unknown"] == 1
    b = day(mailbox=str(MAILBOX_B), mailbox_address=OTHER, direction="incoming")
    assert analytics.count_emails(b)["count"] == 1


def test_invalid_time_or_mailbox_is_error_not_zero(archive):
    for value in [
        day(date_from="2022-02-24T00:00:00"),
        day(date_to="2022-02-24"),
        day(date_from="2022-02-30"),
        day(timezone="Made/Up"),
        day(mailbox="missing"),
        day(mailbox=None, mailbox_address=OWNER),
    ]:
        with pytest.raises(analytics.EmailAnalyticsError):
            analytics.count_emails(value)


def test_listing_pagination_ties_nulls_and_cursor_binding(archive):
    filters = FIELDS(mailbox=MAILBOX_NAME)
    expected = analytics.list_emails(filters, page_size=100)
    assert expected["count"] == 10
    assert all("body_text" not in row and row["source_ref"] for row in expected["results"])
    assert [row["source_id"] for row in expected["results"][-2:]] == [str(uid(9)), str(uid(8))]
    result_ids = []
    cursor = None
    while True:
        result = analytics.list_emails(filters, page_size=2, cursor=cursor)
        assert not result["cross_page_snapshot"]
        result_ids.extend(row["source_id"] for row in result["results"])
        if not result["has_more"]:
            assert result["next_cursor"] is None
            break
        cursor = result["next_cursor"]
        assert cursor
        assert len(result_ids) <= 10
    assert result_ids == [row["source_id"] for row in expected["results"]]
    assert len(set(result_ids)) == 10
    first = analytics.list_emails(filters, page_size=1)
    cursor = first["next_cursor"]
    for bad in ["invalid", cursor[:5] + ("A" if cursor[5] != "A" else "B") + cursor[6:]]:
        with pytest.raises(analytics.EmailAnalyticsError, match="cursor"):
            analytics.list_emails(filters, page_size=1, cursor=bad)
    with pytest.raises(analytics.EmailAnalyticsError, match="cursor"):
        analytics.list_emails(day(), page_size=1, cursor=cursor)
    incoming = analytics.list_emails(day(direction="incoming"), page_size=1)
    assert incoming["count"] == 1 and incoming["has_more"]
    assert incoming["results"][0]["direction"] == "incoming"
    second = analytics.list_emails(day(direction="incoming"), cursor=incoming["next_cursor"])
    assert second["count"] == 1 and not second["has_more"]


def test_pagination_across_archive_change_has_no_global_snapshot(archive):
    filters = FIELDS(mailbox=str(MAILBOX_B))
    first = analytics.list_emails(filters, page_size=1)
    assert first["has_more"] and not first["cross_page_snapshot"]
    with archive.begin() as conn:
        conn.execute(sa.insert(EmailMessage), message(
            98, "2023-01-01T00:00:00Z", None, "new@example.test", mailbox=MAILBOX_B,
        ))
    try:
        continuation = analytics.list_emails(filters, page_size=100, cursor=first["next_cursor"])
        assert continuation["count"] == 2 and not continuation["has_more"]
        assert str(uid(98)) not in {row["source_id"] for row in continuation["results"]}
        assert analytics.count_emails(filters)["count"] == 4
        assert not continuation["cross_page_snapshot"]
    finally:
        with archive.begin() as conn:
            conn.execute(sa.delete(EmailMessage).where(EmailMessage.id == uid(98)))


def test_group_counts_limits_and_nonadditive_memberships(archive):
    result = analytics.aggregate_emails("sender", day(), group_limit=2)
    assert result["total_count"] == 5 and result["groups_truncated"]
    assert result["groups_total"] == 4 and result["groups_returned"] == 2
    assert result["group_counts_additive"]
    folders = analytics.aggregate_emails("folder", day())
    values = {row["value"]: row["count"] for row in folders["groups"]}
    assert values["Archive/Inbox"] == 1
    assert values["Primary/Inbox"] == 2
    assert values["Sent"] == 1
    assert folders["total_count"] == 5 and not folders["group_counts_additive"]
    assert sum(values.values()) > folders["total_count"]
    folder = analytics.aggregate_emails("folder", day(folder="archive"))
    assert folder["groups"] == [{"value": "Archive/Inbox", "count": 1}]
    recipients = analytics.aggregate_emails("recipient", day(recipient=OWNER))
    assert recipients["groups"] == [{"value": f"email:{OWNER}", "count": 3}]
    assert recipients["total_count"] == 3 and not recipients["group_counts_additive"]
    result = analytics.aggregate_emails("has_attachments", day())
    assert {row["value"]: row["count"] for row in result["groups"]} == {True: 1, False: 4}
    empty = analytics.aggregate_emails("subject", day(subject="not found"))
    assert empty["total_count"] == empty["groups_total"] == 0
    assert empty["groups"] == [] and not empty["groups_truncated"]


def test_named_timezone_and_dst_repeated_hour(archive):
    filters = FIELDS(
        mailbox=str(MAILBOX_B), date_from="2022-10-30", date_to="2022-10-31",
        date_field="received_at", timezone="Europe/Amsterdam",
    )
    result = analytics.aggregate_emails("hour", filters)
    assert result["date_from_utc"] == "2022-10-29T22:00:00+00:00"
    assert result["date_to_exclusive_utc"] == "2022-10-30T23:00:00+00:00"
    assert result["groups"] == [
        {"value": "2022-10-30T00:00:00+00:00", "count": 1, "local_start": "2022-10-30T02:00:00+02:00"},
        {"value": "2022-10-30T01:00:00+00:00", "count": 1, "local_start": "2022-10-30T02:00:00+01:00"},
    ]
    assert analytics.aggregate_emails("hour_of_day", filters)["groups"] == [
        {"value": 2, "count": 2},
    ]
    assert analytics.aggregate_emails("day", filters)["groups"] == [
        {"value": "2022-10-29T22:00:00+00:00", "count": 2, "local_start": "2022-10-30T00:00:00+02:00"},
    ]


def test_repeatable_read_transaction_and_timeout(archive, monkeypatch):
    with analytics._snapshot(day()) as (session, _):
        assert session.scalar(sa.text("SHOW transaction_read_only")) == "on"
        assert session.scalar(sa.text("SHOW transaction_isolation")) == "repeatable read"
        assert session.scalar(sa.text("SHOW statement_timeout")) == "15s"
    # Concurrent writes must not change aggregate's second statement's snapshot.
    inserted = False
    original = analytics._count

    def count_then_insert(session, base):
        nonlocal inserted
        result = original(session, base)
        if not inserted:
            with archive.begin() as conn:
                conn.execute(sa.insert(EmailMessage), message(
                    99, "2022-02-24T12:00:00Z", None, "new@example.test",
                ))
            inserted = True
        return result

    monkeypatch.setattr(analytics, "_count", count_then_insert)
    try:
        result = analytics.aggregate_emails("subject", day())
        assert result["total_count"] == 5
        assert sum(g["count"] for g in result["groups"]) == 5
    finally:
        if inserted:
            with archive.begin() as conn:
                conn.execute(sa.delete(EmailMessage).where(EmailMessage.id == uid(99)))
    monkeypatch.setattr(analytics, "STATEMENT_TIMEOUT_MS", 5)
    with pytest.raises(analytics.EmailAnalyticsError, match="timed out"):
        with analytics._snapshot(day()) as (session, _):
            session.execute(sa.text("SELECT pg_sleep(0.1)"))


def test_mcp_contract_and_audit(archive):
    tools = asyncio.run(server.mcp.list_tools())
    names = {tool.name for tool in tools}
    assert len(names) == 28
    new = {"count_workmind_emails", "list_workmind_emails", "aggregate_workmind_emails"}
    assert new <= names and {"search_workmind", "search_emails", "get_email_by_id"} <= names
    schemas = {tool.name: tool.inputSchema for tool in tools if tool.name in new}
    for schema in schemas.values():
        assert "filters" in schema["properties"]
        assert schema["$defs"]["EmailAnalyticsFilters"]["additionalProperties"] is False
    assert server.count_workmind_emails(day())["count"] == 5
    first = server.list_workmind_emails(day(), page_size=1)
    assert first["ok"] and first["next_cursor"]
    assert server.list_workmind_emails(day(), page_size=1, cursor=first["next_cursor"])["ok"]
    assert server.aggregate_workmind_emails("direction", day())["total_count"] == 5
    with archive.connect() as conn:
        recorded = set(conn.scalars(sa.select(AgentActionLog.tool_name)))
        assert new <= recorded


def test_stdio_mcp_analytics_roundtrip(archive, tmp_path):
    with archive.connect() as conn:
        schema = conn.scalar(sa.text("SELECT current_schema()"))
    assert schema.startswith("analytics_test_")
    url = archive.url.update_query_dict({"options": f"-csearch_path={schema}"})
    env = {
        **os.environ,
        "DATABASE_URL": url.render_as_string(hide_password=False),
        "WORKMIND_HOME": str(tmp_path / "workmind"),
        "OUTLOOK_ACCOUNT_SMTP": OWNER,
        "OUTLOOK_MAILBOX_NAME": MAILBOX_NAME,
        "QDRANT_URL": "http://127.0.0.1:1",
        "EMBEDDING_SERVICE_URL": "http://127.0.0.1:1",
    }
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "apps.mcp_server.server"],
        cwd=str(Path(__file__).resolve().parents[1]), env=env,
    )

    def unpack(result):
        assert not result.isError
        value = result.structuredContent
        if not isinstance(value, dict):
            value = json.loads(next(item.text for item in result.content if item.type == "text"))
        if set(value) == {"result"} and isinstance(value["result"], dict):
            value = value["result"]
        return value

    async def roundtrip():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listing = await session.list_tools()
                assert len(listing.tools) == 28 and not listing.nextCursor
                args = {"filters": day().model_dump(mode="json")}
                result = unpack(await session.call_tool("count_workmind_emails", arguments=args))
                assert result["count"] == 5
                first = unpack(await session.call_tool(
                    "list_workmind_emails", arguments={**args, "page_size": 1},
                ))
                assert first["has_more"] and first["next_cursor"]
                second = unpack(await session.call_tool(
                    "list_workmind_emails", arguments={
                        **args, "page_size": 1, "cursor": first["next_cursor"],
                    },
                ))
                assert first["results"][0]["source_id"] != second["results"][0]["source_id"]
                aggregate = unpack(await session.call_tool(
                    "aggregate_workmind_emails", arguments={**args, "group_by": "direction"},
                ))
                assert aggregate["total_count"] == 5
                invalid = await session.call_tool(
                    "count_workmind_emails", arguments={"filters": {"typo": 123}},
                )
                assert invalid.isError or unpack(invalid).get("ok") is False

    asyncio.run(asyncio.wait_for(roundtrip(), timeout=120))


def test_metadata_scale_120000_without_qdrant(archive):
    n = 120_000
    with archive.begin() as conn:
        conn.execute(sa.text("""
            INSERT INTO email_messages
                (id, mailbox_id, outlook_entry_id, folder_path, subject, sender_name, sender_email,
                 sent_at, received_at, body_text, content_hash, has_attachments, processing_status)
            SELECT gen_random_uuid(), :mailbox, 'bulk-' || i, 'Bulk/Inbox', 'Subject ' || (i % 20),
                   'Bulk sender', 'sender@example.test',
                   timestamptz '2022-01-01 00:00:00+00' + (i || ' minutes')::interval,
                   timestamptz '2022-01-01 00:00:00+00' + (i || ' minutes')::interval,
                   repeat('x', 500), repeat('0',64), false, 'indexed'
            FROM generate_series(1, :n) AS i
        """), {"mailbox": MAILBOX_BULK, "n": n})
        conn.execute(sa.text("""
            INSERT INTO email_recipients (id, message_id, recipient_type, email)
            SELECT gen_random_uuid(), m.id, 'to', addresses.email
            FROM email_messages m CROSS JOIN
                 (VALUES ('owner@example.test'), ('other@example.test')) AS addresses(email)
            WHERE m.mailbox_id = :mailbox
        """), {"mailbox": MAILBOX_BULK})
        conn.execute(sa.text("""
            INSERT INTO email_locations
                (id, message_id, outlook_store_id, store_display_name, outlook_entry_id,
                 folder_entry_id, folder_path, source_kind)
            SELECT gen_random_uuid(), m.id, paths.store, paths.store,
                   m.outlook_entry_id, paths.store, paths.path, 'archive'
            FROM email_messages m CROSS JOIN
                 (VALUES ('bulk-primary','Bulk/Inbox'),('bulk-archive','Bulk/Archive')) AS paths(store,path)
            WHERE m.mailbox_id = :mailbox
        """), {"mailbox": MAILBOX_BULK})
        for table in ("email_messages", "email_recipients", "email_locations"):
            conn.execute(sa.text(f"ANALYZE {table}"))
    filters = FIELDS(
        mailbox=str(MAILBOX_BULK), mailbox_address=OWNER, recipient=OWNER,
        folder="bulk/", direction="incoming",
    )
    started = time.monotonic()
    assert analytics.count_emails(filters)["count"] == n
    result = analytics.aggregate_emails("folder", filters)
    assert result["total_count"] == n and len(result["groups"]) == 2
    assert all(g["count"] == n for g in result["groups"])
    first = analytics.list_emails(filters, page_size=100)
    assert first["count"] == 100 and first["has_more"]
    second = analytics.list_emails(filters, page_size=100, cursor=first["next_cursor"])
    assert second["count"] == 100
    assert not {x["source_id"] for x in first["results"]} & {
        x["source_id"] for x in second["results"]
    }
    print(f"Analytics 120k synthetic rows, count + folder aggregate + two pages: {time.monotonic()-started:.3f}s")
    # Inspect the actual metadata-only query plan on a large isolated archive.
    with analytics._snapshot(filters) as (session, ctx):
        _, base = analytics._matching(analytics._eligible(ctx), ctx)
        statement = sa.select(sa.func.count()).select_from(base)
        sql = str(statement.compile(
            dialect=archive.dialect, compile_kwargs={"literal_binds": True}
        ))
        assert "body_text" not in sql and "document_chunks" not in sql
        plan = session.scalar(sa.text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql))
        assert plan[0]["Execution Time"] < analytics.STATEMENT_TIMEOUT_MS
        print(f"Analytics count plan execution: {plan[0]['Execution Time']:.3f} ms")

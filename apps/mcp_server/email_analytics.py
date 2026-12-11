"""Bounded PostgreSQL-only archive analytics. No source mutations or vector search."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import (
    DateTime, Integer, Text, and_, case, cast, distinct, func, literal, or_, select, text,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from packages.common.config import get_settings
from packages.database.models import EmailLocation, EmailMessage, EmailRecipient, Mailbox
from packages.database.session import SessionLocal

DateField = Literal["archive_date", "sent_at", "received_at"]
Direction = Literal["all", "incoming", "outgoing", "unknown", "conflicting"]
DIRECTIONS = ("incoming", "outgoing", "unknown", "conflicting")
GROUPS = (
    "hour", "day", "week", "month", "hour_of_day", "mailbox", "sender",
    "recipient", "folder", "subject", "direction", "has_attachments",
)
GroupBy = Literal[
    "hour", "day", "week", "month", "hour_of_day", "mailbox", "sender",
    "recipient", "folder", "subject", "direction", "has_attachments",
]
SMTP_PATTERN = r"^[^@\s<>]+@[^@\s<>.]+(?:[.][^@\s<>.]+)+$"
MAX_MAILBOXES = 100
MAX_PAGE_SIZE = 100
MAX_GROUPS = 200
MAX_RESPONSE_BYTES = 512 * 1024
MAX_FOLDER_PATHS_PER_EMAIL = 20
MAX_CURSOR_CHARS = 2048
STATEMENT_TIMEOUT_MS = 15_000
LOCK_TIMEOUT_MS = 2_000
_CURSOR_KEY = secrets.token_bytes(32)
_SORT_ORDER = "selected_time_desc_nulls_last,source_id_desc"

M = EmailMessage.__table__.c
R = EmailRecipient.__table__.c
L = EmailLocation.__table__.c


class EmailAnalyticsError(ValueError):
    """Controlled validation, cursor, or archive query error."""


def _smtp(value: str | None) -> str | None:
    normalized = (value or "").strip().lower()
    return normalized if re.fullmatch(SMTP_PATTERN, normalized) else None


class EmailAnalyticsFilters(BaseModel):
    """Shared filters. Bounds are [date_from, date_to), even for date-only values."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    mailbox: str | None = Field(
        default=None, min_length=1, max_length=255,
        description="Exact stored mailbox name (case-insensitive) or UUID; omit for all.",
    )
    mailbox_address: str | None = Field(
        default=None, min_length=1, max_length=320,
        description="Explicitly confirmed SMTP identity for one selected mailbox only.",
    )
    date_field: DateField = Field(
        default="archive_date", description="archive_date = received_at or sent_at.",
    )
    date_from: str | None = Field(default=None, min_length=1, max_length=64)
    date_to: str | None = Field(default=None, min_length=1, max_length=64)
    timezone: str = Field(
        default="UTC", min_length=1, max_length=128,
        description="PostgreSQL named time zone for date-only bounds and calendar buckets.",
    )
    sender: str | None = Field(default=None, min_length=1, max_length=512)
    recipient: str | None = Field(default=None, min_length=1, max_length=512)
    folder: str | None = Field(default=None, min_length=1, max_length=1024)
    subject: str | None = Field(default=None, min_length=1, max_length=512)
    direction: Direction = "all"
    has_attachments: bool | None = None

    @field_validator("mailbox_address")
    @classmethod
    def validate_address(cls, value: str | None) -> str | None:
        if value is not None and _smtp(value) is None:
            raise ValueError("mailbox_address must be an SMTP-shaped address")
        return _smtp(value)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        if re.fullmatch(r"[A-Za-z0-9_+./-]+", value) is None:
            raise ValueError("timezone must be a named PostgreSQL time zone")
        return value


@dataclass(frozen=True)
class ArchiveContext:
    filters: EmailAnalyticsFilters
    mailboxes: list[dict[str, Any]]
    date_from: datetime | None
    date_to: datetime | None
    snapshot_at: datetime

    @property
    def identities(self) -> dict[uuid.UUID, str]:
        return {
            uuid.UUID(row["mailbox_id"]): row["direction_address"]
            for row in self.mailboxes
            if row["direction_address"] is not None
        }

    def scope(self) -> dict[str, Any]:
        return {
            "filters": self.filters.model_dump(mode="json"),
            "mailboxes": self.mailboxes,
            "date_from_utc": _iso(self.date_from),
            "date_to_exclusive_utc": _iso(self.date_to),
            "date_field": self.filters.date_field,
            "timezone": self.filters.timezone,
            "count_unit": "unique_email_message_id",
            "folder_policy": "recorded_locations_else_canonical_path",
            "direction_policy": (
                "configured_or_explicit_mailbox_address; sender_and_recipient_evidence; "
                "folder names are not direction evidence; self-addressed is conflicting"
            ),
            "archive_only": True,
            "live_outlook_coverage_verified": False,
        }

    def evidence(self) -> dict[str, Any]:
        return {
            **self.scope(),
            "snapshot_at": _iso(self.snapshot_at),
            "archive_snapshot_consistent": True,
        }


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _parse_aware(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError("missing offset")
        return result.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise EmailAnalyticsError("Datetime bounds must have an explicit UTC offset.") from exc


def _bound(session: Session, value: str | None, timezone: str) -> datetime | None:
    if value is None:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            local_midnight = datetime.combine(date.fromisoformat(value), time.min)
        except ValueError as exc:
            raise EmailAnalyticsError("Invalid calendar date.") from exc
        # PostgreSQL supplies IANA rules even when Windows has no system tzdata.
        # PostgreSQL resolves ambiguous/nonexistent local times by its standard-time rule.
        resolved = session.scalar(select(func.timezone(
            timezone,
            cast(literal(local_midnight), DateTime(timezone=False)),
            type_=DateTime(timezone=True),
        )))
        return resolved.astimezone(UTC)
    return _parse_aware(value)


def _mailbox_scope(session: Session, filters: EmailAnalyticsFilters) -> list[dict[str, Any]]:
    if filters.mailbox_address is not None and filters.mailbox is None:
        raise EmailAnalyticsError("mailbox_address requires one explicitly selected mailbox.")
    stmt = select(Mailbox.id, Mailbox.name)
    if filters.mailbox is not None:
        try:
            identifier = uuid.UUID(filters.mailbox)
        except ValueError:
            stmt = stmt.where(func.lower(Mailbox.name) == func.lower(literal(filters.mailbox)))
        else:
            stmt = stmt.where(Mailbox.id == identifier)
    rows = session.execute(stmt.order_by(Mailbox.id).limit(MAX_MAILBOXES + 1)).all()
    if filters.mailbox is not None and len(rows) != 1:
        raise EmailAnalyticsError("Mailbox selector must resolve to exactly one archived mailbox.")
    if len(rows) > MAX_MAILBOXES:
        raise EmailAnalyticsError("Too many mailboxes; select a mailbox explicitly.")

    settings = get_settings()
    configured_address = _smtp(settings.outlook_account_smtp)
    configured_name = settings.outlook_mailbox_name.strip() or (
        configured_address or ""
    )
    # A configured identity belongs only to a unique matching logical mailbox.
    # An arbitrary SMTP-looking display label alone is not proof of account ownership.
    configured_matches = 0
    if configured_address and configured_name:
        configured_matches = int(session.scalar(
            select(func.count()).select_from(Mailbox).where(
                func.lower(Mailbox.name) == func.lower(literal(configured_name))
            )
        ) or 0)
    result = []
    for identifier, name in rows:
        identity = None
        basis = "unresolved"
        if filters.mailbox_address is not None:
            identity = filters.mailbox_address
            basis = "explicit_caller_confirmed"
        elif (
            configured_matches == 1
            and name.casefold() == configured_name.casefold()
            and configured_address is not None
        ):
            identity = configured_address
            basis = "configured_account"
        result.append({
            "mailbox_id": str(identifier), "name": name,
            "direction_address": identity, "direction_identity_basis": basis,
        })
    return result


@contextmanager
def _snapshot(filters: EmailAnalyticsFilters | None) -> Iterator[tuple[Session, ArchiveContext]]:
    resolved = filters if filters is not None else EmailAnalyticsFilters()
    if not isinstance(resolved, EmailAnalyticsFilters):
        raise EmailAnalyticsError("filters must be an EmailAnalyticsFilters object.")
    try:
        with SessionLocal() as session:
            # First command of the transaction. No data writes or persistent session changes.
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            session.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT_MS}ms'"))
            session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_MS}ms'"))
            session.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            snapshot_at = session.scalar(select(func.transaction_timestamp()))
            zone_exists = session.scalar(text(
                "SELECT EXISTS (SELECT 1 FROM pg_timezone_names WHERE name = :zone)"
            ), {"zone": resolved.timezone})
            if not zone_exists:
                raise EmailAnalyticsError("Unknown named time zone.")
            lower = _bound(session, resolved.date_from, resolved.timezone)
            upper = _bound(session, resolved.date_to, resolved.timezone)
            if lower is not None and upper is not None and lower >= upper:
                raise EmailAnalyticsError("date_from must be earlier than exclusive date_to.")
            context = ArchiveContext(
                resolved, _mailbox_scope(session, resolved), lower, upper, snapshot_at,
            )
            yield session, context
            # Session close rolls back the read-only transaction; never commit.
    except DBAPIError as exc:
        sqlstate = getattr(exc.orig, "sqlstate", None)
        if sqlstate == "57014":
            raise EmailAnalyticsError("Archive query timed out; narrow the filters.") from exc
        if sqlstate == "55P03":
            raise EmailAnalyticsError("Archive query was blocked; retry later.") from exc
        # Avoid exposing raw SQL, database connection details or values to the agent.
        raise EmailAnalyticsError("PostgreSQL archive query failed.") from exc


def _contains(column, value: str):
    # Literal case-insensitive substring, not SQL wildcard or regex input.
    return func.strpos(func.lower(column), func.lower(literal(value))) > 0


def _person_matches(email, name, value: str):
    return or_(_contains(email, value), _contains(name, value))


def _selected_time(field: DateField):
    if field == "sent_at":
        return M.sent_at
    if field == "received_at":
        return M.received_at
    return func.coalesce(M.received_at, M.sent_at)


def _eligible(ctx: ArchiveContext):
    f = ctx.filters
    timestamp = _selected_time(f.date_field)
    conditions = [M.mailbox_id.in_([uuid.UUID(row["mailbox_id"]) for row in ctx.mailboxes])]
    if ctx.date_from is not None:
        conditions.append(timestamp >= ctx.date_from)
    if ctx.date_to is not None:
        conditions.append(timestamp < ctx.date_to)
    if f.sender is not None:
        conditions.append(_person_matches(M.sender_email, M.sender_name, f.sender))
    if f.subject is not None:
        conditions.append(_contains(M.subject, f.subject))
    if f.recipient is not None:
        matching_recipients = select(R.message_id).where(
            _person_matches(R.email, R.display_name, f.recipient)
        )
        conditions.append(M.id.in_(matching_recipients))
    if f.folder is not None:
        locations = select(L.message_id)
        matching_locations = locations.where(_contains(L.folder_path, f.folder))
        conditions.append(or_(
            M.id.in_(matching_locations),
            and_(~M.id.in_(locations), _contains(M.folder_path, f.folder)),
        ))
    if f.has_attachments is not None:
        conditions.append(M.has_attachments.is_(f.has_attachments))
    # No ORM entity loading: never fetch message bodies, attachments or chunks.
    return select(
        M.id.label("source_id"), M.mailbox_id, M.thread_id, M.subject,
        M.sender_name, M.sender_email, M.folder_path, M.sent_at, M.received_at,
        M.has_attachments, M.processing_status, timestamp.label("selected_time"),
    ).where(*conditions).cte("eligible_emails")


def _normalized_address(column):
    return func.lower(func.btrim(column))


def _classify(base, ctx: ArchiveContext):
    if not ctx.identities:
        return select(*base.c, literal("unknown").label("direction")).cte("classified_emails")
    owner = case(ctx.identities, value=base.c.mailbox_id, else_=cast(literal(None), Text))
    owned = select(*base.c, owner.label("owner_address")).cte("owned_emails")
    recipient = _normalized_address(R.email)
    recipient_valid = recipient.op("~")(SMTP_PATTERN)
    # One grouped pass over recipients, not N unindexed per-message scans.
    roles = select(
        R.message_id.label("source_id"),
        func.bool_or(and_(recipient_valid, recipient == owned.c.owner_address)).label("to_owner"),
        func.bool_or(and_(recipient_valid, recipient != owned.c.owner_address)).label("to_other"),
    ).select_from(EmailRecipient.__table__.join(
        owned, R.message_id == owned.c.source_id,
    )).where(owned.c.owner_address.is_not(None)).group_by(R.message_id).cte("recipient_roles")
    sender = _normalized_address(owned.c.sender_email)
    sender_valid = sender.op("~")(SMTP_PATTERN)
    from_owner = and_(sender_valid, sender == owned.c.owner_address)
    from_other = and_(sender_valid, sender != owned.c.owner_address)
    direction = case(
        (and_(from_owner, roles.c.to_owner.is_(True)), "conflicting"),
        (and_(from_owner, roles.c.to_other.is_(True)), "outgoing"),
        (and_(from_other, roles.c.to_owner.is_(True)), "incoming"),
        else_="unknown",
    )
    return select(
        *(owned.c[column.name] for column in base.c),
        direction.label("direction"),
    ).select_from(owned.outerjoin(
        roles, owned.c.source_id == roles.c.source_id,
    )).cte("classified_emails")


def _matching(base, ctx: ArchiveContext, *, classify: bool = False):
    if ctx.filters.direction != "all" or classify:
        base = _classify(base, ctx)
    if ctx.filters.direction != "all":
        return base, select(*base.c).where(
            base.c.direction == ctx.filters.direction
        ).cte("filtered_emails")
    return base, base


def _direction_counts(session: Session, classified) -> dict[str, int]:
    counts = dict.fromkeys(DIRECTIONS, 0)
    for direction, count in session.execute(
        select(classified.c.direction, func.count()).group_by(classified.c.direction)
    ):
        counts[direction] = int(count)
    return counts


def _count(session: Session, base) -> int:
    return int(session.scalar(select(func.count()).select_from(base)) or 0)


def _bounded(value: dict[str, Any]) -> dict[str, Any]:
    if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise EmailAnalyticsError("Response exceeds the size budget; reduce the page or group limit.")
    return value


def count_emails(filters: EmailAnalyticsFilters | None = None) -> dict[str, Any]:
    with _snapshot(filters) as (session, ctx):
        before, filtered = _matching(_eligible(ctx), ctx)
        evidence = ctx.evidence()
        if ctx.filters.direction == "all":
            count = _count(session, filtered)
        else:
            directions = _direction_counts(session, before)
            evidence["direction_counts_before_filter"] = directions
            count = directions[ctx.filters.direction]
        return _bounded({
            "ok": True, "count": count, "count_semantics": "total_unique_matching_messages",
            **evidence,
        })


def _scope_hash(ctx: ArchiveContext) -> str:
    data = {"scope": ctx.scope(), "order": _SORT_ORDER}
    return hashlib.sha256(json.dumps(
        data, sort_keys=True, ensure_ascii=True, separators=(",", ":")
    ).encode("ascii")).hexdigest()


def _make_cursor(ctx: ArchiveContext, timestamp: datetime | None, source_id: uuid.UUID) -> str:
    raw = json.dumps({
        "v": 1, "scope": _scope_hash(ctx), "t": _iso(timestamp), "id": str(source_id),
    }, sort_keys=True, separators=(",", ":")).encode("ascii")
    signature = hmac.digest(_CURSOR_KEY, raw, "sha256")
    return base64.urlsafe_b64encode(raw + signature).decode("ascii")


def _read_cursor(ctx: ArchiveContext, cursor: str) -> tuple[datetime | None, uuid.UUID]:
    try:
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_CURSOR_CHARS:
            raise ValueError("length")
        data = base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True)
        if len(data) <= 32:
            raise ValueError("length")
        raw, signature = data[:-32], data[-32:]
        if not hmac.compare_digest(signature, hmac.digest(_CURSOR_KEY, raw, "sha256")):
            raise ValueError("signature")
        value = json.loads(raw)
        if (
            not isinstance(value, dict) or set(value) != {"v", "scope", "t", "id"}
            or value["v"] != 1 or value["scope"] != _scope_hash(ctx)
            or not isinstance(value["id"], str)
            or (value["t"] is not None and not isinstance(value["t"], str))
        ):
            raise ValueError("scope")
        timestamp = _parse_aware(value["t"]) if value["t"] is not None else None
        return timestamp, uuid.UUID(value["id"])
    except (ValueError, TypeError, UnicodeError, binascii.Error, OverflowError) as exc:
        raise EmailAnalyticsError(
            "Invalid or expired cursor, or filters changed; start a new listing."
        ) from exc


def _page(base, ctx: ArchiveContext, page_size: int, cursor: str | None):
    stmt = select(*base.c)
    if cursor is not None:
        timestamp, identifier = _read_cursor(ctx, cursor)
        t, i = base.c.selected_time, base.c.source_id
        after = (
            and_(t.is_(None), i < identifier)
            if timestamp is None else or_(
                t < timestamp, and_(t == timestamp, i < identifier), t.is_(None)
            )
        )
        stmt = stmt.where(after)
    return stmt.order_by(
        base.c.selected_time.desc().nulls_last(), base.c.source_id.desc()
    ).limit(page_size + 1).cte("page_emails")


def _integer_range(value: int, name: str, maximum: int) -> None:
    if type(value) is not int or not 1 <= value <= maximum:
        raise EmailAnalyticsError(f"{name} must be an integer from 1 to {maximum}.")


def _json_value(value):
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _page_folders(session: Session, rows, folder: str | None) -> dict[uuid.UUID, dict]:
    """Report observed paths without returning an unbounded location list."""
    if not rows:
        return {}
    ids = [row["source_id"] for row in rows]
    paths = select(L.message_id, L.folder_path).where(L.message_id.in_(ids))
    if folder is not None:
        paths = paths.where(_contains(L.folder_path, folder))
    paths = paths.distinct().subquery("distinct_page_paths")
    ranked = select(
        paths.c.message_id, paths.c.folder_path,
        func.row_number().over(
            partition_by=paths.c.message_id, order_by=paths.c.folder_path.asc()
        ).label("position"),
        func.count().over(partition_by=paths.c.message_id).label("total"),
    ).subquery("ranked_page_paths")
    output: dict[uuid.UUID, dict] = {}
    for entry in session.execute(
        select(ranked.c.message_id, ranked.c.folder_path, ranked.c.total)
        .where(ranked.c.position <= MAX_FOLDER_PATHS_PER_EMAIL)
        .order_by(ranked.c.message_id, ranked.c.position)
    ):
        item = output.setdefault(entry.message_id, {
            "folder_paths": [], "folder_paths_total": int(entry.total),
            "folder_paths_basis": "recorded_locations",
        })
        item["folder_paths"].append(entry.folder_path)
    for row in rows:
        item = output.setdefault(row["source_id"], {
            "folder_paths": [row["folder_path"]], "folder_paths_total": 1,
            "folder_paths_basis": "canonical_fallback",
        })
        item["folder_paths_truncated"] = len(item["folder_paths"]) < item["folder_paths_total"]
    return output


def list_emails(
    filters: EmailAnalyticsFilters | None = None,
    page_size: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    _integer_range(page_size, "page_size", MAX_PAGE_SIZE)
    with _snapshot(filters) as (session, ctx):
        eligible = _eligible(ctx)
        if ctx.filters.direction == "all":
            # Classify only the bounded page when direction is not a predicate.
            page = _classify(_page(eligible, ctx, page_size, cursor), ctx)
        else:
            _, filtered = _matching(eligible, ctx)
            page = _page(filtered, ctx, page_size, cursor)
        rows = session.execute(select(*page.c).order_by(
            page.c.selected_time.desc().nulls_last(), page.c.source_id.desc()
        )).mappings().all()
        has_more = len(rows) > page_size
        visible = rows[:page_size]
        mailbox_names = {row["mailbox_id"]: row["name"] for row in ctx.mailboxes}
        results = []
        folders = _page_folders(session, visible, ctx.filters.folder)
        for row in visible:
            result = {key: _json_value(value) for key, value in row.items()}
            result.update({
                "source_type": "email",
                "source_ref": f"workmind://email/{row['source_id']}",
                "mailbox_name": mailbox_names[str(row["mailbox_id"])],
                "date": _iso(row["received_at"] or row["sent_at"]),
                **folders[row["source_id"]],
            })
            results.append(result)
        next_cursor = (
            _make_cursor(ctx, visible[-1]["selected_time"], visible[-1]["source_id"])
            if has_more else None
        )
        return _bounded({
            "ok": True, "count": len(results), "page_size": page_size,
            "count_semantics": "returned_page_size",
            "folder_paths_scope": "matching" if ctx.filters.folder is not None else "all_recorded",
            "results": results, "has_more": has_more, "next_cursor": next_cursor,
            "sort_order": _SORT_ORDER, "cross_page_snapshot": False,
            "pagination_note": (
                "Stable for unchanged matching rows; each page has a new archive snapshot. "
                "Concurrent sync may change later pages. Cursor is valid in this MCP process only."
            ),
            **ctx.evidence(),
        })


def _person_key(email, name):
    address = func.nullif(_normalized_address(email), "")
    display = func.nullif(func.lower(func.btrim(name)), "")
    return case(
        (address.is_not(None), literal("email:") + address),
        (display.is_not(None), literal("name:") + display),
        else_=cast(literal(None), Text),
    )


def _group_query(filtered, ctx: ArchiveContext, group_by: GroupBy, limit: int):
    columns = filtered.c
    from_ = filtered
    condition = None
    multi = group_by in {"recipient", "folder"}
    if group_by in {"hour", "day", "week", "month"}:
        value = func.date_trunc(
            group_by, columns.selected_time, ctx.filters.timezone,
            type_=DateTime(timezone=True),
        )
    elif group_by == "hour_of_day":
        value = cast(func.extract(
            "hour", func.timezone(ctx.filters.timezone, columns.selected_time)
        ), Integer)
    elif group_by == "sender":
        value = _person_key(columns.sender_email, columns.sender_name)
    elif group_by == "recipient":
        from_ = filtered.outerjoin(EmailRecipient.__table__, R.message_id == columns.source_id)
        value = _person_key(R.email, R.display_name)
        if ctx.filters.recipient is not None:
            condition = _person_matches(R.email, R.display_name, ctx.filters.recipient)
    elif group_by == "folder":
        from_ = filtered.outerjoin(EmailLocation.__table__, L.message_id == columns.source_id)
        value = func.coalesce(L.folder_path, columns.folder_path)
        if ctx.filters.folder is not None:
            condition = _contains(value, ctx.filters.folder)
    elif group_by == "mailbox":
        value = cast(columns.mailbox_id, Text)
    elif group_by == "subject":
        value = columns.subject
    elif group_by == "direction":
        value = columns.direction
    elif group_by == "has_attachments":
        value = columns.has_attachments
    else:
        raise EmailAnalyticsError("Unsupported group_by.")
    count = func.count(distinct(columns.source_id)) if multi else func.count()
    stmt = select(value.label("value"), count.label("count")).select_from(from_).group_by(value)
    if condition is not None:
        stmt = stmt.where(condition)
    grouped = stmt.subquery("email_groups")
    chronological = group_by in {"hour", "day", "week", "month", "hour_of_day"}
    ordering = (
        (grouped.c.value.asc().nulls_last(),) if chronological else
        (grouped.c.count.desc(), grouped.c.value.asc().nulls_last())
    )
    projected = [
        grouped.c.value, grouped.c.count, func.count().over().label("groups_total"),
    ]
    if group_by in {"hour", "day", "week", "month"}:
        projected.append(func.timezone(
            ctx.filters.timezone, grouped.c.value, type_=DateTime(timezone=False),
        ).label("local_value"))
    return select(*projected).order_by(*ordering).limit(limit)


def aggregate_emails(
    group_by: GroupBy,
    filters: EmailAnalyticsFilters | None = None,
    group_limit: int = 100,
) -> dict[str, Any]:
    if group_by not in GROUPS:
        raise EmailAnalyticsError("Unsupported group_by.")
    _integer_range(group_limit, "group_limit", MAX_GROUPS)
    with _snapshot(filters) as (session, ctx):
        before, filtered = _matching(
            _eligible(ctx), ctx, classify=group_by == "direction",
        )
        evidence = ctx.evidence()
        if ctx.filters.direction != "all":
            direction_counts = _direction_counts(session, before)
            evidence["direction_counts_before_filter"] = direction_counts
            total = direction_counts[ctx.filters.direction]
        else:
            total = _count(session, filtered)
        rows = session.execute(_group_query(filtered, ctx, group_by, group_limit)).all()
        groups_total = int(rows[0].groups_total) if rows else 0
        groups = []
        for row in rows:
            item = {"value": _json_value(row.value), "count": int(row.count)}
            if group_by in {"hour", "day", "week", "month"}:
                if row.value is None:
                    item["local_start"] = None
                else:
                    offset = row.local_value - row.value.astimezone(UTC).replace(tzinfo=None)
                    item["local_start"] = row.local_value.replace(tzinfo=timezone(offset)).isoformat()
            groups.append(item)
        return _bounded({
            "ok": True, "group_by": group_by, "total_count": total,
            "count_semantics": "total_unique_matching_messages",
            "groups": groups, "groups_total": groups_total,
            "groups_returned": len(groups), "groups_truncated": len(groups) < groups_total,
            "group_limit": group_limit, "group_counts_additive": group_by not in {"folder", "recipient"},
            **evidence,
        })

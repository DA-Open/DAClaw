"""Public Inbox projection events contain only an item ID, type and version."""
from hashlib import sha256

from ..contracts import Event, EventType, canonical_json

INBOX_SOURCE = "harness:inbox"
INBOX_MUTATION_SOURCE = "harness:inbox-mutation"


def inbox_mutation(scope_id, item_id, now, change):
    # The repository writes this marker with the input mutation. The public
    # projection additionally requires current authority at the read boundary.
    return Event(scope_id=scope_id, type=EventType.INBOX_CHANGED, source=INBOX_MUTATION_SOURCE,
                 payload={"id": item_id, "type": change}, occurred_at=now, received_at=now)


def projection_changes(scope_id, views, latest, now):
    for item_id in sorted(views.keys() | latest.keys()):
        previous = latest.get(item_id)
        row = views.get(item_id)
        version = previous.payload["version"] if previous else 0
        if row is None:
            if previous.payload["type"] == "remove":
                continue
            operation, digest = "remove", ""
        else:
            operation = "upsert"
            digest = sha256(canonical_json(row).encode("utf-8")).hexdigest()
            if previous and previous.payload["type"] == operation and previous.source_event_id.endswith(":" + digest):
                continue
        yield Event(
            scope_id=scope_id, type=EventType.INBOX_CHANGED, source=INBOX_SOURCE,
            source_event_id=f"{item_id}:{version}:{operation}:{digest}",
            payload={"id": item_id, "type": operation, "version": version + 1},
            occurred_at=now, received_at=now,
        )


def snapshot(views, latest):
    items = [row | {"version": latest[item_id].payload["version"]} for item_id, row in views.items()]
    return {"items": items}, max((event.seq for event in latest.values()), default=0)


def delta(views, latest, page, after, limit):
    # An obsolete event has no body. The newest projection covers its state,
    # and a result that lost authorization is represented solely by its removal.
    changes = []
    scanned = page[:limit]
    for event in scanned:
        item_id = event.payload["id"]
        if latest[item_id].seq != event.seq:
            continue
        change = dict(event.payload)
        if change["type"] == "upsert":
            change["item"] = views[item_id] | {"version": change["version"]}
        changes.append(change)
    return {"changes": changes, "has_more": len(page) > limit}, scanned[-1].seq if scanned else after

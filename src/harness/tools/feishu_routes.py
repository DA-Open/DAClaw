"""Personal Feishu routes configured for authenticated deployment identities."""

PERSONAL_ID_TYPES = frozenset({"open_id", "user_id", "union_id", "email"})


def personal_recipients(bindings, scope_id, owner, allowed):
    personal = [recipient for recipient in allowed if recipient.partition(":")[0] in PERSONAL_ID_TYPES]
    if bindings is None:
        return personal
    actors = bindings.get(scope_id, {})
    if owner not in actors:
        return []
    recipient = actors[owner]
    if recipient is not None:
        return [recipient] if recipient in personal else []
    return personal if len(actors) == 1 else []

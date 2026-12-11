"""Shared validation for the names shown during local device enrollment."""

import re


DEVICE_CREDENTIAL = re.compile(r"dara-(?:pair|device)-[A-Za-z0-9_-]{43}")
MAX_DEVICE_LABEL_LENGTH = 80


def device_label(value: str) -> str:
    value = value.strip()
    if (
        len(value) > MAX_DEVICE_LABEL_LENGTH
        or not any(char.isalnum() for char in value)
        or not all(char.isalnum() or char in " _-." for char in value)
        or DEVICE_CREDENTIAL.search(value)
    ):
        raise ValueError("Use a label of up to 80 characters with letters, numbers, spaces, _, - or .")
    return value

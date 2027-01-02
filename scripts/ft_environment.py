"""Host-specific SSH bindings, supplied outside the release."""

import os
import re
from pathlib import Path


def setting(key):
    value = os.environ.get(key, "")
    if not re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", value):
        raise ValueError("invalid-host-binding")
    return value


def receiver():
    root = os.environ.get("FT_DELIVERY_ROOT", "")
    if not re.fullmatch(r"(/[A-Za-z0-9_.-]+)+", root) or ".." in Path(root).parts:
        raise ValueError("invalid-receiver-root")
    return (
        setting("FT_RECEIVER_ALIAS"),
        setting("FT_RECEIVER_HOST"),
        setting("FT_RECEIVER_USER"),
        root,
    )

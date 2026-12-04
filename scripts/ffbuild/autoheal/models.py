"""Validated, portable contracts between untrusted CI evidence and privileged delivery."""
from __future__ import annotations

import re

_VERSION = re.compile(r"(?:[0-9]+(?:\.[0-9]+){1,2}|master)\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z", re.I)


def version_name(value: str) -> str:
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ValueError(f"Invalid FFmpeg YAML target: {value!r}")
    return value


def commit_sha(value: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("Missing or invalid Git commit SHA")
    return value.lower()

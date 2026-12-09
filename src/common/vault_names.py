from __future__ import annotations

import re

from common.redaction import redact_sensitive_text


_SAFE_LOGICAL_VAULT = re.compile(r"[\w .-]{1,64}")
VAULT_PATH_ERROR = "vault accepts a logical name only; omit it or pass null to use the default vault. Do not pass a filesystem path."


def safe_logical_vault_name(value: object) -> str | None:
    if (
        not isinstance(value, str)
        or not value.strip()
        or not _SAFE_LOGICAL_VAULT.fullmatch(value)
        or redact_sensitive_text(value) != value
    ):
        return None
    return value


def vault_path_error_message(logical_vault: object = None) -> str:
    safe_name = safe_logical_vault_name(logical_vault)
    if safe_name is None:
        return VAULT_PATH_ERROR
    return f"{VAULT_PATH_ERROR} Use logical vault name {safe_name!r}."

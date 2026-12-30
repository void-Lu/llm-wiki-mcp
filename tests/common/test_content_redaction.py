from common.content_redaction import REDACTION_POLICY_VERSION, redact_for_index


def test_token_parser_code_survives_redaction() -> None:
    source = (
        "class JsToken:\n    value: str\nclass JsToken: pass\n"
        "def _literal_token(token: JsToken) -> bool:\n"
        "    token = tokens[index]\n    token = tokens[start]\n"
        "token:\n    value: str\n"
    )
    assert redact_for_index(source).text == source


def test_plain_credentials_still_redacted() -> None:
    for field in ("password=", "api_key=", "token:", "token: ", "access_token=", "authToken:", "Authorization: Bearer "):
        text = redact_for_index(field + "plainSecret").text
        assert text.endswith("[REDACTED_SECRET]")
        assert "plainSecret" not in text
    assert redact_for_index("token: MySecretToken").text == "token=[REDACTED_SECRET]"


def test_index_redaction_is_deterministic_and_keeps_auditable_hashes() -> None:
    source = "token=sk-abcdefghijklmno and email=person@example.com"
    first = redact_for_index(source)
    second = redact_for_index(source)

    assert first == second
    assert first.policy_version == REDACTION_POLICY_VERSION
    assert "sk-abcdefghijklmno" not in first.text
    assert "person@example.com" not in first.text
    assert first.original_hash != first.redacted_hash


def test_credential_prefixes_are_redacted_without_hiding_english_slugs() -> None:
    credentials = (
        "sk-abcdefghijklmno",
        "sk_abcdefghijklmno",
        "pk-abcdefghijklmno",
        "pk_abcdefghijklmno",
        "api_abc1234567890",
        "token_api_abc1234567890",
        "secret_abcdefghijk",
        "token-api_abc1234567890",
        "secret-a1b2c3d4e5f6",
        "api-1234567890ab",
        "token-AbCdEfGhIjKl",
        "secret-myKeyValue123",
        "API-ABcdefghijkl",
        "api_key_1234567890",
    )
    for credential in credentials:
        assert redact_for_index(credential).text == "[REDACTED_SECRET]"

    contextual_credentials = (
        "stripe-sk-abcdefghijklmno",
        "secret-sk-abcdefghijklmno",
        "my-secret_abcdefghijk",
        "prod-api_key_1234567890",
    )
    for credential in contextual_credentials:
        redacted = redact_for_index(credential).text
        assert redacted != credential
        assert "[REDACTED_SECRET]" in redacted

    assert redact_for_index("api_key=valueSecret").text == "api_key=[REDACTED_SECRET]"
    assert redact_for_index("token:plainSecret").text == "token=[REDACTED_SECRET]"

    slugs = (
        "secret-key-samples",
        "Secret-Key-Samples",
        "api-introduction",
        "api-records-catalog",
        "token-based-authentication-connect",
        "token-based-authentication-updates-developer-tools",
        "api-documentation",
        "secret-management-guide",
    )
    for slug in slugs:
        assert redact_for_index(slug).text == slug

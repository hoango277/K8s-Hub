"""Credential-shaped log data must be sanitized at the stdout boundary."""

import json
import logging
import sys

import pytest

from app.core.logging import JsonFormatter, RedactingTextFormatter


@pytest.mark.parametrize("formatter", [JsonFormatter(), RedactingTextFormatter("%(message)s")])
def test_interpolated_credentials_and_traceback_are_redacted(formatter):
    secret = "SYNTHETIC_LOG_PASSWORD_NOT_REAL"
    try:
        raise ValueError(f"upstream password={secret} namespace=fixture")
    except ValueError:
        record = logging.LogRecord(
            "app.security_test",
            logging.ERROR,
            __file__,
            1,
            "request failed password=%s namespace=%s",
            (secret, "fixture"),
            sys.exc_info(),
        )
    output = formatter.format(record)
    assert secret not in output
    assert "[REDACTED]" in output and "namespace=fixture" in output
    assert "ValueError" in output
    # Formatting must not alter the shared record used by other handlers.
    assert secret in record.getMessage()


@pytest.mark.parametrize("formatter", [JsonFormatter(), RedactingTextFormatter("%(message)s")])
def test_serialized_env_values_in_messages_are_redacted(formatter):
    secret = "SYNTHETIC_ENV_PASSWORD_NOT_REAL"
    payload = json.dumps(
        {"env": [{"name": "DB_PASSWORD", "value": secret}], "namespace": "fixture"}
    )
    record = logging.LogRecord(
        "app.security_test", logging.INFO, __file__, 1, "%s", (payload,), None
    )
    output = formatter.format(record)
    assert secret not in output
    assert "[REDACTED]" in output and "fixture" in output

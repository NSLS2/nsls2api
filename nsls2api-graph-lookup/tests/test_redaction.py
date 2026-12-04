import logging

from nsls2api_graph_lookup.redaction import (
    REDACTED,
    MaskingFilter,
    make_redactor,
    redact_value,
)

SECRET = "s3cr3t-push-value/with+chars="
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"
PEM = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkq\n-----END PRIVATE KEY-----"


def test_masks_a_configured_secret_in_every_form():
    redact = make_redactor([SECRET])
    from urllib.parse import quote, quote_plus

    for form in (
        SECRET,
        f"  {SECRET}  ",
        quote(SECRET),
        quote_plus(SECRET),
        repr(SECRET)[1:-1],
    ):
        assert SECRET not in redact(f"header {form} end")
        assert quote(SECRET, safe="") not in redact(f"x {quote(SECRET, safe='')}")


def test_short_values_are_left_alone():
    assert make_redactor(["abc"])("abc def") == "abc def"


def test_masks_credentials_that_have_a_recognisable_shape():
    redact = make_redactor()
    assert JWT not in redact(f"token {JWT}")
    assert "abcdef123456" not in redact("Authorization: Bearer abcdef123456")
    assert "MIIEvQIBADANBgkq" not in redact(f"key {PEM} done")
    assert "MIIEvQ" not in redact("key -----BEGIN RSA PRIVATE KEY-----\nMIIEvQ cut off")


def test_ordinary_text_is_not_changed():
    redact = make_redactor([SECRET])
    assert redact("lookup failed: kind=username reason=graph_error") == (
        "lookup failed: kind=username reason=graph_error"
    )


def test_fields_with_sensitive_names_are_masked_whole():
    value = {
        "user": "a",
        "client_secret": "x",
        "nested": {"Access_Token": "y", "ok": 1},
    }
    result = redact_value(value, make_redactor())
    assert result == {
        "user": "a",
        "client_secret": REDACTED,
        "nested": {"Access_Token": REDACTED, "ok": 1},
    }


def test_values_that_are_not_json_become_text():
    result = redact_value({"x": object, "y": {1, 2}}, make_redactor())
    assert isinstance(result["x"], str)
    assert sorted(result["y"]) == [1, 2]


def test_the_filter_masks_the_message_and_the_traceback():
    record = logging.LogRecord("x", logging.ERROR, __file__, 1, "key %s", (JWT,), None)
    try:
        raise ValueError(f"bad {SECRET}")
    except ValueError:
        import sys

        record.exc_info = sys.exc_info()
    MaskingFilter(make_redactor([SECRET])).filter(record)
    text = record.getMessage() + record.exc_text
    assert JWT not in text
    assert SECRET not in text
    assert record.exc_info is None


def test_the_filter_masks_the_stack_info_that_the_formatter_appends():
    stack = f'Stack (most recent call last):\n  File "x.py", line 1, in f\n    use({SECRET!r})'
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "msg", None, None)
    record.stack_info = stack
    MaskingFilter(make_redactor([SECRET])).filter(record)
    output = logging.Formatter("%(message)s").format(record)
    assert "msg" in output
    assert "Stack (most recent call last)" in output
    assert SECRET not in output


def test_a_record_without_stack_info_is_left_alone():
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "msg", None, None)
    MaskingFilter(make_redactor([SECRET])).filter(record)
    assert record.stack_info is None

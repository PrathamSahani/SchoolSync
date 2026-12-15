import pytest

from app.rules import convert, is_empty


def col(typ="text", can_be_empty=True, **extra):
    return {
        "source_name": "Value",
        "meaning": "other",
        "type": typ,
        "can_be_empty": can_be_empty,
        "part_of_id": False,
        "empty_values": extra.get("empty_values", []),
    }


@pytest.mark.parametrize(
    ("typ", "value", "expected"),
    [
        ("integer", "-12", -12),
        ("integer", "0078", 78),
        ("decimal", ".5", 0.5),
        ("decimal", "78.5", 78.5),
        ("boolean", "YES", True),
        ("boolean", "0", False),
        ("text", "  hello  ", "hello"),
    ],
)
def test_convert_supported_types(typ, value, expected):
    assert convert(value, col(typ)) == expected


@pytest.mark.parametrize(
    ("typ", "value"),
    [
        ("integer", "12.5"),
        ("decimal", "1,000"),
        ("boolean", "sometimes"),
        ("date", "2026/06/15"),
    ],
)
def test_convert_rejects_invalid_values(typ, value):
    column = col(typ)
    if typ == "date":
        column["format"] = "YYYY-MM-DD"
    with pytest.raises(ValueError):
        convert(value, column)


def test_empty_values_and_whitespace():
    column = col("text", empty_values=["AB"])
    assert is_empty("", column)
    assert is_empty("   ", column)
    assert is_empty(" AB ", column)
    assert not is_empty("A", column)

"""Unit tests for the Discord custom message-emoji parser."""

from __future__ import annotations

from cogs.utils.message_emoji import parse_custom_emojis

ID_ONE = "12345678901234567"
ID_TWO = "123456789012345678"
ID_THREE = "12345678901234567890"


def test_empty_none_and_no_matches():
    assert parse_custom_emojis(None) == []
    assert parse_custom_emojis("") == []
    assert parse_custom_emojis("plain text with 😂 and 👍🏽") == []
    assert parse_custom_emojis("<@123456789012345678> <#123456789012345678> <t:1700000000:R>") == []
    assert parse_custom_emojis(f"<:a:{ID_TWO}> <:bad-name:{ID_TWO}> <:ok:12345>") == []
    assert parse_custom_emojis(f"<:{'x' * 33}:{ID_TWO}> <:ok:{'9' * 21}> <b:ok:{ID_TWO}>") == []


def test_static_animated_repeats_and_mixed_order():
    assert parse_custom_emojis(f"hi <:spark:{ID_ONE}>") == [(ID_ONE, "spark", False)]
    assert parse_custom_emojis(f"hi <a:wave_2:{ID_THREE}>") == [(ID_THREE, "wave_2", True)]

    repeated = f"<:spark:{ID_TWO}> <:spark:{ID_TWO}><:spark:{ID_TWO}>"
    assert parse_custom_emojis(repeated) == [
        (ID_TWO, "spark", False),
        (ID_TWO, "spark", False),
        (ID_TWO, "spark", False),
    ]

    mixed = f"<:ab:{ID_ONE}> 😂 <a:dance:{ID_TWO}> text <:{'A' * 32}:{ID_THREE}>"
    assert parse_custom_emojis(mixed) == [
        (ID_ONE, "ab", False),
        (ID_TWO, "dance", True),
        (ID_THREE, "A" * 32, False),
    ]


def test_skips_fenced_and_inline_code_spans():
    fenced = f"```\n<:inside:{ID_ONE}>\n<a:also_inside:{ID_TWO}>\n``` <:outside:{ID_ONE}>"
    assert parse_custom_emojis(fenced) == [(ID_ONE, "outside", False)]

    fenced_with_lang = f"```python\nx = '<:code:{ID_ONE}>'\n```\n<a:real:{ID_TWO}>"
    assert parse_custom_emojis(fenced_with_lang) == [(ID_TWO, "real", True)]

    inline = f"`<:spark:{ID_ONE}>` and <:spark:{ID_ONE}> and ``<a:wave:{ID_TWO}>``"
    assert parse_custom_emojis(inline) == [(ID_ONE, "spark", False)]

    unclosed = f"`unclosed <:spark:{ID_ONE}>"
    assert parse_custom_emojis(unclosed) == [(ID_ONE, "spark", False)]

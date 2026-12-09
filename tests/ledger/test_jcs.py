"""RFC 8785 conformance vectors for omem.ledger.jcs (stdlib only; py3.9+)."""

import struct

import pytest

from omem.ledger.jcs import CanonicalizationError, canonicalize

# RFC 8785 Appendix B: IEEE-754 bit pattern -> ES6 serialization
RFC8785_NUMBERS = [
    (0x0000000000000000, "0"),
    (0x8000000000000000, "0"),  # -0 -> 0
    (0x0000000000000001, "5e-324"),
    (0x8000000000000001, "-5e-324"),
    (0x7FEFFFFFFFFFFFFF, "1.7976931348623157e+308"),
    (0xFFEFFFFFFFFFFFFF, "-1.7976931348623157e+308"),
    (0x4340000000000000, "9007199254740992"),
    (0xC340000000000000, "-9007199254740992"),
    (0x4430000000000000, "295147905179352830000"),
    (0x44B52D02C7E14AF5, "9.999999999999997e+22"),
    (0x44B52D02C7E14AF6, "1e+23"),
    (0x44B52D02C7E14AF7, "1.0000000000000001e+23"),
    (0x444B1AE4D6E2EF4E, "999999999999999700000"),
    (0x444B1AE4D6E2EF4F, "999999999999999900000"),
    (0x444B1AE4D6E2EF50, "1e+21"),
    (0x3EB0C6F7A0B5ED8C, "9.999999999999997e-7"),
    (0x3EB0C6F7A0B5ED8D, "0.000001"),
    (0x41B3DE4355555553, "333333333.3333332"),
    (0x41B3DE4355555554, "333333333.33333325"),
    (0x41B3DE4355555555, "333333333.3333333"),
    (0x41B3DE4355555556, "333333333.3333334"),
    (0x41B3DE4355555557, "333333333.33333343"),
    (0xBECBF647612F3696, "-0.0000033333333333333333"),
    (0x43143FF3C1CB0959, "1424953923781206.2"),
]


@pytest.mark.parametrize("bits,expected", RFC8785_NUMBERS)
def test_rfc8785_appendix_b_floats(bits, expected):
    x = struct.unpack(">d", struct.pack(">Q", bits))[0]
    assert canonicalize(x) == expected


def test_es6_float_formatting_boundaries():
    assert canonicalize(1.0) == "1"
    assert canonicalize(1.5) == "1.5"
    assert canonicalize(1e21) == "1e+21"
    assert canonicalize(1e20) == "100000000000000000000"
    assert canonicalize(1e-6) == "0.000001"
    assert canonicalize(1e-7) == "1e-7"
    assert canonicalize(123456789.125) == "123456789.125"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_rejected(bad):
    with pytest.raises(CanonicalizationError):
        canonicalize(bad)


def test_integers_above_2_53_rejected_and_boundary_accepted():
    assert canonicalize(2 ** 53 - 1) == "9007199254740991"
    assert canonicalize(-(2 ** 53 - 1)) == "-9007199254740991"
    for v in (2 ** 53, -(2 ** 53), 2 ** 63, 10 ** 30):
        with pytest.raises(CanonicalizationError):
            canonicalize(v)
    # documented escape hatch: strings
    assert canonicalize({"n": str(2 ** 63)}) == '{"n":"9223372036854775808"}'


def test_utf16_code_unit_key_ordering():
    # RFC 8785 3.2.3 example: U+1F600 (surrogates D83D DE00) sorts BEFORE U+FB33
    obj = {
        "€": "Euro Sign",
        "\r": "Carriage Return",
        "דּ": "Hebrew Letter Dalet With Dagesh",
        "1": "One",
        "\U0001f600": "Emoji: Grinning Face",
        "\u0080": "Control",
        "ö": "Latin Small Letter O With Diaeresis",
    }
    keys = [k for k in _keys_in_order(canonicalize(obj))]
    assert keys == ["\r", "1", "\u0080", "ö", "€", "\U0001f600", "דּ"]
    # code point order would put U+1F600 last; UTF-16 order must not
    assert sorted(obj) != keys


def _keys_in_order(text):
    import json

    return list(json.loads(text, object_pairs_hook=lambda p: [k for k, _ in p] and dict(p)).keys())


def test_string_escaping_and_literals():
    assert canonicalize("a\"b\\c\n\t\x01\x1f\x7f/") == '"a\\"b\\\\c\\n\\t\\u0001\\u001f\x7f/"'
    assert canonicalize(" ") == '" "'  # not escaped
    with pytest.raises(CanonicalizationError):
        canonicalize("\ud800")


def test_structure_and_strict_types():
    assert canonicalize({"b": [1, True, None], "a": {}}) == '{"a":{},"b":[1,true,null]}'
    for bad in ((1, 2), {1, 2}, b"x", object(), {1: "x"}):
        with pytest.raises(CanonicalizationError):
            canonicalize(bad)

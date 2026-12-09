"""RFC 8785 (JSON Canonicalization Scheme) for the OMem event ledger.

Standard library only; Python 3.9 compatible.  Deliberately *strict*: it only
accepts dict (str keys) / list / str / bool / None / int / float.  Anything
else (tuple, set, datetime, bytes, ...) raises :class:`CanonicalizationError`
rather than being stringified, because a lossy encoding would make hashes
non-reproducible.

Number rules (RFC 8785 section 3.2.2.3, ECMAScript Number::toString):
  * floats use the shortest round-trip digits, formatted per ES6;
  * ``-0.0`` serializes as ``0``;
  * NaN / +-Infinity are rejected;
  * integers with magnitude above 2**53 - 1 are REJECTED (a JavaScript
    verifier would silently round them).  Encode large integers as strings.
"""

from __future__ import annotations

import math
from typing import Any

MAX_SAFE_INT = 2 ** 53 - 1


class CanonicalizationError(ValueError):
    """Value cannot be represented in canonical JSON."""


_ESC = {
    0x22: '\\"',
    0x5C: "\\\\",
    0x08: "\\b",
    0x09: "\\t",
    0x0A: "\\n",
    0x0C: "\\f",
    0x0D: "\\r",
}


def _quote(s: str) -> str:
    out = ['"']
    for ch in s:
        o = ord(ch)
        if o in _ESC:
            out.append(_ESC[o])
        elif o < 0x20:
            out.append("\\u%04x" % o)
        elif 0xD800 <= o <= 0xDFFF:
            raise CanonicalizationError("lone surrogate in string")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def format_float(x: float) -> str:
    """ECMAScript Number::toString for a finite double."""
    if math.isnan(x) or math.isinf(x):
        raise CanonicalizationError("NaN/Infinity are not allowed")
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    r = repr(abs(x))  # shortest round-trip digits
    if "e" in r or "E" in r:
        mant, exp = r.lower().split("e")
        e = int(exp)
    else:
        mant, e = r, 0
    if "." in mant:
        ip, fp = mant.split(".")
    else:
        ip, fp = mant, ""
    s = ip + fp
    z = len(s) - len(s.lstrip("0"))
    digits = s[z:].rstrip("0")
    n = len(ip) + e - z  # value = 0.<digits> * 10**n
    k = len(digits)
    if k <= n <= 21:
        body = digits + "0" * (n - k)
    elif 0 < n <= 21:
        body = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + digits
    else:
        ee = n - 1
        es = "+" if ee >= 0 else "-"
        if k == 1:
            body = digits + "e" + es + str(abs(ee))
        else:
            body = digits[0] + "." + digits[1:] + "e" + es + str(abs(ee))
    return sign + body


def _ser(v: Any, out: list) -> None:
    if v is None:
        out.append("null")
    elif v is True:
        out.append("true")
    elif v is False:
        out.append("false")
    elif isinstance(v, str):
        out.append(_quote(v))
    elif isinstance(v, int):
        if abs(v) > MAX_SAFE_INT:
            raise CanonicalizationError(
                "integer %d exceeds 2**53-1; encode it as a string" % v
            )
        out.append(str(int(v)))
    elif isinstance(v, float):
        out.append(format_float(v))
    elif isinstance(v, (list,)):
        out.append("[")
        for i, item in enumerate(v):
            if i:
                out.append(",")
            _ser(item, out)
        out.append("]")
    elif isinstance(v, dict):
        for k in v:
            if not isinstance(k, str):
                raise CanonicalizationError("object keys must be strings")
        out.append("{")
        # RFC 8785 3.2.3: sort by UTF-16 code units
        for i, k in enumerate(sorted(v, key=_utf16_key)):
            if i:
                out.append(",")
            out.append(_quote(k))
            out.append(":")
            _ser(v[k], out)
        out.append("}")
    else:
        raise CanonicalizationError("unsupported type: %s" % type(v).__name__)


def _utf16_key(s: str) -> bytes:
    try:
        return s.encode("utf-16-be")
    except UnicodeEncodeError:
        raise CanonicalizationError("lone surrogate in object key")


def canonicalize(value: Any) -> str:
    """Return the RFC 8785 canonical JSON text for *value*."""
    out: list = []
    _ser(value, out)
    return "".join(out)


def canonical_bytes(value: Any) -> bytes:
    return canonicalize(value).encode("utf-8")

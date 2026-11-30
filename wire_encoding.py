"""Device JSON and TextEncoder wire encodings at the audited upstream pin."""
import json
import math
import re

_SURROGATES = re.compile('[\ud800-\udfff]')
_SURROGATE_PAIR = re.compile('([\ud800-\udbff])([\udc00-\udfff])')


def combine_pairs(value: str) -> str:
    """A valid pair held as two units is one character to JavaScript."""
    return _SURROGATE_PAIR.sub(
        lambda m: chr(0x10000 + ((ord(m[1]) - 0xd800) << 10) + ord(m[2]) - 0xdc00), value)


def json_stringify(value: object) -> str:
    """Compact Unicode JSON with well-formed JSON.stringify surrogate escapes.

    PouchDB adapter-http 9.0.0 lib/index.es.js:765-773 sends JSON.stringify(doc).
    commonlib journalRecords.ts:76 uses the same encoding for metadata.
    CouchDBBackend preflights documents and never sends lone-surrogate bodies.
    """
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return escape_json_surrogates(text)


def json_values(value):
    """The value as a device's JSON carries it (``JSON.stringify``): a number that
    is not finite is null, and an integer a device's numbers cannot hold exactly
    is the double it holds, null beyond every one of them. The walk keeps its
    own stack: a document nested as deep as its decoder admits."""
    def carried(item):
        if isinstance(item, bool):
            return item
        if isinstance(item, float):
            return item if math.isfinite(item) else None
        if isinstance(item, int):
            # A device holds a number as a double: its JSON.parse rounds an integer to
            # the nearest one, and gives Infinity beyond every double, which its
            # JSON.stringify writes null.
            try:
                number = float(item)
            except OverflowError:
                return None
            return int(number) if math.isfinite(number) else None
        return item

    if not isinstance(value, (dict, list)):
        return carried(value)
    copy = {} if isinstance(value, dict) else [None] * len(value)
    stack = [(value, copy)]
    while stack:
        source, target = stack.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, item in items:
            if isinstance(item, (dict, list)):
                cloned = {} if isinstance(item, dict) else [None] * len(item)
                target[key] = cloned
                stack.append((item, cloned))
            else:
                target[key] = carried(item)
    return copy


def escape_json_surrogates(text: str) -> str:
    """Escape unpaired surrogate units in serialized JSON, changing nothing else."""
    return _SURROGATES.sub(lambda m: '\\u%04x' % ord(m[0]), combine_pairs(text))


def text_encoder_string(value: str) -> str:
    """USVString, as Blob and TextEncoder apply it (journalRecords.ts:70-74):
    combine valid pairs and replace units left unpaired with U+FFFD."""
    return _SURROGATES.sub('\ufffd', combine_pairs(value))


def surrogate_count(value: str) -> int:
    return sum(1 for _ in _SURROGATES.finditer(combine_pairs(value)))


def js_number_string(value: int | float) -> str:
    """Native Number::toString used by array ToPrimitive / chunks.ts:370 +=.

    ContentSplitterBase.ts:68 and chunks.ts:368-370 operate on JSON Numbers,
    including lexical JSON overflow to Infinity. Oracle: native ECMAScript.
    """
    import math
    from decimal import Decimal
    try:
        number = float(value)
    except OverflowError:
        return '-Infinity' if value < 0 else 'Infinity'
    if math.isnan(number):
        return 'NaN'
    if math.isinf(number):
        return '-Infinity' if number < 0 else 'Infinity'
    if not number:
        return '0'
    if 1e-6 <= abs(number) < 1e21:
        text = format(Decimal(repr(number)), 'f')
        return text.rstrip('0').rstrip('.') if '.' in text else text
    mantissa, exponent = repr(number).lower().split('e')
    exponent = int(exponent)
    return mantissa.removesuffix('.0') + 'e' + ('+' if exponent >= 0 else '-') + str(abs(exponent))

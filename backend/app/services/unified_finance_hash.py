"""Canonical hashes without allocating a second complete annual JSON document."""
import hashlib
import json
import gzip
from decimal import Decimal


# These are operational reminders, never prices, quantities or accounting dates.
# Keep the full original row for archives and evidence; project only at the
# financial change boundary. Unknown columns and every other table stay strict.
NONFINANCIAL_FIELDS = {
    'order_accessory_items': frozenset({'alert_reason', 'alert_level', 'updated_at'}),
}


def financial_tables(tables):
    result = dict(tables)
    for name, excluded in NONFINANCIAL_FIELDS.items():
        rows = tables.get(name)
        if isinstance(rows, list):
            result[name] = [{key: value for key, value in row.items() if key not in excluded}
                            if isinstance(row, dict) else row for row in rows]
    return result


class _SurrogateCheckedReader:
    """Only supplement YAJL's escaped-surrogate validation, not JSON parsing.

    YAJL accepts an unpaired high surrogate as '?'. Check escape pairs before
    returning bytes to it. Ordinary escapes (including escaped backslashes)
    consume two bytes; a pending Unicode escape occupies at most 11 bytes.
    Syntax, encoding, numbers and all container rules remain YAJL's job.
    """
    def __init__(self, stream):
        self.stream = stream
        self.tail = b''

    def read(self, size=-1):
        if size == 0:
            return self.stream.read(0)
        chunk = self.stream.read(size)
        data = self.tail + chunk
        self.tail = b''
        start = 0
        while True:
            pos = data.find(b'\\', start)
            if pos < 0:
                break
            if pos + 1 >= len(data):
                self.tail = data[pos:]
                break
            if data[pos + 1] != ord('u'):
                start = pos + 2
                continue
            if pos + 6 > len(data):
                self.tail = data[pos:]
                break
            code = int(data[pos + 2:pos + 6], 16)
            if 0xD800 <= code <= 0xDBFF:
                if pos + 12 > len(data):
                    self.tail = data[pos:]
                    break
                if data[pos + 6:pos + 8] != b'\\u':
                    raise ValueError('archive_unpaired_surrogate')
                low = int(data[pos + 8:pos + 12], 16)
                if not 0xDC00 <= low <= 0xDFFF:
                    raise ValueError('archive_unpaired_surrogate')
                start = pos + 12
            elif 0xDC00 <= code <= 0xDFFF:
                raise ValueError('archive_unpaired_surrogate')
            else:
                start = pos + 6
        if not chunk and self.tail:
            raise ValueError('archive_incomplete_escape')
        return chunk


def canonical_digest(value):
    digest=hashlib.sha256()
    encoder=json.JSONEncoder(ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
    chunks=[];size=0
    for chunk in encoder.iterencode(value):
        chunks.append(chunk);size+=len(chunk)
        if size>=1024*1024:
            digest.update(''.join(chunks).encode('utf-8'))
            chunks=[];size=0
    if chunks:digest.update(''.join(chunks).encode('utf-8'))
    return digest.hexdigest()


def archive_digest(path):
    """Verify a sorted archive without materializing its complete object graph.

    Archives are written by archive_batch with sort_keys=True. A streaming JSON
    parser validates syntax; we re-encode every decoded scalar using the same
    encoder as canonical_digest. Object ordering and duplicate keys are checked
    explicitly. Unsorted external JSON is deliberately not an archive format.
    Decimal parser events become Python floats, exactly as json.load does for
    non-integer tokens. Integer events stay arbitrary-precision integers.
    """
    import ijson
    from ijson.backends import yajl2_c as strict_json

    checksum = hashlib.sha256()
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True,
                               separators=(',', ':'), allow_nan=False)
    chunks = []
    size = 0
    stack = []
    root_seen = False

    def emit(token):
        nonlocal size
        chunks.append(token)
        size += len(token)
        if size >= 64 * 1024:
            checksum.update(''.join(chunks).encode('utf-8'))
            chunks.clear()
            size = 0

    def value_prefix():
        nonlocal root_seen
        if not stack:
            if root_seen:
                raise ValueError('archive_multiple_roots')
            root_seen = True
            return
        frame = stack[-1]
        if frame['kind'] == 'array':
            if frame['count']:
                emit(',')
        elif not frame['awaiting_value']:
            raise ValueError('archive_object_value_without_key')
        else:
            frame['awaiting_value'] = False
        frame['count'] += 1

    try:
        with gzip.open(path, 'rb') as stream:
            # Pin the strict numeric parser: ijson's Python backend accepts
            # '+1', which is invalid JSON. Supplement YAJL's surrogate check.
            for event, value in strict_json.basic_parse(_SurrogateCheckedReader(stream), use_float=False):
                if event == 'map_key':
                    frame = stack[-1]
                    if (frame['kind'] != 'map' or frame['awaiting_value']
                            or (frame['last_key'] is not None and value <= frame['last_key'])):
                        raise ValueError('archive_object_keys_not_strictly_sorted')
                    if frame['count']:
                        emit(',')
                    emit(encoder.encode(value))
                    emit(':')
                    frame['last_key'] = value
                    frame['awaiting_value'] = True
                elif event in ('end_map', 'end_array'):
                    kind = 'map' if event == 'end_map' else 'array'
                    if not stack or stack[-1]['kind'] != kind or stack[-1]['awaiting_value']:
                        raise ValueError('archive_incomplete_container')
                    stack.pop()
                    emit('}' if kind == 'map' else ']')
                else:
                    value_prefix()
                    if event in ('start_map', 'start_array'):
                        kind = 'map' if event == 'start_map' else 'array'
                        emit('{' if kind == 'map' else '[')
                        stack.append({'kind': kind, 'count': 0, 'last_key': None,
                                      'awaiting_value': False})
                    elif event in ('null', 'boolean', 'string', 'number'):
                        if isinstance(value, Decimal):
                            value = float(value)
                        emit(encoder.encode(value))
                    else:
                        raise ValueError('archive_unrecognized_json_event')
        if stack or not root_seen:
            raise ValueError('archive_incomplete_document')
        if chunks:
            checksum.update(''.join(chunks).encode('utf-8'))
    except (ijson.JSONError, OSError, EOFError, UnicodeError, OverflowError) as exc:
        raise ValueError('invalid_finance_archive') from exc
    return checksum.hexdigest()

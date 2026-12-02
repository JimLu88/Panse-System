"""Independent archive compatibility/corruption tests; no business or network IO."""
import gzip
import io
import json
import math
import random
import struct

import ijson
import pytest

from app.services.unified_finance_hash import archive_digest, canonical_digest
from app.services.unified_finance_rolling import archive_batch
from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter


def compressed(tmp_path, raw, name='archive.json.gz'):
    path = tmp_path/name
    with gzip.open(path, 'wb') as stream: stream.write(raw)
    return path


@pytest.mark.parametrize('value', [
    None, True, False, [], {}, [[], {}, None, False, True],
    {'a': -0.0, 'b': 0.0, 'c': 1.0, 'd': 1e-40, 'e': 5e-324, 'f': 1e100},
    {'a': 2**90, 'b': -(2**130), 'c': 9007199254740993},
    {'': 'empty key', 'a': '\\"\n\r\t\b\f\x00 { } [ ] , :', 'é': '中文', '中': '😀𐀀', '😀': '\u2028\u2029'},
    {'rows': [{'a': i, 'b': '证据😀'*30, 'c': [1, {'x': 2}]} for i in range(1200)]},
])
def test_stream_hash_matches_standard_canonical_values(tmp_path, value):
    expected = canonical_digest(value)
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode('utf-8')
    assert archive_digest(compressed(tmp_path, raw)) == expected


@pytest.mark.parametrize('raw', [
    b' { "a" : 1.00e+00, "b" : -0.00, "c": 1e-9999 } \n',
    b'{"a":"\\u4e2d\\u6587","b":"\\ud83d\\ude00"}',
    b'{"a": [ -0, 2.2250738585072014e-308, 1.7976931348623157e308 ]}',
])
def test_scalar_decoding_matches_json_load_float_and_unicode_semantics(tmp_path, raw):
    assert archive_digest(compressed(tmp_path, raw)) == canonical_digest(json.loads(raw))


@pytest.mark.parametrize('raw', [
    b'', b' ', b'{', b'{"a":', b'{"a":1', b'{"a":1,}', b'[1,]',
    b'{"a": 1 2}', b'{"a": true false}', b'{"a": 01}', b'{"a": +1}',
    b'{"a":NaN}', b'{"a":Infinity}', b'{"a":-Infinity}', b'{"a":1e400}',
    b'{"a":1}{"b":2}', b'{"a":1} garbage', b'{"a":1,"a":1}',
    b'{"b":1,"a":2}', b'{"a":{"b":1,"a":2}}',
    b'{"a":"bad\\q"}', b'{"a":"unclosed}', b'{"a":"\xff"}',
    b'{"a":"\xed\xa0\x80"}', b'{"a":"\xc0\xaf"}', b'{"a":"\xf4\x90\x80\x80"}', b'{"a":"\x80"}',
    b'{"a":"\\ud800"}', b'{"a":"\\udc00"}', b'{"a":"\\ud800x"}',
])
def test_malformed_or_non_archive_json_is_rejected(tmp_path, raw):
    with pytest.raises((ValueError, UnicodeError)):
        archive_digest(compressed(tmp_path, raw))


@pytest.mark.parametrize('damage', ['truncate_header', 'truncate_body', 'truncate_crc', 'flip_crc'])
def test_gzip_corruption_is_rejected(tmp_path, damage):
    path = compressed(tmp_path, b'{"a":"valid data"}')
    raw = path.read_bytes()
    if damage == 'truncate_header': raw = raw[:5]
    elif damage == 'truncate_body': raw = raw[:len(raw)//2]
    elif damage == 'truncate_crc': raw = raw[:-3]
    else: raw = raw[:-8] + bytes([raw[-8]^1]) + raw[-7:]
    path.write_bytes(raw)
    with pytest.raises(ValueError, match='invalid_finance_archive'):
        archive_digest(path)


def test_stream_parser_does_not_request_whole_uncompressed_archive(tmp_path, monkeypatch):
    value = {'rows': [{'a': i, 'b': '中文😀'*30} for i in range(2000)]}
    path = compressed(tmp_path, json.dumps(value, ensure_ascii=False, sort_keys=True).encode())
    original = gzip.open; reads=[]
    class Reader:
        def __init__(self, stream): self.stream=stream
        def __enter__(self): return self
        def __exit__(self,*args): return self.stream.__exit__(*args)
        def read(self, size=-1):
            assert 0 <= size <= 65536, 'whole archive read requested'
            reads.append(size);return self.stream.read(size)
    monkeypatch.setattr(gzip, 'open', lambda *a, **k: Reader(original(*a, **k)))
    assert archive_digest(path) == canonical_digest(value)
    assert len(reads)>3


def test_existing_archive_and_previous_batch_validator_use_streaming_without_json_load(tmp_path, monkeypatch):
    payload={'snapshot': {'rows':[{'id':'one','amount':123}]}, 'result': {'profit':None}}
    proof=archive_batch(tmp_path, 3, payload)
    monkeypatch.setattr(json, 'load', lambda *a, **k: pytest.fail('large archive json.load must not be used'))
    assert archive_batch(tmp_path, 3, payload) == proof
    adapter=UnifiedFinanceFeishuAdapter(None, persistent_state={'archives':{'3':proof}},
        persist_state=lambda state:None,archive_root=tmp_path)
    client=adapter.client({},lambda state:None)
    client.archive_check(3)
    with pytest.raises(ValueError,match='immutable_batch_archive_changed'):
        archive_batch(tmp_path,3,{**payload,'result':{'profit':999}})
    adapter.close()


def test_valid_json_content_tampering_does_not_match_original_proof(tmp_path):
    payload={'a':12,'b':'real proof'}
    path=compressed(tmp_path,json.dumps(payload,sort_keys=True).encode())
    expected=archive_digest(path)
    with gzip.open(path,'wb') as stream:stream.write(b'{"a":13,"b":"real proof"}')
    assert archive_digest(path)!=expected


def test_invalid_surrogate_cannot_be_silently_hashed_as_question_mark(tmp_path):
    path=compressed(tmp_path,b'{"a":"\\ud800"}')
    with pytest.raises((ValueError,UnicodeError)):
        actual=archive_digest(path)
        assert actual!=canonical_digest({'a':'?'}), 'invalid surrogate aliases valid question mark proof'


@pytest.mark.parametrize('width',[1,2,3,5,6,7,8,11,12,13,65536])
def test_cross_chunk_unicode_pairs_and_escaped_backslash_parity(tmp_path,monkeypatch,width):
    original=gzip.open
    class LimitedReader:
        def __init__(self,stream):self.stream=stream
        def __enter__(self):return self
        def __exit__(self,*args):return self.stream.__exit__(*args)
        def read(self,size=-1):
            assert size>=0
            return self.stream.read(min(size,width))
    monkeypatch.setattr(gzip,'open',lambda *a,**k:LimitedReader(original(*a,**k)))
    for count in range(8):
        # Escaped backslash pairs are literal data, followed by a real valid pair.
        raw=b'{"a":"'+b'\\\\'*count+b'\\ud83d\\ude00","b":"\\\\ud800"}'
        path=tmp_path/f'pair-{count}.gz'
        with original(path,'wb') as stream:stream.write(raw)
        assert archive_digest(path)==canonical_digest(json.loads(raw))
        for bad in (b'\\ud800',b'\\ud800x',b'\\ud800\\u0000',b'\\udc00'):
            raw=b'{"a":"'+b'\\\\'*count+bad+b'"}'
            with original(path,'wb') as stream:stream.write(raw)
            with pytest.raises(ValueError):archive_digest(path)


def test_random_valid_unicode_and_finite_float_values_match_standard_json(tmp_path):
    rng=random.Random(92361103)
    corpus=[]
    for index in range(100):
        points=[rng.randrange(0x110000) for _ in range(40)]
        text=''.join(chr(cp) for cp in points if not 0xD800<=cp<=0xDFFF)
        numeric=[]
        while len(numeric)<8:
            value=struct.unpack('>d',rng.getrandbits(64).to_bytes(8,'big'))[0]
            if math.isfinite(value):numeric.append(value)
        corpus.append({'a':index,'b':text+'\\ud800\\\\😀\x00\n','c':numeric,
                       'd':rng.getrandbits(180),'e':{'\ufffe':'\uffff','😀':text}})
    for escaped in (False,True):
        raw=json.dumps({'rows':corpus},ensure_ascii=escaped,sort_keys=True,allow_nan=False).encode('utf-8')
        assert archive_digest(compressed(tmp_path,raw))==canonical_digest(json.loads(raw))

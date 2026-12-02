"""Canonical hashes without allocating a second complete annual JSON document."""
import hashlib
import json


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

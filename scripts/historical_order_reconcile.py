"""Operator CLI for official historical order reconciliation; shared ERP core."""
import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from app.services.historical_order_reconcile import parse, reconcile, reconcile_in_session

def main():
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ('file', 'shop-id', 'start', 'end', 'observed-at', 'output'):
        p.add_argument('--'+arg, required=True)
    p.add_argument('--shop-name', action='append', required=True)
    p.add_argument('--apply', action='store_true')
    a = p.parse_args()
    observed = datetime.fromisoformat(a.observed_at)
    if observed.tzinfo is None:
        raise ValueError('observed_at_timezone_required')
    raw = Path(a.file).read_bytes()
    payload = {'rows': parse(raw, a.shop_id, a.start, a.end, a.shop_name), 'shop_names': a.shop_name,
               'observed_at': a.observed_at, 'source_sha256': hashlib.sha256(raw).hexdigest()}
    out = Path(a.output)
    out.mkdir(parents=True, exist_ok=True)
    preview = out/'preview.json'
    expected = json.loads(preview.read_text(encoding='utf-8')) if a.apply else None
    if a.apply:
        with (out/'write-intent.json').open('x', encoding='utf-8') as f:
            json.dump({'source_sha256': payload['source_sha256']}, f)
    code = (Path(__file__).resolve().parents[1] / 'backend/app/services/historical_order_reconcile.py').read_text(encoding='utf-8')
    code += '\nprint(json.dumps(reconcile(json.loads('+repr(json.dumps(payload))+'),'+str(a.apply)+',json.loads('+repr(json.dumps(expected))+')),ensure_ascii=False))'
    args = [r'C:\Program Files\Git\usr\bin\ssh.exe', '-i', str(Path.home()/'.ssh/panse_nas'),
            '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-p', '2222', '15068803006@DS923plus',
            'sudo -n /var/packages/ContainerManager/target/usr/bin/docker exec -i -w /app panse-system-api-1 python -']
    r = subprocess.run(args, input=code, encoding='utf-8', capture_output=True, timeout=90)
    if r.returncode:
        raise RuntimeError(r.stderr[-2000:])
    result = json.loads(r.stdout)
    (out/('receipt.json' if a.apply else 'preview.json')).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in result.items() if k != 'ops'},ensure_ascii=False))


if __name__ == '__main__':
    main()

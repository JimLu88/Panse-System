"""Exercise the real Bash guard with a local SSH transport stub, never NAS."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import pytest

ROOT=Path(__file__).parents[2]
BASH=Path('C:/Program Files/Git/bin/bash.exe')
if not BASH.is_file():
    BASH=Path(shutil.which('bash') or '/bin/bash')


def test_mount_resolution_uses_longest_persistent_mount(tmp_path):
    spec=importlib.util.spec_from_file_location('release_lock',ROOT/'scripts/lib/finance_release_lock.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    mounts=[{'Type':'bind','Source':str(tmp_path/'wide'),'Destination':'/app'},
            {'Type':'bind','Source':str(tmp_path/'storage'),'Destination':'/app/storage'}]
    assert module.mounted_root('/app/storage/unified-finance-shadow',mounts)==tmp_path/'storage/unified-finance-shadow'
    with pytest.raises(ValueError):
        module.mounted_root('/outside',mounts)


@pytest.mark.parametrize('mode',['held','busy','unavailable','early_exit','lost','lost_child','lost_after_child'])
def test_bash_release_guard_blocks_busy_and_protects_nested_entrypoints(tmp_path,mode):
    stub=tmp_path/'ssh_stub.py';log=tmp_path/'calls.jsonl'
    stub.write_text('''import json,sys
from pathlib import Path
log,mode,command=sys.argv[1:]
with open(log,'a',encoding='utf-8') as f:f.write(json.dumps(command)+'\\n')
if 'base64.b64decode' in command:
 if mode=='early_exit': sys.exit(255)
 if mode=='busy': print('PANSE_FINANCE_BUSY:bootstrap.lock',flush=True);sys.exit(23)
 if mode=='unavailable': print('PANSE_FINANCE_GUARD_UNAVAILABLE:OSError',flush=True);sys.exit(24)
 print('PANSE_FINANCE_LOCK_HELD',flush=True)
 for count,line in enumerate(sys.stdin,1):
  if (mode=='lost' or mode=='lost_child' and count==2 or mode=='lost_after_child' and count==3): sys.exit(24)
  if line.strip()=='PING': print('PANSE_FINANCE_LOCK_HELD',flush=True)
''',encoding='utf-8')
    # All arguments are fixed test paths; no credentials or real transport.
    import shlex
    child=tmp_path/'child.sh'
    child.write_text('set -eu\nNAS_DIR=/child-only\nsource scripts/lib/nas_deploy_guard.sh\npanse_assert_finance_release_guard\n',encoding='utf-8')
    cmd=f'''set -eu
NAS_DIR=/test-release
SSH=({shlex.quote(sys.executable.replace(chr(92),'/'))} {shlex.quote(stub.as_posix())} {shlex.quote(log.as_posix())} {mode})
source scripts/lib/nas_deploy_guard.sh
panse_acquire_nas_deploy_lock
trap panse_release_nas_deploy_lock EXIT
panse_assert_finance_release_guard
echo PARENT_GUARD_PASSED
panse_run_with_finance_guard {shlex.quote(child.as_posix())}
[[ "$NAS_DIR" == /test-release ]]
panse_assert_finance_release_guard
echo SAFE_TO_RESTART
'''
    r=subprocess.run([str(BASH),'-c',cmd],cwd=ROOT,text=True,capture_output=True,timeout=25)
    calls=[json.loads(line) for line in log.read_text().splitlines()]
    if mode=='held':
        assert r.returncode==0,r.stderr+r.stdout
        assert 'SAFE_TO_RESTART' in r.stdout
    else:
        assert r.returncode!=0
        assert 'SAFE_TO_RESTART' not in r.stdout
    assert any('rmdir' in c for c in calls),r.stdout+r.stderr  # Own NAS lock always released.

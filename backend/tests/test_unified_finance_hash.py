import hashlib,json
import pytest
from app.services.unified_finance_hash import canonical_digest


@pytest.mark.parametrize('value',[{},[],None,False,-3,3.125,'中文\\n\"👋',
    {'a':[1,None,-0.0,'正常\n备注'],'中文':{'x':True}},
    [{'id':str(i),'note':'材料费汉字'*300,'value':i} for i in range(900)]])
def test_streamed_digest_is_byte_identical_to_original_contract(value):
    expected=hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    assert canonical_digest(value)==expected


@pytest.mark.parametrize('value',[float('nan'),float('inf'),{'amount':float('-inf')}])
def test_non_finite_value_is_still_rejected(value):
    with pytest.raises(ValueError):canonical_digest(value)

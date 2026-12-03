from copy import deepcopy
import pytest
from app.services.unified_finance_rolling import retained_managed_fields
from tests.test_unified_finance_rolling import Remote,row
from tests.test_unified_finance_incremental import working


def test_retired_number_cells_from_list_text_keep_numeric_ownership_and_human_notes():
    remote=Remote();working(remote,1)
    remote.client.append_records('t',[dict(row('current',123),编码='001',说明='原件')])
    remote.rows['r1']['fields']['你的备注']='人填写'
    original=remote.client.records
    def as_text(key):
        rows=original(key)
        for record in rows:record['fields']['金额']=str(record['fields']['金额'])
        return rows
    remote.client.records=as_text;remote.archives.add('1');working(remote,2)
    remote.client.append_records('t',[])
    owned=remote.state['rolling']['t']['rows']['one']
    assert owned['numeric']==['金额'] and owned['retired']
    assert remote.rows['r1']['fields']['编码']=='001'
    assert remote.rows['r1']['fields']['你的备注']=='人填写'
    remote.calls.clear();remote.client.append_records('t',[])
    assert not remote.calls


@pytest.mark.parametrize('bad',[False,True])
def test_old_pending_retirement_type_recovery_reads_without_resending_and_rejects_real_difference(bad):
    remote=Remote();working(remote,1)
    remote.client.append_records('t',[dict(row('current',123),编码='001')])
    prior=remote.state['rolling']['t']['rows']['one']
    after={k:deepcopy(remote.rows['r1']['fields'].get(k)) for k in prior['names']}
    after.update({'批次':'retired','记录编号':'retired:one','金额':'123'})
    operation={'kind':'update','items':[{'logical_id':'one','record_id':'r1','batch_id':'1','retired':True,'after':after}]}
    remote.state['rolling']['t']['pending']=operation
    remote.rows['r1']['fields'].update({**after,'金额':124 if bad else 123})
    calls=len(remote.calls)
    if bad:
        with pytest.raises(ValueError,match='unknown_readback_required'):
            remote.client._adopt('t',operation,remote.rows)
        assert remote.state['rolling']['t']['pending']==operation
    else:
        remote.client._adopt('t',operation,remote.rows)
        assert remote.state['rolling']['t']['pending'] is None
        assert remote.state['rolling']['t']['rows']['one']['numeric']==['金额']
    assert len(remote.calls)==calls


def test_only_declared_numeric_fields_are_converted_and_precision_is_not_rounded():
    prior={'names':['金额','编码'],'numeric':['金额']}
    assert retained_managed_fields({'金额':'12.50','编码':'001'},prior)=={'金额':12.5,'编码':'001'}
    with pytest.raises(ValueError):
        retained_managed_fields({'金额':'0.123456789012345678','编码':'001'},prior)

"""只读复核直辖市前缀，不调用改绑或费用写入。"""
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.services import wanshifu_order_service as service


def pair(city="北京"):
    common = dict(customer_name="测试", customer_phone="13800000001")
    w = SimpleNamespace(**common, match_method="phone_full", matched_order_no="T1",
                        status="交易成功", province=city, city=city, district="测试区",
                        address="测试路18号101室", created_time=datetime(2026, 10, 3),
                        finished_time=datetime(2026, 10, 4))
    o = SimpleNamespace(**common, order_date=date(2026, 10, 1), status="signed",
                        product_name="实木床", sku="1.8米",
                        customer_address=f"{city} {city}市 测试区 测试路18号101室")
    return w, o


@pytest.mark.parametrize("city", ["北京", "重庆", "上海", "天津"])
@pytest.mark.parametrize("template", ["{0} {0}市", "中国 {0}，{0}市", "{0}{0}市", "{0}市"])
def test_same_municipality(city, template):
    w, o = pair(city)
    w.city = city + "市"
    o.customer_address = template.format(city) + "测试区测试路18号101室"
    before = vars(o).copy(), vars(w).copy()
    assert service.review_match(w, o) == {
        "state": "verified_auto", "allow_cost_write": True, "reasons": []}
    assert before == (vars(o), vars(w))


@pytest.mark.parametrize("province,city,address", [
    ("北京", "北京", "重庆 重庆市"),
    ("上海", "上海", "上海 天津市"),
    ("天津", "天津", "河北省 天津 天津市"),
    ("北京", "上海", "北京 北京市"),
    ("河北省", "北京", "北京 北京市"),
    ("浙江省", "杭州", "浙江省 杭州 杭州市"),
    ("北京", "北京", "江苏省南京市北京北京路"),
    ("重庆", "重庆", "重庆 重庆 重庆市"),
])
def test_different_or_ambiguous_region_still_blocked(province, city, address):
    w, o = pair()
    w.province, w.city = province, city
    o.customer_address = address + "测试区测试路18号101室"
    assert "地址省市不一致" in service.review_match(w, o)["reasons"]


@pytest.mark.parametrize("field,value,reason", [
    ("customer_phone", "13900000002", "电话"),
    ("customer_address", "北京 北京市 测试区测试路99号", "门牌"),
    ("order_date", date(2026, 11, 1), "晚于"),
    ("status", "cancelled", "取消"),
    ("product_name", "木样", "木样"),
])
def test_other_conflicts_remain(field, value, reason):
    w, o = pair()
    setattr(o, field, value)
    result = service.review_match(w, o)
    assert result["state"] == "pending_review" and not result["allow_cost_write"]
    assert any(reason in message for message in result["reasons"])
    assert "地址省市不一致" not in result["reasons"]
    o.customer_address = o.customer_address.removeprefix("北京 ")
    assert service.review_match(w, o) == result


def test_duplicate_city_is_not_proof_of_detail_address():
    w, o = pair()
    w.address = None
    assert not service.review_match(w, o, method="name_city")["allow_cost_write"]

from copy import deepcopy
from datetime import date
from decimal import Decimal

import pytest

from app.models.order import Order, OrderDetail
from app.services import urgent_fulfillment_feishu as service, fulfillment_deadlines as deadlines
from app.services import settings_service, notify_service


DAY = "2026-11-26"
ROW = {"order_no": "synthetic-order", "label": "畔色999单", "sub_order_nos": ["child"],
       "due": "2026-11-30", "days": 4, "action": "发货", "reason": "已到提醒期限"}


@pytest.fixture
def remote(db_session, monkeypatch):
    state = {"records": [], "messages": [], "creates": 0, "fail": None}
    monkeypatch.setattr(service, "_ensure_table", lambda *a: "urgent-table")
    monkeypatch.setattr(service, "_ensure_colors", lambda *a: None)
    monkeypatch.setattr(notify_service, "get_alert_chat_id", lambda db: "alert-chat")
    def listing(db, token, table):
        if table == "urgent-table":
            records = deepcopy(state["records"])
            for r in records:
                value = r["fields"].get("剩余天数")
                if value is not None:
                    r["fields"]["剩余天数"] = str(value)
            return records
        return [
            {"record_id": "source1", "fields": {"订单号": ROW["order_no"], "子订单号": "child", "商品名称": "柜子", "SKU规格": "1000mm"}},
            {"record_id": "source2", "fields": {"订单号": ROW["order_no"], "子订单号": "refunded", "商品名称": "已退款椅子"}},
        ]
    state['views'] = [{"view_id": "original", "view_type": "grid", "view_name": "每日紧急清单",
                       "property": {"hidden_fields": ["manual"]}}]
    state['writes'] = []
    monkeypatch.setattr(service.fc, "list_table_fields", lambda *args: [
        {"field_name": n, "field_id": n} for n, _ in service.FIELDS])
    def request(db, method, url, **kwargs):
        body = kwargs.get("json")
        if method != "GET":
            state["writes"].append(url.rsplit("/", 1)[1])
        if url.endswith("/views"):
            if method == "POST":
                state["views"].append(dict(body, view_id="history"))
                if state["fail"] == "view_create":
                    raise TimeoutError()
            return {"items": deepcopy(state["views"])}
        if "/views/" in url:
            view = next(v for v in state["views"] if url.endswith(v["view_id"]))
            if method == "PATCH":
                view.update(deepcopy(body))
                if state["fail"] == "filter":
                    raise TimeoutError()
            return {"view": deepcopy(view)}
        if url.endswith("/records"):
            assert kwargs["params"]["view_id"] == "original"
            import json
            conditions = state["views"][0]["property"]["filter_info"]["conditions"]
            visible = [r for r in state["records"] if all(
                json.loads(c["value"]) == [r["fields"].get(c["field_id"])] for c in conditions)]
            if state["fail"] == "visibility":
                visible = []
            return {"items": visible, "total": len(visible), "has_more": False}
        if url.endswith("/batch_create"):
            state["creates"] += 1
            if state["fail"] == "before":
                raise TimeoutError("unknown")
            for r in body["records"]:
                state["records"].append({"record_id": str(len(state["records"])+1), "fields": deepcopy(r["fields"])})
            if state["fail"] == "after":
                raise TimeoutError("accepted but unknown")
        elif url.endswith("/batch_update"):
            for u in body["records"]:
                next(r for r in state["records"] if r["record_id"] == u["record_id"])["fields"].update(deepcopy(u["fields"]))
        elif "/im/v1/messages" in url:
            state["messages"].append(deepcopy(body))
            if state["fail"] == "message":
                raise TimeoutError("message outcome unknown")
            return {"message_id": "om_"+str(len(state["messages"]))}
        else:
            raise AssertionError(url)
        return {}
    monkeypatch.setattr(service.fc, "list_records", listing)
    monkeypatch.setattr(service.fc, "_req", request)
    return state


def test_same_day_updates_and_next_day_history(db_session, remote):
    first = service._sync(db_session, [ROW], DAY, DAY+" 09:10")
    assert first["status"] == "verified"
    assert remote["records"][0]["fields"]["商品名称"] == "柜子"
    assert remote["records"][0]["fields"]["紧急程度"] == "非常紧急"
    service._sync(db_session, [{**ROW, "days": -1}], DAY, DAY+" 10:10")
    assert remote["records"][0]["fields"]["紧急程度"] == "逾期"
    assert len(remote["messages"]) == remote["creates"] == 1
    service._sync(db_session, [], DAY, DAY+" 11:10")
    assert remote["records"][0]["fields"]["清单状态"] == "已退出今日清单"
    service._sync(db_session, [ROW], "2026-11-27", "2026-11-27 09:10")
    assert len(remote["records"]) == len(remote["messages"]) == 2
    assert remote["records"][0]["fields"]["统计日期"] == DAY


@pytest.mark.parametrize("failure", ["before", "after"])
def test_unknown_creation_never_replayed(db_session, remote, failure):
    remote["fail"] = failure
    with pytest.raises(TimeoutError):
        service._sync(db_session, [ROW], DAY, DAY)
    remote["fail"] = None
    if failure == "before":
        with pytest.raises(RuntimeError, match="未知"):
            service._sync(db_session, [ROW], DAY, DAY)
    else:
        assert service._sync(db_session, [ROW], DAY, DAY)["status"] == "verified"
    assert remote["creates"] == 1


def test_unknown_message_does_not_resend(db_session, remote):
    remote["fail"] = "message"
    with pytest.raises(TimeoutError):
        service._sync(db_session, [ROW], DAY, DAY)
    remote["fail"] = None
    with pytest.raises(RuntimeError, match="原群消息"):
        service._sync(db_session, [ROW], DAY, DAY)
    assert len(remote["messages"]) == 1


def test_bad_readback_sends_no_message(db_session, remote, monkeypatch):
    original = service.fc.list_records
    def corrupt(db, token, table):
        records = original(db, token, table)
        if table == "urgent-table" and records:
            records[0]["fields"]["商品名称"] = "wrong"
        return records
    monkeypatch.setattr(service.fc, "list_records", corrupt)
    with pytest.raises(RuntimeError, match="未全部核实"):
        service._sync(db_session, [ROW], DAY, DAY)
    assert not remote["messages"]


def test_partial_refund_kept_full_refund_excluded(db_session):
    order = Order(platform="淘宝", order_no="refund-test", status="paid", order_date=date(2026, 11, 1),
                  paid_amount=Decimal("900"), buyer_payable_amount=Decimal("1000"),
                  refund_amount=Decimal("100"), refund_status="退款成功")
    line = OrderDetail(order_no=order.order_no, sub_order_no="c", source="import", line_status="paid",
                       qty=1, factory_no=999, amount=Decimal("1000"), refund_amount=Decimal("100"), refund_status="退款成功")
    db_session.add_all([order, line]); db_session.flush()
    rows = deadlines.pending_orders(db_session, date(2026, 11, 26))
    assert len(rows) == 1 and rows[0]["refund_note"]
    line.refund_amount = Decimal("1000"); db_session.flush()
    assert deadlines.pending_orders(db_session, date(2026, 11, 26)) == []


def test_actionable_notices_are_preserved():
    for title in ["取数登录", "畔色 ERP | 发货报表待口令", "畔色 ERP | 自动化状态", "新品开发阶段催办", "活动价保说明链接缺失"]:
        assert not notify_service._erp_only_in_alert_chat(title, "warn", "需要处理")
    assert not notify_service._erp_only_in_alert_chat("月度财务报表", "error", "生成失败")


def test_table_create_recovered_from_intent(db_session, monkeypatch):
    tables = []
    monkeypatch.setattr(service, "_tables", lambda *a: deepcopy(tables))
    monkeypatch.setattr(service.fc, "list_table_fields", lambda *a: [{"field_name": n, "type": t} for n, t in service.FIELDS])
    def create(*a, **kw):
        tables.append({"table_id": "new", "name": service.TABLE_NAME})
        raise TimeoutError("accepted but unknown")
    monkeypatch.setattr(service.fc, "_req", create)
    with pytest.raises(TimeoutError):
        service._ensure_table(db_session, "base", {})
    state = service._load(db_session)
    assert state["table_create_pending"]
    assert service._ensure_table(db_session, "base", state) == "new"
    assert len(tables) == 1
    with pytest.raises(RuntimeError, match="不接管"):
        service._ensure_table(db_session, "base", {})


@pytest.mark.parametrize("payload,valid", [
    ({"has_more": False, "items": None, "total": 0}, True),
    ({"has_more": False, "items": None, "total": 3}, False),
    ({"has_more": True, "items": None, "total": 0}, False),
    ({"has_more": False, "items": "invalid", "total": 0}, False),
])
def test_official_empty_table_and_incomplete_pages(db_session, monkeypatch, payload, valid):
    monkeypatch.setattr(service.fc, "_req", lambda *a, **kw: payload)
    if valid:
        assert service.fc.list_records(db_session, "base", "empty") == []
    else:
        with pytest.raises(service.fc.FeishuError, match="invalid_pagination"):
            service.fc.list_records(db_session, "base", "empty")


@pytest.mark.parametrize("actual,expected,equal", [
    ("-7", -7, True), ("0", 0, True), ("5.0", 5, True), (None, None, True),
    ("", None, True), ("", 0, False), ("-7", 7, False), ("5.1", 5, False),
    ("NaN", 1, False), ("not a number", 1, False), (True, 1, False),
])
def test_number_readback_preserves_values(actual, expected, equal):
    assert service._same({"剩余天数": actual}, {"剩余天数": expected}) is equal


def test_images_follow_exact_active_children_and_ignore_readback_metadata():
    source = [
        {"fields": {"订单号": ROW["order_no"], "子订单号": "child", "工厂下单图": [{"file_token": "a", "name": "order.jpg", "url": "temporary"}]}},
        {"fields": {"订单号": ROW["order_no"], "子订单号": "child2", "工厂下单图": [{"file_token": "b"}, {"file_token": "a"}]}},
        {"fields": {"订单号": ROW["order_no"], "子订单号": "refunded", "工厂下单图": [{"file_token": "wrong"}]}},
        {"fields": {"订单号": "other", "子订单号": "child", "工厂下单图": [{"file_token": "wrong2"}]}},
    ]
    row = {**ROW, "sub_order_nos": ["child", "child2"]}
    fields = next(iter(service.build_rows([row], source, DAY, DAY).values()))
    assert fields["工厂下单图"] == [{"file_token": "a"}, {"file_token": "b"}]
    assert service._same({"工厂下单图": [{"file_token": "b", "size": 42}, {"file_token": "a", "url": "changed"}]}, {"工厂下单图": fields["工厂下单图"]})
    assert not service._same({"工厂下单图": [{"file_token": "wrong"}]}, {"工厂下单图": fields["工厂下单图"]})


def test_missing_source_does_not_clear_existing_images(db_session, remote):
    service._sync(db_session, [ROW], DAY, DAY)
    remote["records"][0]["fields"]["工厂下单图"] = [{"file_token": "employee-image"}]
    service._sync(db_session, [ROW], DAY, DAY+" 10:00")
    assert remote["records"][0]["fields"]["工厂下单图"] == [{"file_token": "employee-image"}]
    assert len(remote["messages"]) == 1


def test_image_field_created_once_and_unknown_reconciled(db_session, monkeypatch):
    monkeypatch.setattr(service, "_tables", lambda *a: [{"table_id": "owned", "name": service.TABLE_NAME}])
    fields = [{"field_name": n, "type": t} for n, t in service.FIELDS if n != "工厂下单图"]
    monkeypatch.setattr(service.fc, "list_table_fields", lambda *a: deepcopy(fields))
    calls = []
    def create(db, base, table, name, kind):
        calls.append(table)
        fields.append({"field_name": name, "type": kind})
        raise TimeoutError("unknown but created")
    monkeypatch.setattr(service.fc, "create_field", create)
    with pytest.raises(TimeoutError):
        service._ensure_table(db_session, "base", {"app_token": "base", "table_id": "owned"})
    assert service._ensure_table(db_session, "base", service._load(db_session)) == "owned"
    assert calls == ["owned"]
    assert not service._load(db_session).get("image_field_pending")

@pytest.mark.parametrize("parent,shipped,keep", [
    ("shipped", "shipped", True), ("paid", "signed", True),
    ("cancelled", "shipped", False), ("signed", "shipped", False),
    ("shipped", "cancelled", False), ("部分发货", "cancelled", True)])
def test_remaining_child_only(db_session, parent, shipped, keep):
    order = Order(platform="淘宝", order_no="p", status=parent, order_date=date(2026, 11, 1),
                  paid_amount=200, ship_date=date(2026, 11, 20))
    db_session.add(order)
    for no, status in [("p", "paid"), ("a", shipped), ("b", "paid"), ("c", "paid")]:
        db_session.add(OrderDetail(order_no="p", sub_order_no=no, source="import", line_status=status,
                                   qty=1, amount=100, refund_amount=100 if no == "c" else 0))
    db_session.flush()
    rows = deadlines.pending_orders(db_session, date.fromisoformat(DAY))
    assert [r["sub_order_nos"] for r in rows] == ([["b"]] if keep else [])


def test_view_switch_and_silent_replay(db_session, remote):
    import json
    service._sync(db_session, [ROW], DAY, DAY, notify=False)
    remote["records"][0]["fields"].update({"员工": "保留", "跟进事项": "已电话联系"})
    original = deepcopy(remote["records"][0])
    remote["writes"].clear()
    service._sync(db_session, [ROW], DAY, DAY+" 12:20", notify=False)
    assert not remote["writes"]
    tomorrow = "2026-11-27"
    result = service._sync(db_session, [{**ROW, "days": 3}], tomorrow, tomorrow, notify=False)
    assert result["url"].endswith("&view=original")
    assert remote["records"][0] == original
    assert remote["records"][1]["fields"]["剩余天数"] == 3
    current, history = remote["views"]
    assert current["property"]["hidden_fields"] == ["manual"]
    for view, op, conjunction in [(current, "is", "and"), (history, "isNot", "or")]:
        info = view["property"]["filter_info"]
        assert info["conjunction"] == conjunction
        assert [(c["operator"], json.loads(c["value"])) for c in info["conditions"]] == [
            (op, [tomorrow]), (op, ["待跟进"])]
    assert not remote["messages"]


@pytest.mark.parametrize("failure", ["filter", "view_create", "visibility"])
def test_interrupted_view_reconcile(db_session, remote, failure):
    remote["fail"] = failure
    with pytest.raises((TimeoutError, RuntimeError)):
        service._sync(db_session, [ROW], DAY, DAY)
    assert not remote["messages"]
    remote["fail"] = None
    service._sync(db_session, [ROW], DAY, DAY)
    assert len(remote["views"]) == 2
    assert remote["creates"] == len(remote["messages"]) == 1


def test_reject_stale_inputs_and_serialize(db_session, remote, monkeypatch):
    from datetime import datetime
    monkeypatch.delenv("PANSE_DISABLE_NOTIFY", raising=False)
    settings_service.set_value(db_session, service.ENABLED_KEY, "1")
    db_session.commit()
    clock = datetime(2026, 11, 26, 9, 10, tzinfo=deadlines._BEIJING)
    with pytest.raises(RuntimeError, match="源为空"):
        service.sync_daily(db_session, now=clock)
    monkeypatch.setattr(service, "_source", lambda *_: ([ROW], "v1"))
    with pytest.raises(RuntimeError, match="不一致"):
        service.sync_daily(db_session, [], now=clock)
    with service._lock(db_session), pytest.raises(RuntimeError, match="正在同步"):
        service.sync_daily(db_session, now=clock, notify=False)
    assert not remote["writes"]
    service.sync_daily(db_session, now=clock.replace(hour=8))
    assert not remote["messages"]
    with pytest.raises(RuntimeError, match="旧日期"):
        service.sync_daily(db_session, now=clock.replace(day=25))
    service.sync_daily(db_session, now=clock)
    service.sync_daily(db_session, now=clock)
    assert len(remote["messages"]) == 1


def test_silent_catchup_after_interruption(db_session, remote, monkeypatch):
    monkeypatch.delenv("PANSE_DISABLE_NOTIFY", raising=False)
    settings_service.set_value(db_session, service.ENABLED_KEY, "1")
    db_session.commit()
    from datetime import datetime
    from app.services import agent_ingest_service
    clock = datetime(2026, 11, 26, 12, 10, tzinfo=deadlines._BEIJING)
    def poll():
        return service.sync_daily(db_session, now=clock, changes_only=True, notify=False)["status"]
    monkeypatch.setattr(agent_ingest_service, "is_running", lambda: True)
    assert poll() == "deferred"
    monkeypatch.setattr(agent_ingest_service, "is_running", lambda: False)
    versions = iter(["v1", "v2"])
    monkeypatch.setattr(service, "_source", lambda *_: ([ROW], next(versions)))
    with pytest.raises(RuntimeError, match="变化"):
        poll()
    assert not remote["writes"]
    monkeypatch.setattr(service, "_source", lambda *_: ([ROW], "v2"))
    assert poll() == "verified"
    assert poll() == "unchanged"
    monkeypatch.setattr(service, "_source", lambda *_: ([], "v3"))
    assert poll() == "verified"
    assert remote["records"][0]["fields"]["清单状态"] == "已退出今日清单"
    assert not remote["messages"]

@pytest.mark.parametrize("new_image", [True, False])
def test_only_retired_child_image_removed(db_session, remote, monkeypatch, new_image):
    original = service.fc.list_records
    def source(db, token, table):
        if table == "urgent-table":
            return original(db, token, table)
        return [{"fields": {"订单号": ROW["order_no"], "子订单号": child,
                            "商品名称": child, "工厂下单图": [{"file_token": x} for x in pics]}}
                for child, pics in [("first", ["one", "shared"]),
                                    ("second", ["two", "shared"] if new_image else [])]]
    monkeypatch.setattr(service.fc, "list_records", source)
    def sync(children):
        service._sync(db_session, [{**ROW, "sub_order_nos": children}], DAY, DAY, notify=False)
    sync(["first", "second"])
    fields = remote["records"][0]["fields"]
    fields["工厂下单图"].append({"file_token": "employee"})
    sync(["second"])
    assert fields["子订单号"] == fields["商品名称"] == "second"
    assert {x["file_token"] for x in fields["工厂下单图"]} == (
        {"two", "shared", "employee"} if new_image else {"employee"})
    assert not remote["messages"]


def test_incomplete_new_batch_cannot_use_old_success(db_session, monkeypatch):
    from app.models.import_file import ImportedFile
    from app.services import agent_ingest_service as agent
    monkeypatch.setattr(agent, "order_data_fresh", lambda *a, **kw: True)
    snapshot = {"taobao_orders_complete_batch_id": "orders-20261125-previous",
                "taobao_orders_complete_business_date": "2026-11-25"}
    item = ImportedFile(kind="taobao", stored_path="synthetic",
        row_summary={"automation_batch_id": "orders-20261126-new", "agent_status": "pending_password"})
    db_session.add(item)
    db_session.flush()
    assert not service._reports_ready(db_session, snapshot, DAY)
    item.row_summary = {**item.row_summary, "agent_status": "imported"}
    db_session.flush()
    assert not service._reports_ready(db_session, snapshot, DAY)
    snapshot.update(taobao_orders_complete_batch_id="orders-20261126-new",
                    taobao_orders_complete_business_date=DAY)
    assert service._reports_ready(db_session, snapshot, DAY)
    monkeypatch.setattr(agent, "order_data_fresh", lambda *a, **kw: False)
    assert not service._reports_ready(db_session, snapshot, DAY)


def test_same_day_chat_change_cannot_send_twice(db_session, remote, monkeypatch):
    service._sync(db_session, [ROW], DAY, DAY)
    monkeypatch.setattr(notify_service, "get_alert_chat_id", lambda db: "new-chat")
    service._sync(db_session, [ROW], DAY, DAY)
    assert len(remote["messages"]) == 1

def test_filter_timeout_then_day_change(db_session, remote):
    service._sync(db_session, [ROW], DAY, DAY, notify=False)
    remote["fail"] = "filter"
    with pytest.raises(TimeoutError):
        service._sync(db_session, [ROW], "2026-11-27", "2026-11-27", notify=False)
    remote["fail"] = None
    service._sync(db_session, [ROW], "2026-11-28", "2026-11-28", notify=False)
    assert service._load(db_session)["view_day"] == "2026-11-28"
    assert len(remote["records"]) == 3
    assert not remote["messages"]

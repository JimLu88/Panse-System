"""Catalog acceptance cases: coverage, shared facts and distinct physical outputs."""
import pytest

from app.services.unified_finance_catalog import can_write_note, get_catalog, get_table


def test_approved_ui_coverage_and_no_container_double_count():
    catalog = get_catalog()
    tables = catalog["tables"]
    assert len(tables) == 149
    assert len({table["logical_id"] for table in tables}) == 149
    assert sum(table["classification"] == "财务直接" for table in tables) == 57
    assert sum(table["classification"] == "来源" for table in tables) == 67
    assert sum(table["classification"] == "非财务" for table in tables) == 25
    assert sum(table["logical_id"].startswith("dynamic:") for table in tables) == 2
    assert {row["planned_total"] for row in catalog["base_limits"]} == {65, 43, 75, 32}


def test_operating_and_monthly_share_facts_but_not_physical_output():
    monthly, operating = get_table("reports_monthly"), get_table("reports_operating")
    assert monthly["dataset"] == operating["dataset"] == "months"
    assert monthly["table_key"] != operating["table_key"]
    assert monthly["independent_physical_table"] and operating["independent_physical_table"]
    assert get_table("expenses")["dataset"] == "components"
    assert can_write_note("expenses")


def test_unprovisioned_tables_never_claim_links_or_reconciliation():
    for table in get_catalog()["tables"]:
        assert table["source_datasets"]
        assert table["feishu_url"] is None
        assert table["feishu_table_id"] is None
        assert table["binding_status"] == "not_provisioned"
        if table["classification"] == "非财务":
            assert table["read_only"]
            assert not can_write_note(table["table_key"])


def test_mutation_of_one_response_cannot_change_later_catalog():
    first = get_catalog()
    first["tables"][0]["name"] = "overwritten"
    assert get_catalog()["tables"][0]["name"] != "overwritten"


def test_two_result_tabs_cannot_bind_same_physical_table():
    binding = {"table_id": "tbl_same", "base_id": "baseA", "verified": True}
    with pytest.raises(ValueError, match="共用"):
        get_catalog({"reports_monthly": binding, "reports_operating": binding})


@pytest.mark.parametrize("url", ["javascript:alert(1)", "https://feishu.cn.evil.test/base/a", "https://name:secret@tenant.feishu.cn/base/a", "http://tenant.feishu.cn/base/a"])
def test_result_links_cannot_escape_feishu_or_inject_script(url):
    with pytest.raises(ValueError, match="HTTPS"):
        get_catalog({"reports_monthly": {"feishu_url": url}})


def test_real_binding_still_needs_verification_flag():
    binding = {"table_id": "tbl_month", "feishu_url": "https://tenant.feishu.cn/base/example"}
    assert get_catalog({"reports_monthly": binding})["tables"] != []
    table = next(row for row in get_catalog({"reports_monthly": binding})["tables"] if row["table_key"] == "reports_monthly")
    assert table["binding_status"] == "not_verified"
    with pytest.raises(KeyError):
        get_table("not_a_table")

"""Approved physical-table catalog for the isolated unified-finance workspace.

This module contains no database or network access. Result tables are distinct
physical tables even when they read a common immutable calculation dataset.
Only real provisioned bindings may supply a Feishu URL/table identifier.
"""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse, parse_qs


_DATA_PATH = Path(__file__).with_name("unified_finance_catalog_data.json")


@lru_cache(maxsize=1)
def _approved_catalog() -> dict[str, Any]:
    data = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
    tables = data["tables"]
    all_tables = tables + data["support_tables"]
    if len(tables) != data['result_table_count'] or len({row["table_key"] for row in all_tables}) != len(all_tables):
        raise ValueError("统一财务目录不完整或存在重复键")
    if any(not row.get("independent_physical_table") for row in tables):
        raise ValueError("固定结果表必须各有独立物理表")
    if any(not row.get("dataset") or not row.get("source_datasets") for row in tables):
        raise ValueError("结果表缺少真实来源合同")
    for row in data["base_limits"]:
        if row["planned_total"] > row["target_limit"] or row["target_limit"] > row["hard_limit"]:
            raise ValueError("目录超过批准的Base容量")
    return data


def _safe_feishu_url(value: Any) -> str | None:
    if value in (None, ""):
        return None
    parsed = urlparse(str(value))
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password
            or not any(host == suffix or host.endswith("." + suffix)
                       for suffix in ("feishu.cn", "larksuite.com"))):
        raise ValueError("飞书结果链接必须是已核验的飞书HTTPS地址")
    return str(value)


def get_catalog(bindings: Mapping[str, Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Return a fresh catalog, optionally decorated with verified provisionings.

    No binding implies not_provisioned. A URL alone is never taken as proof of
    a created table or completed financial reconciliation.
    """
    catalog = deepcopy(_approved_catalog())
    by_key = {row["table_key"]: row for row in catalog["tables"] + catalog["support_tables"]}
    directory_keys={'finance_results_directory','business_sources_directory','tools_status_directory',
                    'partition_directory','case_partition_directory'}
    catalog['directories']=[]
    assigned: set[tuple[str, str]] = set()
    navigation_views=set()
    navigation_tables=set()
    for key, binding in (bindings or {}).items():
        if key not in by_key:
            if key in directory_keys:
                catalog['directories'].append({'table_key':key,'feishu_url':_safe_feishu_url(binding.get('feishu_url')),
                    'feishu_table_id':binding.get('table_id'),'binding_status':'verified' if binding.get('verified') is True else 'not_verified'})
                continue
            raise ValueError(f"未知财务目录键: {key}")
        row = by_key[key]
        table_id = binding.get("feishu_table_id") or binding.get("table_id")
        if binding.get('partition_navigation') is True:
            parts=binding.get('parts')
            if (binding.get('verified') is not True or not isinstance(parts,list) or not parts
                    or any(not isinstance(part,Mapping) for part in parts)):
                raise ValueError('分表导航缺少已核验的完整物理分片')
            def exact_identity(value, *, require_view=False):
                url=_safe_feishu_url(value.get('feishu_url'))
                base=value.get('base_id');table=value.get('table_id')
                if not url or not base or not table or value.get('verified') is not True:
                    raise ValueError('分表链接身份不完整')
                parsed=urlparse(url);query=parse_qs(parsed.query)
                if parsed.path.rstrip('/')!='/base/'+str(base) or query.get('table')!=[str(table)]:
                    raise ValueError('分表链接与已核验表身份不一致')
                if require_view and (len(query.get('view',[]))!=1 or not query['view'][0]):
                    raise ValueError('分表导航缺少独立视图')
                return (str(base),str(table)),query.get('view',[''])[0]
            nav_identity,view=exact_identity(binding,require_view=True)
            if (*nav_identity,view) in navigation_views:
                raise ValueError('两个固定结果表不能共用同一个分表导航视图')
            navigation_views.add((*nav_identity,view));navigation_tables.add(nav_identity)
            for part in parts:
                identity,_=exact_identity(part)
                if identity in assigned:
                    raise ValueError('两个固定结果表不能共用同一个飞书物理表')
                assigned.add(identity)
            if binding.get('part_count',len(parts))!=len(parts):
                raise ValueError('分表导航记录的片数与明细不一致')
            row['feishu_parts']=deepcopy(parts)
            row['partition_count']=len(parts)
        elif table_id:
            identity = (str(binding.get("base_id") or row["base_key"]), str(table_id))
            if identity in assigned:
                raise ValueError("两个固定结果表不能共用同一个飞书物理表")
            assigned.add(identity)
        row["feishu_table_id"] = str(table_id) if table_id else None
        row["feishu_url"] = _safe_feishu_url(binding.get("feishu_url"))
        row['retained_notes_url']=_safe_feishu_url(binding.get('retained_notes_url'))
        row["binding_status"] = "verified" if table_id and binding.get("verified") is True else "not_verified"
        row["binding_verified_at"] = binding.get("verified_at") if row["binding_status"] == "verified" else None
    if assigned & navigation_tables:
        raise ValueError('分表导航不能充当财务明细表')
    return catalog


def get_table(table_key: str) -> dict[str, Any]:
    for row in _approved_catalog()["tables"] + _approved_catalog()["support_tables"]:
        if row["table_key"] == table_key:
            return deepcopy(row)
    raise KeyError(table_key)


def list_source_datasets() -> list[str]:
    return sorted({source for row in _approved_catalog()["tables"] for source in row["source_datasets"]})


def can_write_note(table_key: str) -> bool:
    row = get_table(table_key)
    return row.get("allowed_note") is True and row.get("read_only") is not True

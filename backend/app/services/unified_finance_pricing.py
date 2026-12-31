"""Pure, evidence-preserving price lookup for unified finance.

This module never imports the legacy recomputation services. A price reference
is not permission to overwrite an order's saved estimate or an actual expense.
All published money uses integer fen; unknown money remains None.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import copy
import hashlib
import json
import re
from typing import Any, Mapping


COMPONENT_FIELDS = {
    "wood": "wood_cost", "parts": "external_parts_cost",
    "packing": "packaging_cost", "logistics": "logistics_cost",
    "install": "install_cost", "physical": "physical_cost",
}


def _lineage_digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,
        separators=(',',':'),default=str).encode('utf-8')).hexdigest()


def prepare_price_lineage(snapshot: Mapping, evidence: Mapping | None) -> dict:
    """Validate frozen original-cell correspondence without changing any price.

    File bytes are verified when the evidence is built. This pure consumer binds
    that archived proof to exact live rows and money; it never treats a matching
    later workbook as proof that an earlier price was effective on an order day.
    """
    if evidence is None:
        return {}
    if (evidence.get('schema')!='product-price-source-lineage.v1'
            or evidence.get('currency')!='CNY' or not isinstance(evidence.get('rows'),list)
            or not isinstance(evidence.get('source_documents'),list)
            or evidence.get('rows_sha256')!=_lineage_digest(evidence['rows'])):
        raise ValueError('invalid_product_price_lineage_contract')
    documents={}
    for doc in evidence['source_documents']:
        ident=doc.get('document_id')
        if (not ident or ident in documents or not doc.get('path')
                or not re.fullmatch('[0-9a-f]{64}',str(doc.get('sha256','')))):
            raise ValueError('invalid_product_price_lineage_document')
        documents[ident]=doc
    tables=snapshot.get('tables',snapshot);index={}
    targets={name:{str(r.get('id')):r for r in tables.get(name,[])}
             for name in ('pricing_sku','pricing_sku_version')}
    if any(len(rows)!=len(tables.get(name,[])) for name,rows in targets.items()):
        raise ValueError('ambiguous_product_price_lineage_target')
    allowed=set(COMPONENT_FIELDS.values())|{'factory_cost'}
    for item in evidence['rows']:
        key=(item.get('target_table'),str(item.get('target_id')))
        expected=item.get('expected_costs_cents');proofs=item.get('sources')
        if (key[0] not in targets or key in index or not item.get('sku_code')
                or not isinstance(expected,dict) or set(expected)!=allowed
                or any(v is not None and type(v) is not int for v in expected.values())
                or not isinstance(proofs,list) or not proofs):
            raise ValueError('invalid_product_price_lineage_identity')
        for proof in proofs:
            cells=proof.get('cells');derived=proof.get('derived_fields',{})
            mapping=proof.get('mapping',{})
            if (proof.get('document_id') not in documents or not isinstance(cells,dict)
                    or set(cells)|set(derived)!=allowed or set(cells)&set(derived)
                    or proof.get('relationship') not in {'exact_original_row','applied_sync_row','historical_reference_only'}
                    or mapping.get('target_sku_code')!=item['sku_code']
                    or not mapping.get('source_sku') or not mapping.get('source_product_code')
                    or not re.fullmatch('[0-9a-f]{64}',str(mapping.get('evidence_sha256','')))):
                raise ValueError('invalid_product_price_lineage_cells')
            coordinates={(c.get('sheet'),c.get('coordinate')) for c in cells.values()}
            if len(coordinates)!=len(cells):
                raise ValueError('duplicate_product_price_lineage_cell')
            code_cell=mapping.get('exact_sku_code_cell')
            norm=lambda v:re.sub(r'\s+','',str(v or '')).replace('（','(').replace('）',')')
            if code_cell:
                identity_valid=str(code_cell.get('value','')).strip()==item['sku_code']
            else:
                identity_valid=all(norm(mapping.get(k,{}).get('value'))==norm(mapping['source_sku'])
                                   for k in ('list_sku_cell','factory_sku_cell'))
            if not identity_valid:
                raise ValueError('product_price_lineage_source_sku_mismatch')
            for field,cell in cells.items():
                if (not cell.get('sheet') or type(cell.get('row')) is not int or cell['row']<1
                        or not re.fullmatch(r'[A-Z]+[1-9][0-9]*',str(cell.get('coordinate','')))
                        or int(re.search(r'\d+$',cell['coordinate']).group())!=cell['row']
                        or money_cents(cell.get('value'))!=expected[field]):
                    raise ValueError('product_price_lineage_original_value_mismatch')
            for field,operands in derived.items():
                if field!='physical_cost' or operands!=['factory_cost','logistics_cost','install_cost']:
                    raise ValueError('invalid_product_price_lineage_derivation')
                values=[expected[f] for f in operands]
                if any(v is None for v in values) or sum(values)!=expected[field]:
                    raise ValueError('product_price_lineage_derived_value_mismatch')
        target=targets[key[0]].get(key[1])
        same=bool(target and target.get('sku_code')==item['sku_code'])
        if same:
            try:
                same=all(money_cents(target.get(k))==v for k,v in expected.items())
            except ValueError:
                same=False
        if key[0]=='pricing_sku_version' and same:
            same=all(iso_day(target.get(k))==item.get(k) for k in ('period_start','period_end'))
        index[key]={'status':'verified_original_cells' if same else 'stale_source_anchor',
                    'target_table':key[0],'target_id':key[1],'sku_code':item['sku_code'],
                    'sources':[{**copy.deepcopy(p),'document':copy.deepcopy(documents[p['document_id']])}
                               for p in proofs] if same else [],
                    'effective_date_proven_by_workbook':False}
    return index


def decimal_value(value: Any) -> Decimal | None:
    """Reject bool, nonfinite and malformed amounts instead of silently zeroing."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("a confirmation flag is not an amount")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"invalid decimal: {value!r}") from exc
    if not result.is_finite():
        raise ValueError("amount must be finite")
    return result


def money_cents(value: Any) -> int | None:
    number = decimal_value(value)
    if number is None:
        return None
    try:
        cents = int((number * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, OverflowError) as exc:
        raise ValueError("amount is outside the supported exact range") from exc
    if abs(cents) > (1 << 53) - 1:
        raise ValueError("amount is outside the supported exact range")
    return cents


def iso_day(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        return None


def positive_quantity(value: Any) -> int | None:
    try:
        number = decimal_value(value)
    except ValueError:
        return None
    if number is None or number <= 0 or number != number.to_integral_value():
        return None
    return int(number)


def resolve_order_pricing(order: Mapping[str, Any], snapshot: Mapping[str, Any], *, _visited=None, lineage_index=None) -> dict:
    """Resolve an exact SKU and dated version; never choose a sibling SKU.

    No history and no proof the current row existed unchanged on the order date
    means unknown. A stored order estimate is separately retained, not relabeled
    as a historical product price. Overlapping versions are an explicit conflict.
    """
    tables = snapshot.get("tables", snapshot)
    sku = order.get("sku_code")
    day = iso_day(order.get("order_date"))
    result = {
        "order_id": str(order.get("order_no") or order.get("id") or ""),
        "sku_code": sku, "effective_on": day, "status": "unresolved",
        "version_id": None, "source": None, "unit_components_cents": {},
        "source_lineage": {"status":"price_version_unresolved","sources":[]},
        "formula_rows": [],
        "quantity": positive_quantity(order.get("qty")), "issues": [],
        "stored_estimates": {k: order.get(k) for k in (
            "theoretical_cost", "wood_cost_est", "est_parts", "est_packing",
            "est_logistics", "est_install")},
    }
    visited = set(_visited or ())
    if result["order_id"] in visited:
        result["issues"].append("cyclic_sub_order_identity")
        return result
    visited.add(result["order_id"])
    # Imported main-order summary rows coexist with real child lines. Only
    # exact, unique child identities whose amounts close to the parent receipt
    # may replace the parent SKU; BOM expansions are never sales lines.
    child_rows = [r for r in tables.get("order_details", [])
        if str(r.get("order_no")) == result["order_id"] and r.get("source") == "import"
        and r.get("sub_order_no") and str(r["sub_order_no"]) != result["order_id"]
        and not r.get("bom_material_code")]
    if child_rows:
        children = {}
        for child in child_rows:
            key = str(child["sub_order_no"])
            comparable = {k: child.get(k) for k in ("sku_code", "qty", "amount")}
            if key in children and comparable != {k: children[key].get(k) for k in comparable}:
                result["issues"].append("conflicting_exact_sub_order")
                return result
            children[key] = child
        try:
            amounts = [money_cents(r.get("amount")) for r in children.values()]
            gross = money_cents(order.get("paid_amount"))
            complete = all(v is not None for v in amounts) and gross is not None and sum(amounts) == gross
            if not complete and gross is not None and all(v is not None and v>=0 for v in amounts):
                freight = money_cents(order.get("buyer_freight"))
                merchandise = money_cents(order.get("buyer_payable_amount"))
                if freight and freight>0 and sum(amounts)==merchandise and merchandise+freight==gross:
                    complete = True
                    result["buyer_freight_in_gross_cents"] = freight
        except ValueError:
            complete = False
        if not complete:
            result["issues"].append("child_receipts_do_not_close_to_parent")
            return result
        parts = []
        for key, child in sorted(children.items()):
            resolved = resolve_order_pricing({"order_no": key, "sku_code": child.get("sku_code"),
                "qty": child.get("qty"), "order_date": order.get("order_date")}, snapshot,
                _visited=visited, lineage_index=lineage_index)
            parts.append(resolved)
        if any(p["status"] not in {"historical", "current_dated", "composed_children"} or not p["quantity"] for p in parts):
            result["issues"].append("child_product_version_unproven")
            result["child_price_snapshots"] = parts
            return result
        result.update(status="composed_children", source="order_details+pricing_versions", quantity=1,
            item_quantity=sum(positive_quantity(c.get("qty")) or 0 for c in children.values()),
            version_id="children:" + ";".join(f"{p['order_id']}={p['version_id']}" for p in parts),
            child_price_snapshots=parts)
        result['source_lineage']={'status':'composed_child_sources',
            'children':[{'order_id':p['order_id'],**p['source_lineage']} for p in parts]}
        for category in COMPONENT_FIELDS:
            values = [p["unit_components_cents"].get(category) for p in parts]
            result["unit_components_cents"][category] = (sum(value * p["quantity"] for value, p in zip(values, parts))
                if all(value is not None for value in values) else None)
        for child in parts:
            for formula in child["formula_rows"]:
                result["formula_rows"].append(dict(formula, order_id=result["order_id"], sub_order_id=child["order_id"]))
        for category in ("wood", "parts", "packing", "logistics", "install", "physical"):
            formula_values = [next((f["amount_cents"] for f in p["formula_rows"]
                if f["id"] == f"price:{p['order_id']}:{category}"), None) for p in parts]
            result["formula_rows"].append({"id": f"price:{result['order_id']}:{category}",
                "order_id": result["order_id"], "category": category, "sku_code": None,
                "formula": "SUM(operand_amounts_cents)",
                "operand_ids": [f"price:{p['order_id']}:{category}" for p in parts],
                "operand_amounts_cents": formula_values,
                "amount_cents": sum(formula_values) if all(v is not None for v in formula_values) else None,
                "source_table": result["source"], "source_version": result["version_id"],
                "effective_on": day, "status": result["status"]})
        return result
    if not sku or not day:
        result["issues"].append("missing_exact_sku_or_order_date")
        return result
    versions = [v for v in tables.get("pricing_sku_version", []) if v.get("sku_code") == sku]
    matched = [v for v in versions if iso_day(v.get("period_start"))
               and iso_day(v.get("period_end"))
               and iso_day(v["period_start"]) <= day < iso_day(v["period_end"])]
    if len(matched) > 1:
        result["issues"].append("overlapping_price_versions")
        return result
    row = None
    if matched:
        row = matched[0]
        result.update(status="historical", source="pricing_sku_version",
                      version_id=str(row.get("id")))
    else:
        current = [p for p in tables.get("pricing_sku", []) if p.get("sku_code") == sku]
        if len(current) != 1:
            result["issues"].append("missing_or_duplicate_exact_sku")
            return result
        candidate = current[0]
        ends = [iso_day(v.get("period_end")) for v in versions]
        ends = [e for e in ends if e]
        last_change = iso_day(candidate.get("updated_at"))
        # Current rows can substantiate an open interval only when their last
        # mutation is no later than the order date. Future edits cannot leak back.
        if last_change and last_change <= day and (not ends or day >= max(ends)):
            row = candidate
            result.update(status="current_dated", source="pricing_sku",
                          version_id=f"current:{row.get('id')}:{last_change}")
        else:
            result["issues"].append("historical_price_unproven_preserve_order_estimate")
            return result
    result['source_lineage']=copy.deepcopy((lineage_index or {}).get((result['source'],str(row.get('id'))),
        {'status':'original_row_unavailable','target_table':result['source'],
         'target_id':str(row.get('id')),'sku_code':sku,'sources':[]}))
    for component, field in COMPONENT_FIELDS.items():
        try:
            value = money_cents(row.get(field))
        except ValueError:
            value = None
            result["issues"].append(f"invalid_price:{field}")
        if value is not None and value < 0:
            value = None
            result["issues"].append(f"negative_price:{field}")
        result["unit_components_cents"][component] = value
    stored_fields = {"wood": "wood_cost_est", "parts": "est_parts", "packing": "est_packing",
                     "logistics": "est_logistics", "install": "est_install"}
    if result["quantity"] is not None and result["quantity"] > 1:
        try:
            matches = [money_cents(order.get(field)) == result["unit_components_cents"].get(cat)
                       and result["unit_components_cents"].get(cat) is not None
                       for cat, field in stored_fields.items()]
            exact_whole = (money_cents(order.get("theoretical_cost")) is not None
                and money_cents(order.get("theoretical_cost")) == result["unit_components_cents"].get("physical"))
        except ValueError:
            matches, exact_whole = [], False
        if all(matches) and len(matches) == 5 and exact_whole:
            # Example: a 1-yuan link records qty=3200 while every original
            # order total and billed unit agrees with one product. Neither 1
            # nor 3200 is silently invented as physical production quantity.
            result.update(status="unresolved", proposed_quantity=result["quantity"], quantity=None)
            result["issues"].append("quantity_conflicts_with_saved_whole_product_cost")
            return result
    if result["quantity"] is None:
        result["issues"].append("quantity_unconfirmed")
    # Independent formula operands, rather than a copy of the old order total.
    # The closed historical version is the proof for its stored unit inputs.
    oid = result["order_id"]
    qty = result["quantity"]
    for category in ("wood", "parts", "packing", "logistics", "install"):
        unit = result["unit_components_cents"].get(category)
        result["formula_rows"].append({"id": f"price:{oid}:{category}", "order_id": oid,
            "sku_code": sku, "category": category, "unit_amount_cents": unit,
            "quantity_numerator": qty, "quantity_denominator": 1,
            "amount_cents": unit * qty if unit is not None and qty is not None else None,
            "formula": "ROUND(unit_amount_cents*quantity_numerator/quantity_denominator,0)",
            "source_table": result["source"], "source_version": result["version_id"],
            "effective_on": day, "status": result["status"], "operand_ids": [],
            "source_lineage_ref":f"{result['source']}:{row.get('id')}",
            "source_lineage_status":result['source_lineage']['status']})
    by_category = {r["category"]: r for r in result["formula_rows"]}
    for category, operands in (("factory", ("wood", "parts", "packing")),
                                ("physical", ("wood", "parts", "packing", "logistics", "install"))):
        values = [by_category[k]["amount_cents"] for k in operands]
        result["formula_rows"].append({"id": f"price:{oid}:{category}", "order_id": oid,
            "sku_code": sku, "category": category, "formula": "SUM(operand_amounts_cents)",
            "operand_ids": [by_category[k]["id"] for k in operands], "operand_amounts_cents": values,
            "amount_cents": sum(values) if all(v is not None for v in values) else None,
            "source_table": result["source"], "source_version": result["version_id"],
            "effective_on": day, "status": result["status"]})
    return result


def normalize_parts_override(value: Any) -> dict:
    """Separate manual cost evidence from flags and excluded deductions.

    A boolean like parts_total_confirmed must never reach Decimal. A deduction
    explicitly excluded from parts is provenance, not another material category.
    """
    result = {"amounts_cents": {}, "metadata": {}, "issues": []}
    if value is None:
        return result
    if not isinstance(value, dict):
        result["issues"].append("invalid_parts_override_object")
        return result
    metadata_names = {
        "parts_total_confirmed", "socket_addon_confirmed", "confirmed_socket_qty",
        "socket_qty", "confirmed_socket_unit_cost", "parts_unit_cost",
        "confirmed_socket_total", "confirmed_socket_freight", "freight_per_order", "primary_order_no", "supplier",
        "factory_aftersales_deduction_excluded", "confirmed_by", "confirmed_at",
        "source", "note", "evidence", "rule_version",
    }
    for key, raw in value.items():
        if key in metadata_names or isinstance(raw, bool):
            result["metadata"][key] = raw
            continue
        try:
            amount = money_cents(raw)
        except ValueError:
            result["metadata"][key] = raw
            result["issues"].append(f"non_amount_override:{key}")
            continue
        if amount is None or amount < 0:
            result["issues"].append(f"invalid_override_amount:{key}")
        else:
            result["amounts_cents"][key] = amount
    return result


def composite_reserve(order, price, tables):
    """Provisional whole-price comparison only. Never creates a dated SKU version."""
    if (price.get("issues")!=["child_product_version_unproven"] or order.get("is_custom")
            or order.get("theoretical_cost") is not None or not order.get("order_date")):
        return
    children = price["child_price_snapshots"]
    purchased = {r["product_code"] for r in tables.get("purchased_products", [])}
    main = [c for c in children if c.get("issues")==["missing_or_duplicate_exact_sku"]]
    if len(children)!=2 or len(main)!=1 or any(c.get("quantity")!=1 for c in children):
        return
    sku=main[0]["sku_code"]
    if not sku or sku!=order.get("sku_code"):
        return
    chair=next(c for c in children if c is not main[0])
    if chair["status"] not in {"current_dated", "historical"} or chair.get("issues"):
        return
    unit=chair["unit_components_cents"]
    records=[r for r in tables.get("pricing_sku",[]) if r.get("sku_code")==chair["sku_code"]]
    if chair["status"] == "historical":
        # A catalogue refresh closes the previous interval. Keep the original
        # order-day price, never the replacement row or a sibling product.
        day = iso_day(order["order_date"])
        if not day or chair.get("source") != "pricing_sku_version" or chair.get("effective_on") != day:
            return
        versions = [v for v in tables.get("pricing_sku_version", [])
                    if v.get("sku_code") == chair["sku_code"] and iso_day(v.get("period_start"))
                    and iso_day(v.get("period_end")) and iso_day(v["period_start"]) <= day < iso_day(v["period_end"])]
        if (len(versions) != 1 or not versions[0].get("id")
                or str(versions[0]["id"]) != chair["version_id"]
                or not versions[0].get("product_code")
                or len(records) != 1 or records[0].get("product_code") != versions[0]["product_code"]):
            return
        try:
            if any(money_cents(versions[0].get(field)) != unit.get(k) for k, field in COMPONENT_FIELDS.items()):
                return
        except ValueError:
            return
    if (len(records)!=1 or records[0].get("product_code") not in purchased
            or not unit.get("physical") or unit["wood"]!=unit["physical"]
            or any(unit.get(k) not in (None,0) for k in ("parts","packing","logistics","install"))):
        return
    lines=[r for r in tables.get("order_details",[]) if r.get("sku_code")==sku
           and r.get("source")=="import" and not r.get("bom_material_code")]
    specs={r.get("sku_name") for r in lines if r.get("order_no")==order["order_no"]}
    if len(specs)!=1 or not all(specs):
        return
    ids={r["order_no"] for r in lines if r.get("sku_name") in specs}
    peers=[o for o in tables.get("orders",[]) if o.get("order_no") in ids
           and o.get("sku_code")==sku and o.get("platform")==order.get("platform")
           and positive_quantity(o.get("qty"))==1 and not o.get("is_custom")
           and o.get("status") in {"signed","shipped","paid"} and iso_day(o.get("order_date"))
           and iso_day(o["order_date"])<iso_day(order["order_date"])]
    if len({r["order_no"] for r in peers})<3:
        return
    fields=("theoretical_cost","wood_cost_est","est_parts","est_packing","est_logistics","est_install")
    versions={tuple(money_cents(r.get(k)) for k in fields) for r in peers}
    if len(versions)!=1:
        return
    amounts=versions.pop()
    if any(a is None or a<0 for a in amounts) or not amounts[0]:
        return
    comparison=max(amounts[0],sum(amounts[1:]))
    return {"rule":"identical_spec_composite_reserve","peer_order_ids":sorted({r["order_no"] for r in peers}),
            "sku":sku,"table_cents":comparison,"whole_purchase_sku":chair["sku_code"],
            "whole_purchase_version":chair["version_id"],"whole_purchase_cents":unit["physical"],
            "amount_cents":comparison+unit["physical"]}

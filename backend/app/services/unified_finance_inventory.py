"""Versioned, pure inventory costing. No legacy writes and no external IO.

Policy groups are explicitly confirmed warehouse/code/spec/unit identities.
Purchase allocation is NOT a receipt, a lock is NOT consumption, and payment
is NOT another expense. Opening quantity/value and movement links require
evidence. Batch-specific issues use their receipt; fungible groups consume
each available receipt proportionally (perpetual moving weighted average).

Original receipt shares are retained as exact rational numbers. Integer-fen
rounding uses differences of cumulative rounded bounds; returned shares refer
to the original issue. Every lot satisfies cost = net issues + remaining value.
Late price versions revalue the same historical shares, never add another cost.
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections import defaultdict
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from app.services.unified_finance_hash import financial_tables

SCHEMA = "unified-finance-inventory.v1"
POLICY_SCHEMA = "unified-finance-inventory-policy.v1"
EVIDENCE_SCHEMA = "unified-finance-inventory-evidence.v1"
TABLE = "calculation_09"
SCALE = 10000  # native purchases allow four quantity decimals
MAX_INT = 999_999_999_999_999  # independently observed Feishu numeric bound
REQUIRED_TABLES = ("part_inventory", "product_inventory", "part_purchases",
    "order_accessory_items", "inventory_lock_ledger", "product_stock_movement", "part_returns")
INPUT_TABLES = REQUIRED_TABLES + ("orders", "factory_orders")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False, default=str).encode()).hexdigest()


def integer(value, *, nonnegative=False):
    if type(value) is not int or abs(value) > MAX_INT or (nonnegative and value < 0):
        raise ValueError("inventory_not_exact_integer")
    return value


def units(value, *, signed=False):
    if isinstance(value, (bool, float)) or value is None:
        raise ValueError("inventory_quantity_unknown_or_inexact")
    try:
        scaled = Decimal(str(value)) * SCALE
        if not scaled.is_finite() or scaled != scaled.to_integral_value():
            raise ValueError("inventory_quantity_precision")
        return integer(int(scaled), nonnegative=not signed)
    except (InvalidOperation, TypeError):
        raise ValueError("inventory_quantity_invalid") from None


def cents(value):
    if value is None:
        return None
    if isinstance(value, (bool, float)):
        raise ValueError("inventory_amount_inexact")
    try:
        scaled = Decimal(str(value)) * 100
        if not scaled.is_finite() or scaled != scaled.to_integral_value():
            raise ValueError("inventory_amount_precision")
        return integer(int(scaled), nonnegative=True)
    except (InvalidOperation, TypeError):
        raise ValueError("inventory_amount_invalid") from None


def day(value):
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        moment = datetime.fromisoformat(value)
        if moment.tzinfo:
            moment = moment.astimezone(timezone(timedelta(hours=8)))
        return moment.date().isoformat()
    except ValueError:
        return None


def proof(value):
    return isinstance(value, dict) and bool(value)


def rounded(amount, share):
    if amount is None:
        return None
    numerator = integer(integer(amount) * integer(share.numerator))
    denominator = integer(share.denominator)
    q, rem = divmod(abs(numerator), denominator)
    return integer((q + int(rem * 2 >= denominator)) * (-1 if numerator < 0 else 1))


def interval(amount, start, end):
    if amount is None:
        return None
    return integer(rounded(amount, end) - rounded(amount, start))


def _unique(rows, label, errors):
    found, conflicts = {}, set()
    for row in rows:
        if not isinstance(row, dict) or row.get("id") is None:
            errors.append(_error("invalid_identity", label))
            continue
        key = str(row["id"])
        if key in found and found[key] != row:
            conflicts.add(key)
            errors.append(_error("conflicting_identity", label + ":" + key))
        else:
            found[key] = copy.deepcopy(row)
    return {k: found[k] for k in sorted(found) if k not in conflicts}


def _error(code, identity, **details):
    return {"id": "inventory:" + code + ":" + str(identity), "code": "inventory_" + code,
        "source_id": str(identity), "blocking": True, "amount_cents": None, **details}


def derive_policy(snapshot):
    """Derive the approved methods only for exact, unambiguous captured identities.

    The runtime persists this result once. A later source change does not mutate
    the saved policy. Current material price is never an opening inventory cost.
    """
    tables = snapshot.get("tables", {})
    errors, groups = [], []
    materials = defaultdict(list)
    for row in tables.get("materials", []):
        materials[row.get("code")].append(row)
    candidates = defaultdict(list)
    for table, kind in (("part_inventory", "part"), ("product_inventory", "product")):
        for row in tables.get(table, []):
            identity = f"{table}:{row.get('id')}"
            code = row.get("material_code") if kind == "part" else row.get("product_code")
            spec = row.get("spec") or (row.get("sku") if kind == "product" else None)
            unit = row.get("unit")
            material = None
            if kind == "part":
                matches = materials.get(code, [])
                if len(matches) == 1:
                    material = matches[0]
                    if unit is None:
                        unit = material.get("unit")
                    if row.get("unit") and material.get("unit") and row["unit"] != material["unit"]:
                        errors.append(_error("policy_unit_conflict", identity)); continue
                if material is None or type(material.get("is_custom")) is not bool:
                    errors.append(_error("policy_material_ambiguous", identity)); continue
            if not all(isinstance(x, str) and x.strip() for x in (row.get("warehouse"), code, spec, unit)):
                errors.append(_error("policy_identity_incomplete", identity)); continue
            method = "batch_actual" if kind == "product" or material.get("is_custom") else "moving_average"
            key = (kind, row["warehouse"], code, spec, unit, row.get("sku") if kind == "product" else None)
            candidates[key].append((row, material, identity, method))
    for key, matches in sorted(candidates.items(), key=lambda pair: str(pair[0])):
        if len(matches) != 1:
            errors.append(_error("policy_duplicate_inventory_identity", digest(key))); continue
        row, material, identity, method = matches[0]
        group = {"id": "stock:" + digest(key)[:24], "kind": key[0], "warehouse": key[1],
            "code": key[2], "spec": key[3], "unit": key[4], "method": method,
            "evidence": {"source_id": identity, "source_hash": digest(row),
                "method_basis": "approved_finance_plan_20261202_section_8_paragraph_6"}}
        if key[5]:
            group["sku"] = key[5]
        if material is not None:
            group["evidence"]["material_source_hash"] = digest(material)
        groups.append(group)
    return {"schema": POLICY_SCHEMA, "version": "inventory-policy-v1-" + digest(groups)[:20],
        "locked": True, "groups": groups, "exceptions": errors}


def normalize_inventory(snapshot, *, policy=None, evidence=None):
    """Read captured tables only; annotations bind to exact source-row hashes.

    Existing records never acquire an invented opening value, business date,
    receipt, lot choice or SKU. The optional evidence is a versioned supplement,
    not a new legacy table. An empty captured table differs from a missing one.
    """
    cutoff = day(snapshot.get("as_of"))
    if cutoff is None:
        raise ValueError("inventory_cutoff_required")
    tables = snapshot.get("tables", {})
    policy = copy.deepcopy(policy if policy is not None else snapshot.get("inventory_policy"))
    evidence = copy.deepcopy(evidence if evidence is not None else snapshot.get("inventory_evidence"))
    errors = copy.deepcopy(policy.get("exceptions", [])) if isinstance(policy, dict) else []
    groups = {}
    if not isinstance(policy, dict) or policy.get("schema") != POLICY_SCHEMA or policy.get("locked") is not True or not policy.get("version"):
        errors.append(_error("policy_not_locked", "policy"))
    else:
        groups = _unique(policy.get("groups", []), "group", errors)
        for key, group in list(groups.items()):
            if (group.get("method") not in {"batch_actual", "moving_average"}
                    or group.get("kind") not in {"part", "product"}
                    or not all(isinstance(group.get(k), str) and group[k] for k in ("warehouse", "code", "spec", "unit"))
                    or not proof(group.get("evidence"))):
                errors.append(_error("group_not_confirmed", key)); del groups[key]
    if evidence is None:
        evidence = {"schema": EVIDENCE_SCHEMA}
    if not isinstance(evidence, dict) or evidence.get("schema") != EVIDENCE_SCHEMA:
        raise ValueError("inventory_evidence_contract_invalid")
    for name in REQUIRED_TABLES:
        if name not in tables:
            errors.append(_error("source_missing", name))
    source_rows = {}
    for name in INPUT_TABLES:
        for identity, row in _unique(tables.get(name, []), name, errors).items():
            source_rows[f"{name}:{identity}"] = row
    links, bad_links = {}, set()
    for link in evidence.get("event_links", []):
        identity = link.get("source_id")
        if (identity in links or identity in bad_links or identity not in source_rows or not proof(link.get("evidence"))
                or link.get("source_hash") != digest(source_rows.get(identity))):
            links.pop(identity, None); bad_links.add(identity)
            errors.append(_error("stale_or_duplicate_event_evidence", identity)); continue
        links[identity] = link

    def group_for(kind, row, identity):
        linked = links.get(identity, {}).get("group_id")
        code = row.get("material_code") if kind == "part" else row.get("product_code")
        candidates = [g for g in groups.values() if g["kind"] == kind
            and g["warehouse"] == row.get("warehouse") and g["code"] == code
            and (not row.get("spec") or g["spec"] == row["spec"])
            and (not row.get("unit") or g["unit"] == row["unit"])]
        if kind == "product" and row.get("sku_code", row.get("sku")):
            candidates = [g for g in candidates if g.get("sku", g["spec"]) == row.get("sku_code", row.get("sku"))]
        if linked:
            candidates = [g for g in candidates if g["id"] == linked]
        if len(candidates) != 1:
            errors.append(_error("group_ambiguous", identity)); return None
        return candidates[0]["id"]

    positions = []
    for table, kind in (("part_inventory", "part"), ("product_inventory", "product")):
        for key, row in source_rows.items():
            if not key.startswith(table + ":"):
                continue
            group = group_for(kind, row, key)
            try:
                physical = units(row.get("physical_qty"))
                locked = units(row.get("locked_qty"))
                defective = units(row.get("defective_qty", "0")) if kind == "part" else 0
            except ValueError as exc:
                errors.append(_error(str(exc), key)); physical = locked = defective = None
            positions.append({"id": key, "group_id": group, "physical_units": physical,
                "locked_units": locked, "defective_units": defective, "source_id": key,
                "source_hash": digest(row), "as_of": cutoff})

    from app.services.unified_finance_purchase_evidence import purchase_mirrors
    mirrors = purchase_mirrors(tables, cutoff)
    if mirrors and any(str(r.get("purchase_id")) in mirrors for k in ("event_links", "cost_versions")
                       for r in evidence.get(k, [])):
        raise ValueError("summary_inventory_conflict")
    # Line amounts are never replaced by a repeated invoice header total.
    purchases = []
    for key, row in source_rows.items():
        if not key.startswith("part_purchases:") or str(row.get("id")) in mirrors:
            continue
        try:
            qty = units(row.get("qty"))
            if qty == 0:
                raise ValueError("inventory_zero_purchase_quantity")
            goods, freight, total = (cents(row.get(k)) for k in ("amount", "freight", "total_amount"))
            same_file = [r for k, r in source_rows.items() if k.startswith("part_purchases:")
                and row.get("source_file_id") is not None and r.get("source_file_id") == row["source_file_id"]]
            if goods is not None and freight is not None:
                amount = integer(goods + freight)
                if len(same_file) > 1 and freight > 0:
                    # Legacy screenshot imports repeat invoice-level freight
                    # on every material line. Without an allocation proof it
                    # cannot be capitalized repeatedly as per-line freight.
                    errors.append(_error("freight_allocation_unconfirmed", key)); amount = None
                elif len(same_file) <= 1 and total is not None and total != amount:
                    errors.append(_error("purchase_total_conflict", key)); amount = None
            elif goods is not None and total == goods and len(same_file) <= 1:
                amount = goods  # explicit equal line total establishes no extra freight
            else:
                amount = None
            if amount is None:
                errors.append(_error("purchase_cost_unconfirmed", key))
        except ValueError as exc:
            errors.append(_error(str(exc), key)); qty = amount = None
        source_day = day(row.get("purchase_date"))
        versions = [{"id": "source:" + digest(row), "amount_cents": amount,
            "recorded_on": source_day, "provisional": amount is None or source_day is None,
            "evidence": {"source_id": key, "source_hash": digest(row)}}]
        for version in evidence.get("cost_versions", []):
            if str(version.get("purchase_id")) != str(row["id"]):
                continue
            if version.get("source_hash") != digest(row) or not proof(version.get("evidence")) or not day(version.get("recorded_on")):
                errors.append(_error("cost_version_unproven", str(version.get("id")))); continue
            try:
                integer(version.get("amount_cents"), nonnegative=True)
            except ValueError:
                errors.append(_error("cost_version_invalid", str(version.get("id")))); continue
            versions.append(copy.deepcopy(version))
        usable = [v for v in versions if not v.get("provisional") and v.get("amount_cents") is not None
            and day(v.get("recorded_on")) and day(v["recorded_on"]) <= cutoff]
        if qty and usable:
            effective_day = max(day(v["recorded_on"]) for v in usable)
            effective = [v for v in usable if day(v["recorded_on"]) == effective_day]
            if len({v["amount_cents"] for v in effective}) == 1 and any(not str(v["id"]).startswith("source:") for v in effective):
                for error in errors:
                    if error["source_id"] == key and error["code"] in {
                            "inventory_purchase_cost_unconfirmed", "inventory_purchase_total_conflict",
                            "inventory_freight_allocation_unconfirmed"}:
                        error.update(blocking=False, superseded_by_cost_version=effective[-1]["id"])
        purchases.append({"id": str(row["id"]), "source_id": key, "source_hash": digest(row),
            "purchase_no": row.get("purchase_no"), "material_code": row.get("material_code"),
            "spec": row.get("spec"), "kind": "part",
            "quantity_units": qty, "purchase_date": day(row.get("purchase_date")), "cost_versions": versions})

    allocations = []
    # A real, non-customer factory restock has its own batch identity. Expected
    # selling/manufacturing prices never stand in for a factory bill.
    restock_factory_ids = {str(row.get("entity_id")) for key, row in source_rows.items()
        if key.startswith("product_stock_movement:") and row.get("reason") == "restock_receipt"
        and row.get("entity_type") == "factory_order"}
    for key, row in source_rows.items():
        if (not key.startswith("factory_orders:") or str(row.get("id")) not in restock_factory_ids
                or row.get("source_order_id") is not None):
            continue
        if row.get("voided_at") or row.get("factory_cost_type", "normal") != "normal":
            continue
        try:
            qty = units(row.get("qty"))
            if not qty:
                raise ValueError("inventory_zero_purchase_quantity")
            amount = cents(row.get("factory_bill_amount"))
        except ValueError:
            qty = amount = None
        purchases.append({"id": "factory:" + str(row["id"]), "source_id": key,
            "source_hash": digest(row), "purchase_no": row.get("factory_order_no"),
            "material_code": row.get("product_code"), "kind": "product", "sku": row.get("sku"),
            "quantity_units": qty, "purchase_date": day(row.get("order_date")), "cost_versions": [
                {"id": "source:" + digest(row), "amount_cents": amount,
                 "recorded_on": cutoff, "evidence": {"source_id": key, "source_hash": digest(row)}}]})
    for key, row in source_rows.items():
        if not key.startswith("order_accessory_items:") or row.get("part_purchase_id") is None:
            continue
        try:
            qty = units(row.get("qty_required"))
        except ValueError:
            qty = None
        allocations.append({"id": key, "purchase_id": str(row["part_purchase_id"]),
            "order_id": row.get("order_no"), "material_code": row.get("material_code"),
            "quantity_units": qty, "status_claim": row.get("status"), "source_id": key,
            "is_consumption": False})

    events = []
    ignore = {"lock", "release"}
    kind_map = {"inbound": "receipt", "consume": "issue", "outbound_unlocked": "issue",
        "return_in": "return", "ship": "issue", "restock_receipt": "receipt", "reversal": "return",
        "defect_out": "defect_out", "defect_repair": "defect_repair",
        "defect_scrap": "scrap", "defect_return": "supplier_return"}
    for key, row in source_rows.items():
        if not key.startswith(("inventory_lock_ledger:", "product_stock_movement:")):
            continue
        link = links.get(key, {})
        native = row.get("kind", row.get("reason"))
        kind = kind_map.get(native, "reservation" if native in ignore else "unresolved")
        part = bool(row.get("material_code"))
        source_kind = row.get("source_kind", row.get("entity_type"))
        source_id = row.get("source_id", row.get("entity_id"))
        factory = source_rows.get("factory_orders:" + str(source_id), {}) if source_kind == "factory_order" else {}
        identity_row = dict(row)
        if native == "restock_receipt" and factory.get("sku"):
            identity_row["sku"] = factory["sku"]
        group = group_for("part" if part else "product", identity_row, key)
        occurred = day(row.get("occurred_on")) or day(link.get("occurred_on"))
        conflict = False
        try:
            signed_qty = units(row.get("qty"), signed=True)
            if (key.startswith("product_stock_movement:") and
                    ((native == "ship" and signed_qty >= 0) or
                     (native == "restock_receipt" and signed_qty <= 0))):
                raise ValueError("inventory_event_direction_conflict")
            if native == "reversal" and signed_qty < 0:
                kind = "receipt_reversal"
            if key.startswith("inventory_lock_ledger:") and signed_qty <= 0:
                raise ValueError("inventory_event_direction_conflict")
            qty = abs(signed_qty)
            if not qty:
                raise ValueError("inventory_zero_event_quantity")
        except ValueError as exc:
            errors.append(_error(str(exc), key, group_id=group)); qty = None; conflict = True
        purchase_id = link.get("purchase_id")
        if row.get("source_kind") in {"purchase", "part_purchase"}:
            if purchase_id is not None and str(purchase_id) != str(row.get("source_id")):
                errors.append(_error("purchase_link_conflict", key, group_id=group)); purchase_id = None; conflict = True
            else:
                purchase_id = row.get("source_id")
        if native == "restock_receipt":
            factory_purchase = "factory:" + str(source_id)
            if (not factory or factory.get("source_order_id") is not None or not factory.get("sku")
                    or factory.get("product_code") != row.get("product_code")
                    or (purchase_id is not None and str(purchase_id) != factory_purchase)):
                errors.append(_error("factory_receipt_identity_conflict", key, group_id=group)); conflict = True
            purchase_id = factory_purchase
        order_id = None
        if row.get("source_kind", row.get("entity_type")) in {"platform_order", "order"}:
            owner = source_rows.get("orders:" + str(row.get("source_id", row.get("entity_id"))), {})
            order_id = owner.get("order_no")
        elif row.get("source_kind", row.get("entity_type")) == "factory_order":
            owner = source_rows.get("factory_orders:" + str(row.get("source_id", row.get("entity_id"))), {})
            order_id = owner.get("platform_order_no")
        if kind == "unresolved":
            errors.append(_error("event_kind_requires_allocation", key, native_kind=native))
        if kind != "reservation" and occurred is None:
            errors.append(_error("actual_event_date_missing", key))
        events.append({"id": key, "group_id": group, "kind": kind, "native_kind": native,
            "occurred_on": occurred, "recorded_at": row.get("created_at"), "quantity_units": qty,
            "purchase_id": str(purchase_id) if purchase_id is not None else None,
            "lot_id": link.get("lot_id"), "reverses_event_id": link.get("reverses_event_id"),
            "supplier_return_id": link.get("supplier_return_id"),
            "order_id": order_id, "source_id": key, "source_hash": digest(row),
            "sequence": link.get("sequence"), "source_conflict": conflict,
            "evidence": {"source_id": key, "source_hash": digest(row)}})
    # Supplier refund/repair/scrap money does not create a second stock movement.
    returns = [dict(row, id=key, source_hash=digest(row)) for key, row in source_rows.items() if key.startswith("part_returns:")]
    for row in returns:
        linked = [e for e in events if e.get("supplier_return_id") == row["id"]]
        valid = False
        try:
            row["amount_cents"] = cents(row.get("amount"))
            disposition = {"returned": ("supplier_return", "refund"), "scrapped": ("scrap", "scrap_loss"),
                "repaired": ("defect_repair", "repair_fee")}.get(row.get("disposition"))
            if len(linked) == 1 and disposition:
                ev = linked[0]; group = groups.get(ev.get("group_id"), {})
                valid = (ev["kind"] == disposition[0] and row.get("amount_kind") == disposition[1]
                    and row.get("material_code") == group.get("code")
                    and row.get("warehouse") == group.get("warehouse")
                    and units(row.get("qty")) == ev.get("quantity_units")
                    and day(row.get("processed_at")) == ev.get("occurred_on")
                    and bool(ev.get("reverses_event_id")))
        except ValueError:
            row["amount_cents"] = None
        if not valid:
            errors.append(_error("supplier_return_movement_link_required", row["id"],
                related_purchase_no=row.get("related_purchase_no")))
            for ev in linked:
                ev["source_conflict"] = True
    return_ids = {r["id"] for r in returns}
    for ev in events:
        if ev["kind"] in {"scrap", "supplier_return", "defect_repair"} and ev.get("supplier_return_id") not in return_ids:
            ev["source_conflict"] = True
            errors.append(_error("disposition_money_link_required", ev["id"], group_id=ev.get("group_id")))
    return {"schema": SCHEMA, "as_of": cutoff, "policy": policy, "groups": list(groups.values()),
        "purchases": purchases, "purchase_allocations": allocations, "events": events,
        **({"purchase_summary_proofs": {
            pid: {**proof, "versions": {str(i): "source:" + digest(source_rows["part_purchases:" + str(i)])
                                        for i in [proof["summary_id"], *proof["detail_ids"]]}}
            for pid, proof in mirrors.items()}} if mirrors else {}),
        "openings": copy.deepcopy(evidence.get("openings", [])), "source_positions": positions,
        "supplier_returns": returns, "exceptions": errors, "input_hash": digest({
            **({"purchase_summary_proofs": mirrors} if mirrors else {}), "tables": financial_tables(
            {name: tables[name] for name in INPUT_TABLES if name in tables}),
            "policy": policy, "evidence": evidence, "as_of": cutoff})}


def _replaced_summaries(facts, prior, current):
    """Only retire the unchanged, previously unassigned duplicate of existing detail rows."""
    def amount(rows, pid, versions):
        row = rows.get("purchase-allocation:unallocated:" + pid, {})
        value = row.get("cost_cents")
        if (row.get("kind") == "purchase_assignment" and row.get("order_id") is None
                and row.get("lot_id") == "purchase:" + pid and row.get("source_id") == "part_purchases:" + pid
                and row.get("cost_version") == versions[pid] and row.get("sign") == 1
                and row.get("start_numerator") == 0 and row.get("start_denominator") == 1
                and row.get("end_numerator") == row.get("end_denominator") == 1
                and type(value) is int and value > 0 and value == row.get("amount_cents")):
            return value

    retired = {}
    for pid, proof in facts.get("purchase_summary_proofs", {}).items():
        versions = proof["versions"]
        total = proof["amount_cents"]
        details = [str(i) for i in proof["detail_ids"]]
        if (not prior or amount(prior, pid, versions) != total or len(set(details)) != len(details)
                or pid in details or len(details) < 2):
            continue
        values = [amount(current, i, versions) for i in details]
        if None not in values and sum(values) == total and values == [amount(prior, i, versions) for i in details]:
            retired["purchase-allocation:unallocated:" + pid] = {
                "reason": "summary_replaced_by_existing_details", "flow_id": proof["flow_id"],
                "payment_proof": proof["payment_proof"], "detail_ids": proof["detail_ids"]}
    return retired


def calculate_inventory(facts, *, previous=None):
    """Cost only evidenced movements; all returned datasets are new objects.

    `previous` is an immutable prior inventory result. Its comparison produces
    audit adjustments, never additional expense rows or legacy mutations.
    """
    facts = copy.deepcopy(facts)
    errors = facts.get("exceptions", [])
    groups = _unique(facts.get("groups", []), "group", errors)
    purchases = _unique(facts.get("purchases", []), "purchase", errors)
    cutoff = facts["as_of"]
    formulas, movements, lots = [], [], {}
    group_lots = defaultdict(list)
    opened = set()
    issues, defects = {}, {}
    defect_resolved = defaultdict(int)
    invalid_groups = set()
    if not isinstance(facts.get("policy"), dict) or facts["policy"].get("locked") is not True or not facts["policy"].get("version"):
        errors.append(_error("policy_not_locked", "policy")); invalid_groups.update(groups)
    for key, group in groups.items():
        if (group.get("method") not in {"batch_actual", "moving_average"}
                or group.get("kind") not in {"part", "product"}
                or not proof(group.get("evidence"))):
            errors.append(_error("group_not_confirmed", key)); invalid_groups.add(key)
    returned = defaultdict(int)
    receipt_quantities = defaultdict(int)

    def fault(code, identity, group=None, **details):
        errors.append(_error(code, identity, group_id=group, **details))
        if group is not None:
            invalid_groups.add(group)

    def price(purchase):
        versions = purchase.get("cost_versions", [])
        valid, seen, invalid = [], {}, False
        for version in versions:
            try:
                if version.get("provisional") is True:
                    continue
                identity = version.get("id")
                if not identity or not proof(version.get("evidence")) or not day(version.get("recorded_on")):
                    raise ValueError("cost_version_unproven")
                if identity in seen and seen[identity] != version:
                    raise ValueError("cost_version_identity_conflict")
                seen[identity] = version
                amount = version.get("amount_cents")
                if amount is not None:
                    integer(amount, nonnegative=True)
                if day(version["recorded_on"]) <= cutoff:
                    valid.append(version)
            except (ValueError, TypeError, AttributeError) as exc:
                fault("cost_version_invalid", purchase["id"], reason=str(exc)); invalid = True
        if invalid:
            return None, None
        if not valid:
            return None, None
        valid.sort(key=lambda v: (day(v["recorded_on"]), str(v.get("id"))))
        last_day = day(valid[-1]["recorded_on"])
        last = [v for v in valid if day(v["recorded_on"]) == last_day]
        if len({v.get("amount_cents") for v in last}) > 1:
            fault("ambiguous_cost_version", purchase["id"]); return None, None
        return valid[-1].get("amount_cents"), valid[-1].get("id")

    def create_lot(identity, group, qty, amount, source, version):
        if identity in lots:
            fault("duplicate_lot", identity, group); return None
        lot = {"id": identity, "group_id": group, "quantity_units": qty, "remaining": Fraction(qty), "held": Fraction(0),
            "amount_cents": amount, "source_id": source, "cost_version": version,
            "net_share": Fraction(0), "claims": []}
        lots[identity] = lot; group_lots[group].append(identity)
        return lot

    timeline = []
    for opening in facts.get("openings", []):
        group = opening.get("group_id")
        try:
            qty = units(opening.get("quantity"))
            amount = opening.get("cost_cents")
            if amount is not None:
                integer(amount, nonnegative=True)
            if (not proof(opening.get("evidence")) or not day(opening.get("occurred_on"))
                    or group not in groups or not opening.get("id") or (qty == 0 and amount not in (None, 0))):
                raise ValueError("opening_unproven")
        except ValueError:
            fault("opening_unproven", opening.get("id"), group); continue
        timeline.append({**opening, "kind": "opening", "quantity_units": qty, "amount_cents": amount,
            "occurred_on": day(opening["occurred_on"]), "sequence": -1})
    event_facts = _unique(facts.get("events", []), "event", errors)
    for event in event_facts.values():
        if not proof(event.get("evidence")):
            fault("event_unproven", event["id"], event.get("group_id")); continue
        if event.get("source_conflict"):
            fault("event_source_conflict", event["id"], event.get("group_id")); continue
        if event.get("kind") in {"reservation", "unresolved"}:
            movements.append({**event, "cost_cents": None, "affects_profit": False}); continue
        if not day(event.get("occurred_on")):
            fault("actual_event_date_missing", event["id"], event.get("group_id")); continue
        timeline.append({**event, "occurred_on": day(event["occurred_on"])})
    timeline = [e for e in timeline if e["occurred_on"] <= cutoff]
    # Same-day opposite movements require a real sequence, not ID sorting.
    dates = defaultdict(list)
    for event in timeline:
        if event["kind"] != "opening":
            dates[(event.get("group_id"), event["occurred_on"])].append(event)
    for (group, when), rows in dates.items():
        if len(rows) > 1 and (any(type(e.get("sequence")) is not int for e in rows)
                or len({e["sequence"] for e in rows}) != len(rows)):
            fault("event_order_unconfirmed", digest([group, when]), group,
                  source_id=when, occurred_on=when)
    timeline.sort(key=lambda e: (e["occurred_on"], e.get("sequence") if type(e.get("sequence")) is int else 0, str(e["id"])))

    def add_claim(lot, event, start, end, sign):
        identity = f"claim:{event['id']}:{lot['id']}"
        claim = {"id": identity, "lot_id": lot["id"], "group_id": lot["group_id"],
            "event_id": event["id"], "order_id": event.get("order_id"), "kind": event["kind"],
            "original_issue_id": event.get("reverses_event_id") or event["id"],
            "date": event["occurred_on"], "amount_cents": lot["amount_cents"], "sign": sign,
            "start_numerator": start.numerator, "start_denominator": start.denominator,
            "end_numerator": end.numerator, "end_denominator": end.denominator,
            "source_id": lot["source_id"], "cost_version": lot["cost_version"]}
        claim.update({k: v for k, v in lot.items() if k.startswith("receipt_")})
        try:
            value = interval(lot["amount_cents"], start, end)
            claim["cost_cents"] = None if value is None else sign * value
        except ValueError:
            claim["cost_cents"] = None
            fault("formula_precision_limit", identity, lot["group_id"])
        lot["claims"].append(claim); formulas.append(claim)
        return claim

    for event in timeline:
        group = event.get("group_id")
        if group not in groups:
            fault("group_unconfirmed", event["id"], group); continue
        qty = event.get("quantity_units")
        if type(qty) is not int or qty < 0:
            fault("event_quantity_invalid", event["id"], group); continue
        kind = event["kind"]
        if kind == "opening":
            if group in opened:
                fault("duplicate_opening", event["id"], group); continue
            opened.add(group)
            if qty:
                create_lot("opening:" + event["id"], group, qty, event["amount_cents"], event["id"], digest(event))
            if event["amount_cents"] is None:
                fault("opening_value_unknown", event["id"], group)
            continue
        if group not in opened:
            fault("opening_missing", event["id"], group)
        if kind == "receipt":
            purchase = purchases.get(str(event.get("purchase_id")))
            definition = groups[group]
            if (not purchase or not purchase.get("quantity_units") or purchase.get("material_code") != definition["code"]
                    or (purchase.get("spec") and purchase["spec"] != definition["spec"])
                    or (purchase.get("kind", "part") != definition["kind"])
                    or (definition["kind"] == "product" and purchase.get("sku") != definition.get("sku", definition["spec"]))):
                fault("receipt_purchase_unlinked", event["id"], group); continue
            receipt_quantities[purchase["id"]] += qty
            if receipt_quantities[purchase["id"]] > purchase["quantity_units"]:
                fault("receipt_exceeds_purchase", event["id"], group); continue
            amount, version = price(purchase)
            if amount is None:
                fault("receipt_cost_unknown", event["id"], group)
            ratio_start = Fraction(receipt_quantities[purchase["id"]] - qty, purchase["quantity_units"])
            ratio_end = Fraction(receipt_quantities[purchase["id"]], purchase["quantity_units"])
            try:
                receipt_cost = interval(amount, ratio_start, ratio_end)
            except ValueError:
                receipt_cost = None; fault("formula_precision_limit", event["id"], group)
            lot = create_lot(event["id"], group, qty, receipt_cost, purchase["source_id"], version)
            if lot:
                lot.update(purchase_id=purchase["id"], receipt_amount_cents=amount,
                    receipt_start_numerator=ratio_start.numerator, receipt_start_denominator=ratio_start.denominator,
                    receipt_end_numerator=ratio_end.numerator, receipt_end_denominator=ratio_end.denominator)
            movements.append({**event, "cost_cents": receipt_cost, "affects_profit": False})
            continue
        if group in invalid_groups:
            movements.append({**event, "cost_cents": None, "affects_profit": kind in {"issue", "return"}}); continue
        if kind in {"issue", "defect_out", "receipt_reversal"}:
            if kind == "issue" and not event.get("order_id"):
                fault("issue_order_missing", event["id"], group); continue
            candidates = [lots[key] for key in group_lots[group] if lots[key]["remaining"] > lots[key]["held"]]
            if groups[group]["method"] == "batch_actual" or kind == "receipt_reversal":
                requested_lot = event.get("reverses_event_id") if kind == "receipt_reversal" else event.get("lot_id")
                candidates = [lot for lot in candidates if lot["id"] == requested_lot]
                if len(candidates) != 1:
                    fault("specific_lot_required", event["id"], group); continue
            if kind == "receipt_reversal":
                event["order_id"] = None
            available = sum((lot["remaining"] - lot["held"] for lot in candidates), Fraction(0))
            if qty > available or qty <= 0:
                fault("issue_exceeds_stock", event["id"], group); continue
            pieces = []
            for lot in candidates:
                taken = (lot["remaining"] - lot["held"]) * Fraction(qty, available)
                if kind == "defect_out":
                    lot["held"] += taken
                    pieces.append((lot["id"], taken))
                    continue
                share = taken / lot["quantity_units"]
                start, end = lot["net_share"], lot["net_share"] + share
                lot["remaining"] -= taken; lot["net_share"] += share
                claim = add_claim(lot, event, start, end, 1)
                pieces.append((lot["id"], taken, start, end, claim))
            if kind == "defect_out":
                defects[event["id"]] = (event, pieces)
                movements.append({**event, "cost_cents": None, "affects_profit": False})
                continue
            if kind == "issue":
                issues[event["id"]] = (event, pieces)
        elif kind in {"defect_repair", "scrap", "supplier_return"}:
            original = defects.get(event.get("reverses_event_id"))
            if not original or original[0]["group_id"] != group:
                fault("disposition_original_defect_missing", event["id"], group); continue
            old_event, pieces = original
            if qty <= 0 or defect_resolved[old_event["id"]] + qty > old_event["quantity_units"]:
                fault("disposition_exceeds_defect", event["id"], group); continue
            source = next((r for r in facts.get("supplier_returns", []) if r["id"] == event.get("supplier_return_id")), None)
            if source is None:
                fault("disposition_money_link_required", event["id"], group); continue
            defect_resolved[old_event["id"]] += qty
            for lot_id, taken in pieces:
                lot = lots[lot_id]
                resolved = taken * Fraction(qty, old_event["quantity_units"])
                lot["held"] -= resolved
                if kind != "defect_repair":
                    share = resolved / lot["quantity_units"]
                    start, end = lot["net_share"], lot["net_share"] + share
                    lot["remaining"] -= resolved; lot["net_share"] += share
                    add_claim(lot, event, start, end, 1)
            if kind == "defect_repair":
                movements.append({**event, "cost_cents": None, "affects_profit": False})
                continue
        elif kind == "return":
            original = issues.get(event.get("reverses_event_id"))
            if not original or original[0]["group_id"] != group:
                fault("return_original_issue_missing", event["id"], group); continue
            old_event, pieces = original
            prior = returned[old_event["id"]]
            if qty <= 0 or prior + qty > old_event["quantity_units"]:
                fault("return_exceeds_issue", event["id"], group); continue
            returned[old_event["id"]] += qty
            event["order_id"] = old_event["order_id"]
            for lot_id, taken, start, end, _ in pieces:
                lot = lots[lot_id]
                restored = taken * Fraction(qty, old_event["quantity_units"])
                left = start + (end - start) * Fraction(prior, old_event["quantity_units"])
                right = start + (end - start) * Fraction(prior + qty, old_event["quantity_units"])
                lot["remaining"] += restored; lot["net_share"] -= restored / lot["quantity_units"]
                add_claim(lot, event, left, right, -1)
        else:
            fault("unsupported_event", event["id"], group); continue
        own = [f["cost_cents"] for f in formulas if f["event_id"] == event["id"]]
        movements.append({**event, "cost_cents": sum(own) if all(v is not None for v in own) else None,
            "affects_profit": kind in {"issue", "return", "scrap"}})

    # Keep failed/undated source movements visible. An exception must not make
    # the event disappear from the foundation table used for investigation.
    recorded = {row["id"] for row in movements}
    for event in event_facts.values():
        occurred = day(event.get("occurred_on"))
        if event["id"] not in recorded and (occurred is None or occurred <= cutoff):
            movements.append({**event, "cost_cents": None, "calculation_status": "unconfirmed",
                "affects_profit": event.get("kind") in {"issue", "return", "scrap"}})

    # Repartition the *net* receipt shares in stable issue order. Return spans
    # undo the tail of their original issue, never today's weighted price.
    # Rebasing only cent boundaries prevents return/reissue cycles accumulating
    # a rounding loss; any prior published cent change is shown below as an
    # explicit comparison, not posted a second time as an expense.
    for lot in lots.values():
        owners = {}
        for claim in lot["claims"]:
            owner = claim["original_issue_id"] if claim["kind"] in {"issue", "return"} else claim["event_id"]
            owners.setdefault(owner, []).append(claim)
        prefix = Fraction(0)
        for claims in owners.values():
            positive = next(c for c in claims if c["sign"] == 1)
            original_share = Fraction(positive["end_numerator"], positive["end_denominator"]) - Fraction(positive["start_numerator"], positive["start_denominator"])
            back = Fraction(0)
            for claim in claims:
                share = Fraction(claim["end_numerator"], claim["end_denominator"]) - Fraction(claim["start_numerator"], claim["start_denominator"])
                if claim["sign"] == 1:
                    start, end = prefix, prefix + original_share
                else:
                    end = prefix + original_share - back
                    start = end - share
                    back += share
                claim.update(start_numerator=start.numerator, start_denominator=start.denominator,
                    end_numerator=end.numerator, end_denominator=end.denominator)
                try:
                    value = interval(lot["amount_cents"], start, end)
                    claim["cost_cents"] = None if value is None else claim["sign"] * value
                except ValueError:
                    claim["cost_cents"] = None
                    fault("formula_precision_limit", claim["id"], lot["group_id"])
            prefix += original_share - back
    for movement in movements:
        own = [row["cost_cents"] for row in formulas if row.get("event_id") == movement["id"]]
        if own:
            movement["cost_cents"] = sum(own) if all(v is not None for v in own) else None

    lot_rows = []
    for lot in lots.values():
        costs = [c["cost_cents"] for c in lot["claims"]]
        net = sum(costs) if all(v is not None for v in costs) else None
        value = None if lot["group_id"] in invalid_groups or lot["amount_cents"] is None or net is None else lot["amount_cents"] - net
        if value is not None and value < 0:
            fault("negative_lot_value", lot["id"], lot["group_id"]); value = None
        row = {k: v for k, v in lot.items() if k not in {"remaining", "held", "net_share", "claims"}}
        row.update(remaining_units_numerator=lot["remaining"].numerator, remaining_units_denominator=lot["remaining"].denominator,
            defective_units_numerator=lot["held"].numerator, defective_units_denominator=lot["held"].denominator,
            net_issued_cents=net, remaining_value_cents=value)
        lot_rows.append(row)
        formulas.append({"id": "asset:" + lot["id"], "lot_id": lot["id"], "group_id": lot["group_id"],
            "kind": "asset", "amount_cents": lot["amount_cents"], "sign": 1,
            "start_numerator": 0, "start_denominator": 1, "end_numerator": 1, "end_denominator": 1,
            "cost_cents": value, "source_id": lot["source_id"], "cost_version": lot["cost_version"],
            **{k: v for k, v in lot.items() if k.startswith("receipt_")}})

    positions = []
    for group, definition in groups.items():
        if group not in opened:
            fault("opening_missing", group, group)
        own = [lot for lot in lot_rows if lot["group_id"] == group]
        quantity = sum((Fraction(r["remaining_units_numerator"], r["remaining_units_denominator"]) for r in own), Fraction(0))
        held = sum((Fraction(r["defective_units_numerator"], r["defective_units_denominator"]) for r in own), Fraction(0))
        captured = [p for p in facts.get("source_positions", []) if p.get("group_id") == group]
        source_qty = captured[0].get("physical_units") if len(captured) == 1 else None
        if len(captured) > 1:
            fault("duplicate_position", group, group)
        if source_qty is not None and group in opened and quantity - held != source_qty:
            fault("quantity_reconciliation_difference", group, group, recorded_units=source_qty,
                event_units_numerator=(quantity-held).numerator, event_units_denominator=(quantity-held).denominator)
        source_held = captured[0].get("defective_units") if len(captured) == 1 else None
        if source_held is not None and group in opened and held != source_held:
            fault("defective_quantity_reconciliation_difference", group, group, recorded_units=source_held)
        values = [r["remaining_value_cents"] for r in own]
        value = sum(values) if group in opened and group not in invalid_groups and all(v is not None for v in values) else None
        positions.append({"id": group, "method": definition["method"], "physical_units": source_qty,
            "calculated_units_numerator": (quantity-held).numerator if group in opened else None,
            "calculated_units_denominator": (quantity-held).denominator, "value_cents": value,
            "defective_units_numerator": held.numerator, "defective_units_denominator": held.denominator,
            "policy_version": (facts.get("policy") or {}).get("version"), "as_of": cutoff})
    # Invalid group values must not leave apparently confirmed claim costs.
    for row in formulas:
        if row["group_id"] in invalid_groups:
            row["cost_cents"] = None
    for row in lot_rows:
        if row["group_id"] in invalid_groups:
            row["remaining_value_cents"] = row["net_issued_cents"] = None
    for row in movements:
        if row.get("group_id") in invalid_groups:
            row["cost_cents"] = None
    by_order = defaultdict(list)
    for row in formulas:
        if row.get("order_id") and row["kind"] != "asset":
            by_order[row["order_id"]].append(row)
    order_costs = [{"id": key, "cost_cents": sum(r["cost_cents"] for r in rows)
        if all(r["cost_cents"] is not None for r in rows) else None,
        "claim_ids": [r["id"] for r in rows], "is_additional_expense": False}
        for key, rows in sorted(by_order.items())]

    purchase_allocations = []
    for purchase in purchases.values():
        allocations = sorted([r for r in facts.get("purchase_allocations", []) if str(r.get("purchase_id")) == purchase["id"]], key=lambda r: r["id"])
        total, version = price(purchase)
        if total is None:
            fault("purchase_cost_unknown", purchase["id"])
        qty = purchase.get("quantity_units")
        used = 0
        valid = bool(qty) and all(type(r.get("quantity_units")) is int and r["quantity_units"] > 0
            and r.get("material_code") == purchase.get("material_code") and r.get("order_id") for r in allocations)
        if not valid or sum(r["quantity_units"] for r in allocations) > (qty or 0):
            fault("purchase_allocation_invalid", purchase["id"]); continue
        for allocation in allocations + [{"id": "unallocated:" + purchase["id"], "quantity_units": qty - sum(r["quantity_units"] for r in allocations), "order_id": None}]:
            start, end = Fraction(used, qty), Fraction(used + allocation["quantity_units"], qty)
            try:
                amount = interval(total, start, end)
            except ValueError:
                amount = None; fault("formula_precision_limit", allocation["id"])
            purchase_allocations.append({**allocation, "purchase_id": purchase["id"], "cost_cents": amount,
                "is_consumption": False, "cost_version": version})
            formulas.append({"id": "purchase-allocation:" + allocation["id"],
                "lot_id": "purchase:" + purchase["id"], "group_id": "", "kind": "purchase_assignment",
                "order_id": allocation.get("order_id"), "amount_cents": total, "sign": 1,
                "start_numerator": start.numerator, "start_denominator": start.denominator,
                "end_numerator": end.numerator, "end_denominator": end.denominator,
                "cost_cents": amount, "source_id": purchase["source_id"], "cost_version": version})
            used += allocation["quantity_units"]

    if previous is not None and (not isinstance(previous, dict) or previous.get("schema") != SCHEMA
            or previous.get("result_hash") != digest({k: v for k, v in previous.items() if k != "result_hash"})):
        fault("previous_state_invalid", "previous"); previous = None
    if previous is not None and previous.get("policy_version") != (facts.get("policy") or {}).get("version"):
        fault("policy_version_changed_since_previous", "policy")
    prior = {r["id"]: r for r in (previous or {}).get("formula_rows", [])}
    supplier_dispositions = []
    for movement in movements:
        if movement.get("kind") not in {"scrap", "supplier_return", "defect_repair"}:
            continue
        source = next((r for r in facts.get("supplier_returns", []) if r["id"] == movement.get("supplier_return_id")), {})
        stated = source.get("amount_cents")
        try:
            if stated is None:
                raise ValueError("disposition_amount_unknown")
            integer(stated, nonnegative=True)
        except ValueError:
            stated = None; fault("disposition_amount_unknown", source.get("id", movement["id"]))
        carrying = movement.get("cost_cents")
        kind = movement["kind"]
        if kind == "scrap" and stated is not None and carrying is not None and stated != carrying:
            fault("scrap_loss_differs_from_batch_cost", movement["id"], stated_cents=stated, carrying_cents=carrying)
        loss = (stated if kind == "defect_repair" else carrying if kind == "scrap" else
            None if carrying is None or stated is None else carrying - stated)
        supplier_dispositions.append({"id": movement["id"], "source_id": source.get("id"),
            "source_hash": source.get("source_hash"), "kind": kind, "carrying_cost_cents": carrying,
            "refund_receivable_cents": stated if kind == "supplier_return" else None,
            "expense_cents": loss, "money_status": source.get("status"),
            "alipay_flow_no": source.get("alipay_flow_no"),
            "is_cash_payment": False, "is_additional_expense": False,
            "requires_same_source_component_link": True})
    adjustments, assignment_adjustments = [], []
    for row in formulas:
        old = prior.get(row["id"])
        row["previous_cost_cents"] = old.get("cost_cents") if old else None
        row["cost_adjustment_cents"] = (row["cost_cents"] - old["cost_cents"]
            if old and row["cost_cents"] is not None and old.get("cost_cents") is not None else None)
        if old and (old.get("cost_version") != row.get("cost_version") or old.get("cost_cents") != row.get("cost_cents")):
            destination = assignment_adjustments if row["kind"] == "purchase_assignment" else adjustments
            destination.append({"id": row["id"], "lot_id": row["lot_id"], "order_id": row.get("order_id"),
                "old_version": old.get("cost_version"), "new_version": row.get("cost_version"),
                "previous_cost_cents": row["previous_cost_cents"], "cost_cents": row["cost_cents"],
                "adjustment_cents": row["cost_adjustment_cents"], "is_additional_expense": False})
    current_ids = {row["id"]: row for row in formulas}
    replaced = _replaced_summaries(facts, prior, current_ids)
    for identity, old in prior.items():
        if identity in current_ids:
            continue
        if identity not in replaced:
            fault("previous_cost_item_missing", identity)
        destination = assignment_adjustments if old["kind"] == "purchase_assignment" else adjustments
        destination.append({"id": identity, "lot_id": old["lot_id"], "order_id": old.get("order_id"),
            "old_version": old.get("cost_version"), "new_version": None, "previous_cost_cents": old.get("cost_cents"),
            "cost_cents": None, "adjustment_cents": None,
            **replaced.get(identity, {"reason": "previous_item_missing_not_zero"}),
            "is_additional_expense": False})
    result = {"schema": SCHEMA, "as_of": cutoff, "input_hash": digest(facts),
        "policy_version": (facts.get("policy") or {}).get("version"), "events": movements,
        "lots": lot_rows, "positions": positions, "order_costs": order_costs,
        "purchase_allocations": purchase_allocations, "cost_adjustments": adjustments,
        "purchase_assignment_adjustments": assignment_adjustments,
        "supplier_dispositions": supplier_dispositions,
        "formula_rows": formulas, "exceptions": sorted(errors, key=lambda r: r["id"]),
        "can_confirm": not any(error.get("blocking", True) for error in errors), "legacy_writes": False}
    result["result_hash"] = digest(result)
    return result


def apply_inventory_coverage(normalized, inventory, coverage=None):
    """Merge only an explicitly evidenced, identical component scope.

    A purchase/material/order link alone never proves a whole parts component
    complete. Coverage uses component_hash, [start, quantity], issue_ids and
    evidence describing that scope. Existing final actuals are reconciled, not
    added again. Payment/allocation records retain their identity unchanged.
    The return includes every unclaimed order movement for exception routing.
    """
    facts = copy.deepcopy(normalized)
    errors, applied, used = [], [], set()
    components = _unique(facts.get("components", []), "coverage_component", errors)
    original_hashes = {key: digest(row) for key, row in components.items()}
    inputs = coverage or []
    if isinstance(inputs, dict):
        inputs = inputs.get("cost_coverage", [])
    claims = defaultdict(list)
    for row in inventory.get("formula_rows", []):
        if row.get("kind") in {"issue", "return"}:
            claims[row.get("original_issue_id")].append(row)
    originals = {row["id"]: row for row in inventory.get("events", []) if row.get("kind") == "issue"}
    entries = _unique(inputs, "cost_coverage", errors)
    duplicates = defaultdict(list)
    overlapping_entries = set()
    for identity, entry in entries.items():
        for issue_id in entry.get("issue_ids", []):
            duplicates[issue_id].append(identity)
        for other_id, other in entries.items():
            if other_id == identity or entry.get("component_id") != other.get("component_id"):
                continue
            values = [entry.get("start"), entry.get("quantity"), other.get("start"), other.get("quantity")]
            if all(type(v) is int for v in values):
                start, qty, other_start, other_qty = values
                if start < other_start + other_qty and other_start < start + qty:
                    overlapping_entries.update((identity, other_id))
    for identity, entry in entries.items():
        try:
            if identity in overlapping_entries:
                raise ValueError("coverage_scope_reused")
            component = components.get(entry.get("component_id"))
            if not component or entry.get("component_hash") != original_hashes[component["id"]]:
                raise ValueError("coverage_component_changed")
            if not proof(entry.get("evidence")) or entry.get("complete_scope") is not True:
                raise ValueError("coverage_scope_unproven")
            start, qty = integer(entry.get("start"), nonnegative=True), integer(entry.get("quantity"), nonnegative=True)
            end = integer(start + qty)
            if not qty or end > integer(component.get("quantity"), nonnegative=True):
                raise ValueError("coverage_quantity_invalid")
            issue_ids = entry.get("issue_ids")
            if not isinstance(issue_ids, list) or not issue_ids or len(set(issue_ids)) != len(issue_ids):
                raise ValueError("coverage_issue_identity_invalid")
            selected = []
            for issue_id in issue_ids:
                event = originals.get(issue_id)
                if len(duplicates[issue_id]) != 1:
                    raise ValueError("coverage_issue_reused")
                if not event or not claims.get(issue_id) or event.get("order_id") != component.get("order_id"):
                    raise ValueError("coverage_order_mismatch")
                selected.extend(claims[issue_id])
            if any(r.get("cost_cents") is None for r in selected):
                raise ValueError("coverage_cost_unknown")
            amount = integer(sum(r["cost_cents"] for r in selected), nonnegative=True)
            actual_id = "inventory-coverage:" + identity
            overlap = [a for a in component.get("actuals", [])
                if a.get("start", 0) < end and a.get("start", 0) + a.get("quantity", 0) > start]
            if overlap:
                if (any(a.get("start") != start or a.get("quantity") != qty for a in overlap)
                        or not any(a.get("final") is True for a in overlap)
                        or sum(integer(a.get("amount_cents"), nonnegative=True) for a in overlap) != amount):
                    raise ValueError("coverage_existing_actual_conflict")
                status = "reconciled_existing_actual"
                actual_ids = [a["id"] for a in overlap]
            else:
                status = "replaced_same_scope_estimate"
                actual_ids = [actual_id]
                component.setdefault("actuals", []).append({"id": actual_id, "start": start,
                    "quantity": qty, "amount_cents": amount, "final": True, "evidence": {
                        "source": "unified_inventory", "coverage_id": identity,
                        "issue_ids": issue_ids, "claim_ids": [r["id"] for r in selected],
                        "policy_version": inventory.get("policy_version"),
                        "scope_evidence": copy.deepcopy(entry["evidence"])}})
            used.update(issue_ids)
            applied.append({"id": identity, "component_id": component["id"],
                "actual_ids": actual_ids, "issue_ids": issue_ids, "claim_ids": [r["id"] for r in selected],
                "start": start, "quantity": qty, "cost_cents": amount, "status": status,
                "is_additional_expense": False})
        except (ValueError, TypeError, KeyError) as exc:
            errors.append(_error(str(exc), identity, component_id=entry.get("component_id")))
    for issue_id, rows in claims.items():
        if issue_id not in used:
            errors.append(_error("cost_component_scope_unconfirmed", issue_id,
                order_id=rows[0].get("order_id"), claim_ids=[r["id"] for r in rows]))
    # Preserve list order and all non-component datasets, including payments.
    facts["components"] = [components.get(str(row.get("id")), row) for row in facts.get("components", [])]
    return {"normalized": facts, "coverage": applied, "exceptions": errors,
        "legacy_writes": False}


TEXT_FIELDS = ("内容/订单", "记录编号", "批次", "月份", "订单编号", "组件编号", "分类", "详情",
    "原标识", "库存组", "采购批次", "业务类型", "来源版本")
NUMBER_FIELDS = ("采购总成本分", "收货起点分子", "收货起点分母", "收货终点分子", "收货终点分母",
    "起点分子", "起点分母", "终点分子", "终点分母", "方向", "金额已知", "原成本分", "原金额已知")
KNOWN_FLAGS = {TABLE: {"核算成本分": "金额已知", "成本调整分": "调整已知"}}


def install_inventory_formulas(calc):
    """Caller owns remote writing/locking. This function installs only our table."""
    from app.services.unified_finance_feishu import field, rounding_expression
    for spec in [field(n) for n in TEXT_FIELDS] + [field(n, 2, formatter="0") for n in NUMBER_FIELDS]:
        calc.ensure_input_field(TABLE, spec)
    r = lambda name: calc.ref(TABLE, name)
    receipt_start = rounding_expression(r("采购总成本分") + "*" + r("收货起点分子"), r("收货起点分母"))
    receipt_end = rounding_expression(r("采购总成本分") + "*" + r("收货终点分子"), r("收货终点分母"))
    basis = calc.formula(TABLE, "批次成本分", f"{receipt_end}-{receipt_start}")
    start = rounding_expression(basis + "*" + r("起点分子"), r("起点分母"))
    end = rounding_expression(basis + "*" + r("终点分子"), r("终点分母"))
    base = calc.formula(TABLE, "基础成本分", f'IF({r("金额已知")}=1,{r("方向")}*({end}-{start}),0)')
    issued = calc.filtered(TABLE, "基础成本分", TABLE, [("批次", "批次"), ("采购批次", "采购批次")],
        extra=[f'{calc.ref(TABLE,"业务类型",True)}!="asset"'])
    current = calc.formula(TABLE, "核算成本分", f'IF({r("业务类型")}="asset",{base}-{issued},{base})')
    known = calc.formula(TABLE, "调整已知", f'IF(AND({r("金额已知")}=1,{r("原金额已知")}=1),1,0)')
    calc.formula(TABLE, "成本调整分", f'IF({known}=1,{current}-{r("原成本分")},0)')
    return {TABLE: ["批次成本分", "基础成本分", "核算成本分", "调整已知", "成本调整分"]}


def build_inventory_rows(calc, result, snapshot=None):
    """Return original allocation operands plus expected outputs, never cost copies."""
    if result.get("schema") == SCHEMA:
        inventory = result
    elif "inventory" in result:
        inventory = result["inventory"]
        if not isinstance(inventory, dict) or inventory.get("schema") != SCHEMA:
            raise ValueError("inventory_result_contract_invalid")
    else:
        inventory = {}
    rows, expected = [], {}
    for item in inventory.get("formula_rows", []):
        row = {"记录编号": f"{calc.batch}:{item['id']}", "批次": str(calc.batch), "原标识": item["id"],
            "内容/订单": str(item.get("order_id") or item["lot_id"]), "订单编号": str(item.get("order_id") or ""),
            "库存组": item["group_id"], "采购批次": item["lot_id"], "业务类型": item["kind"],
            "来源版本": str(item.get("cost_version") or ""), "月份": str(item.get("date") or "")[:7],
            "采购总成本分": item.get("receipt_amount_cents", item.get("amount_cents")) or 0, "方向": item["sign"],
            "收货起点分子": item.get("receipt_start_numerator", 0),
            "收货起点分母": item.get("receipt_start_denominator", 1),
            "收货终点分子": item.get("receipt_end_numerator", 1),
            "收货终点分母": item.get("receipt_end_denominator", 1),
            "起点分子": item["start_numerator"], "起点分母": item["start_denominator"],
            "终点分子": item["end_numerator"], "终点分母": item["end_denominator"],
            "金额已知": int(item.get("cost_cents") is not None),
            "原成本分": item.get("previous_cost_cents") or 0,
            "原金额已知": int(item.get("previous_cost_cents") is not None)}
        for field_name in NUMBER_FIELDS:
            try:
                integer(row[field_name])
            except ValueError:
                if row["金额已知"]:
                    raise ValueError("confirmed_inventory_formula_precision_invalid") from None
                row[field_name] = 1 if "分母" in field_name else 0
                row["详情"] = "精确分位超出公式支持范围，金额未知；原分位保留在不可变计算结果。"
        rows.append(row)
        expected[row["记录编号"]] = {"核算成本分": item.get("cost_cents"),
            "金额已知": row["金额已知"], "调整已知": int(item.get("cost_adjustment_cents") is not None),
            "成本调整分": item.get("cost_adjustment_cents")}
    calc._unified_inventory_expected = {TABLE: expected}
    foundation = [{"记录编号": f"{calc.batch}:inventory-event:{r['id']}", "批次": str(calc.batch),
        "内容/订单": str(r.get("order_id") or r["id"]), "月份": str(r.get("occurred_on") or "")[:7],
        "详情": json.dumps(r, ensure_ascii=False, sort_keys=True)} for r in inventory.get("events", [])]
    return {TABLE: rows, "foundation_20": foundation}


def expected_inventory_values(calc, result=None):
    if not hasattr(calc, "_unified_inventory_expected"):
        raise ValueError("inventory_inputs_must_be_built_before_verification")
    return copy.deepcopy(calc._unified_inventory_expected)

"""Compile logical formulas against a frozen set of physical source tables.

References remain symbolic until their destination shard is known. In FILTER,
CurrentValue belongs to the source shard, while ordinary row references belong
to the destination shard. No remote calls, routing or publication occurs here.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from app.services.unified_finance_cost_tables import TABLES as COST_TABLES


# The complete currently implemented formula dependency closure. Pure result
# projections do not participate and must not trigger new formula generations.
FORMULA_LOGICAL_TABLES = frozenset({
    'foundation_04', 'foundation_06', 'foundation_12', 'foundation_13',
    'foundation_14', 'foundation_19', 'foundation_21', 'foundation_25',
    *(f'calculation_{number:02d}' for number in range(1, 19)),
    *COST_TABLES,
})


def normalized_parts(parts):
    if not isinstance(parts, dict) or not parts:
        raise ValueError('formula_topology_parts_required')
    output = {}
    claimed = set()
    for logical, physical in sorted(parts.items()):
        if (not isinstance(logical, str) or not logical or ':' in logical
                or not isinstance(physical, (list, tuple)) or not physical
                or any(not isinstance(key, str) or not key or ':' in key for key in physical)
                or len(set(physical)) != len(physical) or claimed.intersection(physical)):
            raise ValueError('invalid_formula_topology_parts')
        output[logical] = tuple(physical)
        claimed.update(physical)
    return output


def topology_generation(parts):
    """Stable for the same ordered physical ownership; grows on new shards."""
    canonical = normalized_parts(parts)
    # Receipt clearing and supplier shares have new dependencies even when
    # the shard count stays fixed. Preserve previously sealed formula columns.
    value = 'reconcile-20261213-v4:' + json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return 'g' + hashlib.sha256(value.encode('utf-8')).hexdigest()[:12]


@dataclass(frozen=True)
class FormulaBudget:
    # Engineering budgets, NOT claims about Feishu's product limits. The caller
    # may supply lower account-specific verified limits. Count real fields too.
    max_fields_per_table: int = 100
    max_expression_chars: int = 8000
    max_expression_utf8_bytes: int = 24000

    def __post_init__(self):
        if any(type(value) is not int or value <= 0 for value in (
                self.max_fields_per_table, self.max_expression_chars, self.max_expression_utf8_bytes)):
            raise ValueError('invalid_formula_budget')

    def field(self, physical, fields, name):
        if len(fields) + int(name not in fields) > self.max_fields_per_table:
            raise ValueError('formula_field_budget_exceeded:' + physical)

    def expression(self, physical, name, expression):
        if (len(expression) > self.max_expression_chars
                or len(expression.encode('utf-8')) > self.max_expression_utf8_bytes):
            raise ValueError('formula_expression_budget_exceeded:' + physical + ':' + name)


class FormulaTopology:
    _pattern = re.compile(r'__UF_EXPR_(\d+)__')

    def __init__(self, parts, generation=None, *, budget=None):
        self.parts = normalized_parts(parts)
        expected = topology_generation(self.parts)
        if generation is not None and generation != expected:
            raise ValueError('formula_generation_topology_mismatch')
        self.generation = expected
        self.budget = budget or FormulaBudget()
        self._nodes = {}

    def physical_keys(self, logical):
        return self.parts.get(logical, (logical,))

    def field_name(self, logical_name):
        return logical_name + '__' + self.generation

    def _token(self, value):
        identity = len(self._nodes)
        self._nodes[identity] = value
        return '__UF_EXPR_' + str(identity) + '__'

    def ref(self, logical, field, current=False):
        return self._token(('ref', logical, field, current))

    def filtered(self, source, column, dest, matches, *, extra=None, function='SUM'):
        if function not in ('SUM', 'COUNTA') or not matches:
            raise ValueError('unsupported_sharded_formula_reducer')
        return self._token(('filtered', source, column, dest, tuple(tuple(p) for p in matches),
                            tuple(extra or ()), function))

    def compile(self, expression, destination, physical_destination, *, table_id, field_id):
        if physical_destination not in self.physical_keys(destination):
            raise ValueError('formula_destination_not_in_topology')

        def regular_ref(logical, column):
            if logical != destination:
                raise ValueError('unfiltered_cross_table_reference:' + logical)
            return f'bitable::$table[{table_id(physical_destination)}].$field[{field_id(logical, physical_destination, column)}]'

        def expand(value, source_context=None, depth=0):
            if depth > 32:
                raise ValueError('formula_symbol_depth_exceeded')
            def render(match):
                node = self._nodes.get(int(match.group(1)))
                if node is None:
                    raise ValueError('unknown_formula_symbol')
                if node[0] == 'ref':
                    _, logical, column, current = node
                    if current:
                        if source_context is None or logical != source_context[0]:
                            raise ValueError('formula_current_value_source_mismatch')
                        return f'CurrentValue.$field[{field_id(logical, source_context[1], column)}]'
                    return regular_ref(logical, column)
                _, source, column, dest, matches, extras, function = node
                if dest != destination:
                    raise ValueError('formula_filter_destination_mismatch')
                terms = []
                for physical_source in self.physical_keys(source):
                    conditions = [
                        f'CurrentValue.$field[{field_id(source, physical_source, left)}]={regular_ref(dest, right)}'
                        for left, right in matches]
                    conditions.extend(expand(item, (source, physical_source), depth + 1) for item in extras)
                    condition = conditions[0] if len(conditions) == 1 else 'AND(' + ','.join(conditions) + ')'
                    terms.append(f'{function}(bitable::$table[{table_id(physical_source)}].FILTER({condition}).$field[{field_id(source, physical_source, column)}])')
                # COUNTA is performed per shard, then numeric counts are added.
                return terms[0] if len(terms) == 1 else 'SUM(' + ','.join(terms) + ')'
            return self._pattern.sub(render, value)

        compiled = expand(expression)
        if '__UF_EXPR_' in compiled:
            raise ValueError('unresolved_formula_symbol')
        return compiled

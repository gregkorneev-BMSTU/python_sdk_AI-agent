"""Small structured-query evaluator for fixture graphs."""

from decimal import Decimal, DecimalException, InvalidOperation
import math
import operator
from statistics import mean

from .state import bad_request, canonical_json, field_value, nonnegative_int, string_list, typed_literal

COMPARISONS = {
    "eq": operator.eq, "neq": operator.ne, "gt": operator.gt,
    "gte": operator.ge, "lt": operator.lt, "lte": operator.le,
    "startsWith": lambda left, right: isinstance(left, str) and left.startswith(right),
    "contains": operator.contains,
    "in": lambda left, right: operator.contains(right, left),
}
DIRECTIONS = ("outbound", "inbound", "children", "parents", "keysWithMember")
AGGREGATES = ("count", "sum", "min", "max", "avg")


def _clauses(payload, name):
    values = field_value(payload, name, list, default=[])
    if any(not isinstance(value, dict) for value in values):
        raise bad_request(f"{name} must contain objects")
    return values


def _literal(state, element_id, field):
    element = state.elements[element_id]
    if field == "$id":
        return {"dataType": "gepRef", "value": element_id}
    if field == "$type":
        return {"dataType": "string", "value": element["type"]}
    if field == "$parentId":
        for link in state.links_for(element_id):
            if link["kind"] == "Contains" and link["active"] and link["toId"] == element_id:
                return {"dataType": "gepRef", "value": link["fromId"]}
    return element["attributes"].get(field, {})


def _literal_value(literal):
    value = literal.get("value")
    if literal.get("dataType") == "decimal" and isinstance(value, (str, int, float)):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return value
        if number.is_finite():
            return number
    return value


def _matches(state, element_id, filters):
    for field, compare, right in filters:
        literal = _literal(state, element_id, field)
        if not literal:
            return False
        try:
            if not compare(_literal_value(literal), right):
                return False
        except (TypeError, ValueError, InvalidOperation):
            return False
    return True


def _neighbors(state, element_id, direction, link_kind):
    if direction == "keysWithMember":
        yield from (key.id for key in state.keys.values() if state.key_contains(key, element_id))
        return
    if direction in ("children", "parents"):
        link_kind = "Contains"
    outbound = direction in ("outbound", "children")
    origin, destination = ("fromId", "toId") if outbound else ("toId", "fromId")
    for link in state.links_for(element_id):
        if link["active"] and link["kind"] == link_kind and link[origin] == element_id:
            yield link[destination]


def _traverse(state, starting_ids, step):
    direction = field_value(step, "direction", str, required=True)
    if direction not in DIRECTIONS:
        raise bad_request(f"Unknown traversal direction: {direction}")
    link_kind = field_value(step, "linkKind", str, required=True)
    target_type = field_value(step, "targetType", str)
    depth = nonnegative_int(step, "maxDepth", default=1)
    visited = set(starting_ids)
    frontier = starting_ids
    result = {}
    for _ in range(depth):
        neighbors = dict.fromkeys(
            child
            for element_id in frontier
            for child in _neighbors(state, element_id, direction, link_kind)
        )
        result.update(
            (element_id, None) for element_id in neighbors
            if target_type is None or state.elements[element_id]["type"] == target_type
        )
        frontier = [element_id for element_id in neighbors if element_id not in visited]
        if not frontier:
            break
        visited.update(frontier)
    return list(result)


def _filter_values(payload):
    filters = []
    for clause in _clauses(payload, "filters"):
        field = field_value(clause, "field", str, required=True)
        comparison = field_value(clause, "operator", str, required=True)
        if comparison not in COMPARISONS:
            raise bad_request(f"Unknown filter operator: {comparison}")
        right = _literal_value(typed_literal(clause.get("value")))
        filters.append((field, COMPARISONS[comparison], right))
    return filters


def _sort(rows, ordering, get_value):
    def key(value):
        if type(value) in (int, float, Decimal):
            return ("number", value)
        if isinstance(value, (str, bool)):
            return (type(value).__name__, value)
        return ("json", canonical_json(value))

    for field, descending in reversed(ordering):
        present = []
        absent = []
        for row in rows:
            value = get_value(row, field)
            if value is None:
                absent.append(row)
            else:
                present.append((row, value))
        present.sort(key=lambda pair: key(pair[1]), reverse=descending)
        rows[:] = [row for row, _ in present] + absent


def _aggregate(function, values):
    if function == "count":
        return len(values)
    numbers = [value for value in values if type(value) in (int, float, Decimal)]
    if not numbers:
        return None
    try:
        if any(isinstance(value, Decimal) for value in numbers):
            numbers = [Decimal(str(value)) for value in numbers]
        if function == "min":
            result = min(numbers)
        elif function == "max":
            result = max(numbers)
        elif function == "avg":
            if isinstance(numbers[0], Decimal):
                result = sum(numbers) / len(numbers)
            else:
                result = float(mean(numbers))
        else:
            result = sum(numbers)
    except (DecimalException, OverflowError) as exc:
        raise bad_request(f"Aggregate {function} cannot produce a finite result") from exc
    if ((isinstance(result, Decimal) and not result.is_finite())
            or (isinstance(result, float) and not math.isfinite(result))):
        raise bad_request(f"Aggregate {function} cannot produce a finite result")
    return result


def _row_value(value):
    return str(value) if isinstance(value, Decimal) else value


def _group_rows(state, element_ids, group_by, aggregates):
    groups = {}
    if not group_by:
        groups[()] = ({}, element_ids)
    else:
        for element_id in element_ids:
            literals = {name: _literal(state, element_id, name) for name in group_by}
            columns = {name: _literal_value(literal) for name, literal in literals.items()}
            signature = tuple(
                (literal.get("dataType"), canonical_json(_row_value(columns[name])))
                for name, literal in literals.items()
            )
            groups.setdefault(signature, (columns, []))[1].append(element_id)

    rows = []
    for columns, members in groups.values():
        for function, field, alias in aggregates:
            values = members
            if field is not None:
                values = [_literal_value(_literal(state, element_id, field)) for element_id in members]
            columns[alias] = _aggregate(function, [value for value in values if value is not None])
        rows.append(columns)
    return rows


def execute_query(state, payload):
    """Filter first, traverse, then project or group, sort and page."""
    stereotype = field_value(payload, "elementType", str)
    filters = _filter_values(payload)
    element_ids = [
        element_id for element_id, element in state.elements.items()
        if (stereotype is None or element["type"] == stereotype) and _matches(state, element_id, filters)
    ]
    for step in _clauses(payload, "traversals"):
        element_ids = _traverse(state, element_ids, step)

    ordering = [
        (field_value(clause, "field", str, required=True), field_value(clause, "descending", bool, default=False))
        for clause in _clauses(payload, "orderBy")
    ]
    group_by = string_list(payload, "groupByFields")
    select = string_list(payload, "selectFields")
    aggregates = []
    for clause in _clauses(payload, "aggregates"):
        function = field_value(clause, "function", str, required=True)
        if function not in AGGREGATES:
            raise bad_request(f"Unknown aggregate function: {function}")
        field = field_value(clause, "field", str, required=function != "count")
        aggregates.append((function, field, field_value(clause, "alias", str, required=True)))

    start = nonnegative_int(payload, "skip", default=0)
    end = start + nonnegative_int(payload, "take", default=100)
    result = {"revision": state.revision}
    if group_by or aggregates:
        rows = _group_rows(state, element_ids, group_by, aggregates)
        _sort(rows, ordering, lambda row, key: row.get(key))
        result.update(
            totalCount=len(rows),
            rows=[{key: _row_value(value) for key, value in row.items()} for row in rows[start:end]],
        )
        return result

    _sort(element_ids, ordering, lambda element_id, key: _literal_value(_literal(state, element_id, key)))
    result["totalCount"] = len(element_ids)
    if select:
        rows, column_types = [], {}
        for element_id in element_ids[start:end]:
            literals = {key: _literal(state, element_id, key) for key in select}
            rows.append({key: literal.get("value") for key, literal in literals.items()})
            for key, literal in literals.items():
                if literal:
                    column_types.setdefault(key, literal["dataType"])
        result.update(rows=rows, columnTypes=column_types)
    else:
        result["elements"] = [state.element(element_id) for element_id in element_ids[start:end]]
    return result

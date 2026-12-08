"""HTTP examples for each OpenAPI operation, independent of the Mock server."""

from dataclasses import dataclass, field
from typing import Optional

from metagraph_sdk import AxisValuePair, MemoryKind, MemoryScope, ProposalOperation, TypedLiteral

from contract_fixture import MAX_REVISION


ELEMENT_ID = "Atom#1024"
ELEMENT_SEGMENT = "Atom%231024"
CHILD_ID = "Atom#1025"
TIMESTAMP = "2026-01-02T03:04:05Z"
TEXT = "Готово"
SCOPE = MemoryScope("planner", "operator", "night", "task")
MINIMAL_SCOPE = MemoryScope("planner")
PROPOSAL_ID = "proposal/9#review"
PROPOSAL_SEGMENT = "proposal%2F9%23review"

_LITERAL = {"dataType": "string", "value": TEXT}
_PAIR = {"axis": "Axis:Status", "value": _LITERAL}
_PAIR_ARG = AxisValuePair("Axis:Status", TypedLiteral("string", TEXT))
_LINK = {
    "kind": "PortConnection", "fromId": ELEMENT_ID, "toId": CHILD_ID,
    "revision": MAX_REVISION, "active": False, "sourcePort": "out", "targetPort": "in",
}
_ELEMENT = {
    "id": ELEMENT_ID, "kind": "Atom", "type": "Task", "revision": MAX_REVISION,
    "attributes": {"status": _LITERAL}, "children": [CHILD_ID], "links": [_LINK],
}
_MUTATION = {"id": ELEMENT_ID, "revision": MAX_REVISION}
_SCOPE = {"agentId": "planner", "userId": "operator", "sessionId": "night", "taskId": "task"}
MEMORY_ITEM = {
    "id": ELEMENT_ID, "keyId": "Key#1030", "scope": _SCOPE, "memoryKind": "Working",
    "content": TEXT, "revision": MAX_REVISION, "createdAtUtc": TIMESTAMP, "tags": ["test"],
    "source": "fixture", "author": "planner",
}
_PROPOSAL_OPERATION = {
    "operationType": "UpdateElement", "targetId": ELEMENT_ID,
    "payload": {"setAttributes": {"status": _LITERAL}},
}
_PROPOSAL_ARGUMENT = ProposalOperation("UpdateElement", ELEMENT_ID, {"setAttributes": {"status": _LITERAL}})
_PROPOSAL = {
    "proposalId": PROPOSAL_ID, "status": "Pending", "baseRevision": 0,
    "agentId": "planner", "reason": TEXT, "operations": [_PROPOSAL_OPERATION],
}
_FILTER = {"field": "status", "operator": "eq", "value": _LITERAL}
_TRAVERSAL = {"direction": "outbound", "linkKind": "Edge", "targetType": "Task", "maxDepth": 2}
_AGGREGATE = {"function": "count", "field": "$id", "alias": "tasks"}
_ORDER = {"field": "status", "descending": False}


@dataclass(frozen=True)
class Call:
    args: tuple = ()
    kwargs: dict = field(default_factory=dict)
    segments: dict = field(default_factory=dict)
    query: dict = field(default_factory=dict)
    body: Optional[dict] = None


@dataclass(frozen=True)
class Example:
    method: str
    response: object
    full: Call = field(default_factory=Call)
    minimal: Optional[Call] = None


EXAMPLES = {
    "getHealth": Example(
        "get_health",
        {"status": "Healthy", "headRevision": 0, "engine": "Fixture", "vendor": {"newField": True}},
    ),
    "getHeadRevision": Example(
        "get_head_revision",
        {"revision": MAX_REVISION, "committedAtUtc": TIMESTAMP, "author": "fixture", "comment": TEXT},
    ),
    "createElement": Example(
        "create_element", _MUTATION,
        Call(
            ("Task",), {
                "attributes": {"status": TypedLiteral("string", TEXT)},
                "children": [CHILD_ID], "author": "fixture", "comment": TEXT,
            },
            body={
                "type": "Task", "attributes": {"status": _LITERAL}, "children": [CHILD_ID],
                "author": "fixture", "comment": TEXT,
            },
        ),
        Call(("Task",), body={"type": "Task"}),
    ),
    "getElementById": Example(
        "get_element", _ELEMENT,
        Call(
            (ELEMENT_ID,), {"revision": MAX_REVISION, "include_children": False, "include_links": True},
            segments={"id": ELEMENT_SEGMENT},
            query={"revision": [str(MAX_REVISION)], "includeChildren": ["false"], "includeLinks": ["true"]},
        ),
        Call((MAX_REVISION,), segments={"id": str(MAX_REVISION)}),
    ),
    "updateElement": Example(
        "update_element", _MUTATION,
        Call(
            (ELEMENT_ID,), {
                "set_attributes": {"status": _LITERAL}, "remove_attributes": ["obsolete"],
                "add_children": [CHILD_ID], "remove_children": ["Atom#1026"],
                "author": "fixture", "comment": TEXT,
            }, segments={"id": ELEMENT_SEGMENT},
            body={
                "setAttributes": {"status": _LITERAL}, "removeAttributes": ["obsolete"],
                "addChildren": [CHILD_ID], "removeChildren": ["Atom#1026"],
                "author": "fixture", "comment": TEXT,
            },
        ),
        Call((ELEMENT_ID,), segments={"id": ELEMENT_SEGMENT}, body={}),
    ),
    "getSubgraph": Example(
        "get_subgraph",
        {"rootId": ELEMENT_ID, "revision": MAX_REVISION, "elements": [_ELEMENT], "links": [_LINK]},
        Call(
            (ELEMENT_ID,),
            {"revision": MAX_REVISION, "max_depth": 10, "follow_containment": False, "follow_edges": False},
            segments={"id": ELEMENT_SEGMENT},
            query={
                "revision": [str(MAX_REVISION)], "maxDepth": ["10"],
                "followContainment": ["false"], "followEdges": ["false"],
            },
        ),
        Call((ELEMENT_ID,), segments={"id": ELEMENT_SEGMENT}),
    ),
    "internMultidimensionalKey": Example(
        "intern_key", {"keyId": "Key#1030", "pairIds": ["Pair#1031"], "revision": MAX_REVISION},
        Call(([_PAIR_ARG],), {"attach_values": [ELEMENT_ID]}, body={"pairs": [_PAIR], "attachValues": [ELEMENT_ID]}),
        Call(([_PAIR],), body={"pairs": [_PAIR]}),
    ),
    "queryMultidimensionalSlice": Example(
        "query_slice", {"revision": MAX_REVISION, "matches": [{"keyId": "Key#1030", "pairs": [_PAIR], "values": [ELEMENT_ID]}]},
        Call(
            kwargs={"must_contain_pairs": [_PAIR], "contains_gep_id": ELEMENT_ID, "revision": MAX_REVISION},
            body={"mustContainPairs": [_PAIR], "containsGepId": ELEMENT_ID, "revision": MAX_REVISION},
        ),
        Call(body={}),
    ),
    "mutateLink": Example(
        "mutate_link", _MUTATION,
        Call(
            ("PortConnection", ELEMENT_ID, CHILD_ID),
            {"active": False, "source_port": "out", "target_port": "in", "author": "fixture"},
            body={
                "kind": "PortConnection", "fromId": ELEMENT_ID, "toId": CHILD_ID, "active": False,
                "sourcePort": "out", "targetPort": "in", "author": "fixture",
            },
        ),
        Call(
            ("PortConnection", ELEMENT_ID, CHILD_ID), {"active": True},
            body={"kind": "PortConnection", "fromId": ELEMENT_ID, "toId": CHILD_ID, "active": True},
        ),
    ),
    "executeStructuredQuery": Example(
        "execute_structured_query",
        {
            "revision": MAX_REVISION, "totalCount": 1, "elements": [_ELEMENT],
            "rows": [{"status": TEXT, "tasks": 1}], "columnTypes": {"status": "string", "tasks": "int64"},
        },
        Call(
            kwargs={
                "element_type": "Task", "filters": [_FILTER], "traversals": [_TRAVERSAL],
                "select_fields": ["status"], "group_by_fields": ["status"], "aggregates": [_AGGREGATE],
                "order_by": [_ORDER], "skip": 0, "take": 1, "revision": MAX_REVISION,
            },
            body={
                "elementType": "Task", "filters": [_FILTER], "traversals": [_TRAVERSAL],
                "selectFields": ["status"], "groupByFields": ["status"], "aggregates": [_AGGREGATE],
                "orderBy": [_ORDER], "skip": 0, "take": 1, "revision": MAX_REVISION,
            },
        ),
        Call(body={}),
    ),
    "getElementHistory": Example(
        "get_element_history",
        {
            "elementId": ELEMENT_ID,
            "events": [{
                "revision": MAX_REVISION, "timestampUtc": TIMESTAMP, "changeType": "AttributeChanged",
                "details": {"before": "Open", "after": TEXT}, "author": "fixture",
            }],
        },
        Call(
            (ELEMENT_ID,), {"from_revision": 0, "to_revision": MAX_REVISION},
            segments={"id": ELEMENT_SEGMENT}, query={"fromRevision": ["0"], "toRevision": [str(MAX_REVISION)]},
        ),
        Call((ELEMENT_ID,), segments={"id": ELEMENT_SEGMENT}),
    ),
    "putMemoryItem": Example(
        "put_memory", MEMORY_ITEM,
        Call(
            (SCOPE, MemoryKind.WORKING, TEXT), {
                "key": "status", "structured_fact": {"status": TypedLiteral("string", TEXT)},
                "tags": ["test"], "source": "fixture", "author": "planner",
            },
            body={
                "scope": _SCOPE, "memoryKind": "Working", "content": TEXT, "key": "status",
                "structuredFact": {"status": _LITERAL}, "tags": ["test"],
                "source": "fixture", "author": "planner",
            },
        ),
        Call(
            (MINIMAL_SCOPE, "Working", ""),
            body={"scope": {"agentId": "planner"}, "memoryKind": "Working", "content": ""},
        ),
    ),
    "searchMemoryItems": Example(
        "search_memory", [MEMORY_ITEM],
        Call(
            (SCOPE,), {
                "memory_kind": "Working", "query_text": TEXT, "tags": ["test"],
                "limit": 1, "revision": MAX_REVISION,
            }, body={
                "scope": _SCOPE, "memoryKind": "Working", "queryText": TEXT, "tags": ["test"],
                "limit": 1, "revision": MAX_REVISION,
            },
        ),
        Call((MINIMAL_SCOPE,), body={"scope": {"agentId": "planner"}}),
    ),
    "createProposal": Example(
        "create_proposal", _PROPOSAL,
        Call(
            ("planner", 0, TEXT, [_PROPOSAL_ARGUMENT]), {"session_id": "night"},
            body={"agentId": "planner", "baseRevision": 0, "reason": TEXT, "operations": [_PROPOSAL_OPERATION], "sessionId": "night"},
        ),
        Call(
            ("planner", 0, TEXT, [{"operationType": "CreateElement"}]),
            body={"agentId": "planner", "baseRevision": 0, "reason": TEXT, "operations": [{"operationType": "CreateElement"}]},
        ),
    ),
    "decideProposal": Example(
        "decide_proposal", dict(_PROPOSAL, status="Approved", committedRevision=MAX_REVISION),
        Call(
            (PROPOSAL_ID,), {"approve": True, "reviewer": "manager", "comment": TEXT},
            segments={"proposalId": PROPOSAL_SEGMENT}, body={"approve": True, "reviewer": "manager", "comment": TEXT},
        ),
        Call(
            (PROPOSAL_ID,), {"approve": False, "reviewer": "manager"},
            segments={"proposalId": PROPOSAL_SEGMENT}, body={"approve": False, "reviewer": "manager"},
        ),
    ),
    "getEventsSinceRevision": Example(
        "get_events",
        [{
            "eventId": "event-001", "revision": MAX_REVISION, "eventType": "ElementCreated",
            "timestampUtc": TIMESTAMP, "subjectId": ELEMENT_ID, "payload": {"id": ELEMENT_ID},
        }],
        Call(
            (MAX_REVISION,), {"event_types": ["ElementCreated", "LinkChanged"]},
            query={"sinceRevision": [str(MAX_REVISION)], "eventTypes": ["ElementCreated", "LinkChanged"]},
        ),
        Call((0,), query={"sinceRevision": ["0"]}),
    ),
}

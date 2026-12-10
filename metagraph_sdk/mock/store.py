"""In-memory fixture store with revision snapshots and atomic proposals."""

from copy import deepcopy
from dataclasses import dataclass, field
from functools import wraps
from http import HTTPStatus
from threading import RLock

from .persistence import SQLiteState
from .query import execute_query
from .state import (
    MockError,
    Snapshot,
    bad_request,
    canonical_json,
    field_value,
    nonnegative_int,
    not_found,
    revision_field,
    string_list,
    typed_fields,
    typed_pairs,
    utc_now,
)

SCOPE_FIELDS = ("agentId", "userId", "sessionId", "taskId")
MEMORY_KINDS = ("Working", "Episodic", "Semantic")
PROPOSAL_OPERATIONS = ("CreateElement", "UpdateElement", "MutateLink", "InternKey")


@dataclass
class Transaction:
    state: Snapshot
    timestamp: str
    author: str
    events: list = field(default_factory=list)

    def history(self, entity_id, change, details):
        self.state.history.setdefault(entity_id, []).append({
            "revision": self.state.revision,
            "timestampUtc": self.timestamp,
            "author": self.author,
            "changeType": change,
            "details": details,
        })

    def event(self, event_type, entity_id, payload):
        self.events.append((event_type, entity_id, payload))


def _mutation(operation):
    @wraps(operation)
    def mutate(self, *args, **kwargs):
        if self.storage is None:
            return operation(self, *args, **kwargs)
        with self.lock, self.storage.mutation(self):
            return operation(self, *args, **kwargs)

    return mutate


class MockStore:
    def __init__(self, *, state_path=None, seed=False):
        self.lock = RLock()
        self.snapshots = [Snapshot()]
        self.head = {"revision": 0, "committedAtUtc": utc_now()}
        self.proposals = {}
        self.events = []
        self.storage = None
        if state_path is not None:
            self.storage = SQLiteState(state_path, self, seed)
        elif seed:
            self.seed()

    def snapshot(self, revision=None):
        if revision is None:
            return self.snapshots[-1]
        if revision < 0 or revision >= len(self.snapshots):
            raise bad_request(f"Unknown revision: {revision}")
        return self.snapshots[revision]

    def _transaction(self, payload):
        state = deepcopy(self.snapshot())
        state.revision += 1
        author = field_value(payload, "author", str, default="mock")
        return Transaction(state, utc_now(), author)

    def _emit(self, revision, timestamp, event_type, subject_id, payload):
        self.events.append({
            "eventId": f"event-{len(self.events) + 1}",
            "revision": revision,
            "eventType": event_type,
            "timestampUtc": timestamp,
            "subjectId": subject_id,
            "payload": payload,
        })

    def _commit(self, tx, comment=None):
        revision = tx.state.revision
        self.snapshots.append(tx.state)
        self.head = {"revision": revision, "committedAtUtc": tx.timestamp, "author": tx.author}
        if comment is not None:
            self.head["comment"] = comment
        for event_type, subject_id, payload in tx.events:
            self._emit(revision, tx.timestamp, event_type, subject_id, payload)

    def seed(self):
        title = {"dataType": "string", "value": "Написать отчет"}
        project = {"dataType": "string", "value": "Запуск Q4"}
        status = {"dataType": "string", "value": "В работе"}
        task_id = self.create_element({
            "type": "Task", "attributes": {"title": title, "status": status},
        })["id"]
        self.create_element({
            "type": "Project", "attributes": {"title": project}, "children": [task_id],
        })
        self.intern_key({
            "pairs": [{"axis": "Project", "value": project}, {"axis": "Status", "value": status}],
            "attachValues": [task_id],
        })
        self.put_memory({
            "scope": dict(zip(SCOPE_FIELDS, ("planner", "demo-user", "demo-session", "demo-task"))),
            "memoryKind": "Semantic",
            "key": "report-format",
            "content": "В проекте «Запуск Q4» отчет должен содержать описание цели, статус задач и следующие шаги.",
            "tags": ["demo"],
            "source": "fixture",
        })

    @_mutation
    def _write(self, operation, payload, *args):
        tx = self._transaction(payload)
        comment = field_value(payload, "comment", str)
        response = operation(tx, payload, *args)
        self._commit(tx, comment)
        return response

    def create_element(self, payload):
        return self._write(self._create_element, payload)

    def _create_element(self, tx, payload):
        stereotype = field_value(payload, "type", str, required=True)
        attributes = typed_fields(payload, "attributes")
        children = [tx.state.resolve(child) for child in string_list(payload, "children")]
        element_id = tx.state.add_element("Atom", stereotype, attributes)
        tx.history(element_id, "Created", {"type": stereotype, "attributes": deepcopy(attributes)})
        tx.event("ElementCreated", element_id, {"type": stereotype})
        for child_id in children:
            self._change_link(tx, element_id, child_id, "Contains", True)
        return {"id": element_id, "revision": tx.state.revision}

    def update_element(self, element_id, payload):
        return self._write(self._update_element, payload, element_id)

    def _update_element(self, tx, payload, element_id):
        element_id = tx.state.resolve(element_id)
        element = tx.state.elements[element_id]
        assignments = typed_fields(payload, "setAttributes")
        removals = string_list(payload, "removeAttributes")
        if element["kind"] in ("Pair", "Key") and (assignments or removals):
            raise bad_request(f"Attributes of interned {element['kind']} elements are immutable")
        previous = deepcopy(element["attributes"])
        element["attributes"].update(assignments)
        for attribute in removals:
            element["attributes"].pop(attribute, None)
        element["revision"] = tx.state.revision
        if previous != element["attributes"]:
            tx.history(element_id, "AttributeChanged", {
                "before": previous, "after": deepcopy(element["attributes"]),
            })
        for child in string_list(payload, "addChildren"):
            self._change_link(tx, element_id, tx.state.resolve(child), "Contains", True)
        for child in string_list(payload, "removeChildren"):
            self._change_link(tx, element_id, tx.state.resolve(child), "Contains", False)
        tx.event("ElementUpdated", element_id, {})
        return {"id": element_id, "revision": tx.state.revision}

    def get_element(self, element_id, *, revision=None, children=True, links=False):
        state = self.snapshot(revision)
        return state.element(state.resolve(element_id), children=children, links=links)

    def get_subgraph(self, root_id, *, revision=None, depth=2, containment=True, edges=True):
        if not 1 <= depth <= 10:
            raise bad_request("maxDepth must be between 1 and 10")
        state = self.snapshot(revision)
        root_id = state.resolve(root_id)
        visited = {root_id: None}
        frontier = visited.copy()
        active = [
            link for _, link in state.links.values()
            if link["active"] and (containment if link["kind"] == "Contains" else edges)
        ]
        for _ in range(depth):
            neighbors = {}
            for link in active:
                source, target = link["fromId"], link["toId"]
                if source in frontier and target not in visited:
                    neighbors[target] = None
                if link["kind"] != "Contains" and target in frontier and source not in visited:
                    neighbors[source] = None
            if not neighbors:
                break
            visited.update(neighbors)
            frontier = neighbors
        return {
            "rootId": root_id,
            "revision": state.revision,
            "elements": [state.element(element_id) for element_id in visited],
            "links": [link for link in active if link["fromId"] in visited and link["toId"] in visited],
        }

    def mutate_link(self, payload):
        return self._write(self._mutate_link, payload)

    def _mutate_link(self, tx, payload):
        source = tx.state.resolve(field_value(payload, "fromId", str, required=True))
        target = tx.state.resolve(field_value(payload, "toId", str, required=True))
        kind = field_value(payload, "kind", str, required=True)
        active = field_value(payload, "active", bool, required=True)
        link_id = self._change_link(
            tx, source, target, kind, active,
            source_port=field_value(payload, "sourcePort", str),
            target_port=field_value(payload, "targetPort", str),
        )
        return {"id": link_id, "revision": tx.state.revision}

    def _change_link(self, tx, source, target, kind, active, *, source_port=None, target_port=None):
        signature = (kind, source, target, source_port, target_port)
        previous = tx.state.links.get(signature)
        link_id = previous[0] if previous else tx.state.allocate("Atom")
        link = {
            "kind": kind, "fromId": source, "toId": target, "active": active,
            "revision": tx.state.revision,
        }
        if source_port is not None:
            link["sourcePort"] = source_port
        if target_port is not None:
            link["targetPort"] = target_port
        tx.state.links[signature] = (link_id, link)
        for element_id in dict.fromkeys((source, target)):
            tx.state.elements[element_id]["revision"] = tx.state.revision
            tx.history(element_id, "LinkEnabled" if active else "LinkDisabled", link)
        tx.event("LinkChanged", link_id, link)
        return link_id

    def get_history(self, element_id, first=None, last=None):
        state = self.snapshot()
        element_id = state.resolve(element_id)
        first = 0 if first is None else first
        last = state.revision if last is None else last
        return {
            "elementId": element_id,
            "events": [
                event for event in state.history.get(element_id, [])
                if first <= event["revision"] <= last
            ],
        }

    def intern_key(self, payload):
        return self._write(self._intern_key, payload)

    def _intern_key(self, tx, payload):
        pairs = typed_pairs(payload, "pairs")
        if not pairs:
            raise bad_request("pairs must contain at least one axis-value pair")
        values = string_list(payload, "attachValues")
        key = tx.state.intern(pairs, values)
        return {"keyId": key.id, "pairIds": list(key.pair_ids), "revision": tx.state.revision}

    def slice(self, payload):
        state = self.snapshot(revision_field(payload))
        required = {canonical_json(pair) for pair in typed_pairs(payload, "mustContainPairs")}
        member = field_value(payload, "containsGepId", str)
        matches = [
            {"keyId": key.id, "pairs": key.pairs, "values": key.values}
            for signature, key in state.keys.items()
            if required.issubset(signature) and (member is None or state.key_contains(key, member))
        ]
        return {"revision": state.revision, "matches": matches}

    def query(self, payload):
        return execute_query(self.snapshot(revision_field(payload)), payload)

    @staticmethod
    def _scope(payload):
        scope = field_value(payload, "scope", dict, required=True)
        result = {"agentId": field_value(scope, "agentId", str, required=True)}
        for name in SCOPE_FIELDS[1:]:
            value = field_value(scope, name, str)
            if value is not None:
                result[name] = value
        return result

    @staticmethod
    def _memory_kind(payload, required=False):
        kind = field_value(payload, "memoryKind", str, required=required)
        if kind is not None and kind not in MEMORY_KINDS:
            raise bad_request(f"Unknown memory kind: {kind}")
        return kind

    @_mutation
    def put_memory(self, payload):
        scope = self._scope(payload)
        kind = self._memory_kind(payload, required=True)
        content = field_value(payload, "content", str, required=True)
        name = field_value(payload, "key", str)
        tags = string_list(payload, "tags")
        fields = typed_fields(payload, "structuredFact")
        metadata = {}
        for optional in ("source", "author"):
            value = field_value(payload, optional, str)
            if value is not None:
                metadata[optional] = value

        tx = self._transaction(payload)
        state = tx.state
        identity = (tuple(scope.items()), kind, name)
        item_id = state.named_memory.get(identity) if name is not None else None
        created_at = tx.timestamp
        if item_id is None:
            item_id = state.add_element("Atom", "MemoryItem", fields)
            if name is not None:
                state.named_memory[identity] = item_id
            tx.history(item_id, "Created", {"type": "MemoryItem", "attributes": deepcopy(fields)})
            tx.event("ElementCreated", item_id, {"type": "MemoryItem"})
        else:
            created_at = state.memory[item_id]["createdAtUtc"]
            element = state.elements[item_id]
            if element["attributes"] != fields:
                tx.history(item_id, "AttributeChanged", {
                    "before": deepcopy(element["attributes"]), "after": deepcopy(fields),
                })
            element.update(attributes=fields, revision=state.revision)
            tx.event("ElementUpdated", item_id, {"type": "MemoryItem"})

        pairs = [
            {"axis": coordinate, "value": {"dataType": "string", "value": value}}
            for coordinate, value in scope.items()
        ]
        key = state.intern(pairs, [item_id])
        item = {
            "id": item_id, "keyId": key.id, "scope": scope, "memoryKind": kind,
            "content": content, "tags": tags, "revision": state.revision,
            "createdAtUtc": created_at, **metadata,
        }
        state.memory[item_id] = item
        self._commit(tx)
        return item

    def search_memory(self, payload):
        scope = self._scope(payload)
        kind = self._memory_kind(payload)
        state = self.snapshot(revision_field(payload))
        text = field_value(payload, "queryText", str, default="").casefold()
        tags = set(string_list(payload, "tags"))
        limit = nonnegative_int(payload, "limit", default=20)
        matching = (
            item for item in state.memory.values()
            if all(item["scope"].get(name) == value for name, value in scope.items())
            and (kind is None or item["memoryKind"] == kind)
            and text in item["content"].casefold()
            and tags.issubset(item["tags"])
        )
        return sorted(matching, key=lambda item: item["revision"], reverse=True)[:limit]

    @_mutation
    def create_proposal(self, payload):
        author = field_value(payload, "agentId", str, required=True)
        reason = field_value(payload, "reason", str, required=True)
        base = revision_field(payload, "baseRevision", required=True)
        operations = field_value(payload, "operations", list, required=True)
        if not operations:
            raise bad_request("operations must contain at least one operation")
        for operation in operations:
            if not isinstance(operation, dict):
                raise bad_request("operations must contain objects")
            kind = field_value(operation, "operationType", str, required=True)
            if kind not in PROPOSAL_OPERATIONS:
                raise bad_request(f"Unknown proposal operation: {kind}")
            field_value(operation, "payload", dict)
            field_value(operation, "targetId", str, required=kind == "UpdateElement")

        proposal_id = f"proposal-{len(self.proposals) + 1}"
        proposal = {
            "proposalId": proposal_id, "status": "Pending", "baseRevision": base,
            "agentId": author, "reason": reason, "operations": operations,
        }
        self.proposals[proposal_id] = proposal
        self._emit(self.head["revision"], utc_now(), "ProposalCreated", proposal_id, {"baseRevision": base})
        return proposal

    @_mutation
    def decide_proposal(self, proposal_id, payload):
        proposal = self.proposals.get(proposal_id)
        if proposal is None:
            raise not_found(f"Proposal not found: {proposal_id}")
        approve = field_value(payload, "approve", bool, required=True)
        reviewer = field_value(payload, "reviewer", str, required=True)
        comment = field_value(payload, "comment", str)
        if proposal["status"] in ("Approved", "Rejected") and approve == (proposal["status"] == "Approved"):
            return proposal
        if proposal["status"] != "Pending":
            raise MockError(HTTPStatus.CONFLICT, f"Proposal already {proposal['status']}")
        if not approve:
            proposal["status"] = "Rejected"
            return proposal
        if proposal["baseRevision"] != self.head["revision"]:
            proposal["status"] = "Conflicted"
            raise MockError(HTTPStatus.CONFLICT, "Proposal base revision is no longer current")

        tx = self._transaction({"author": reviewer})
        handlers = {
            "CreateElement": self._create_element, "MutateLink": self._mutate_link,
            "InternKey": self._intern_key,
        }
        for operation in proposal["operations"]:
            body = operation.get("payload", {})
            kind = operation["operationType"]
            if kind == "UpdateElement":
                self._update_element(tx, body, operation["targetId"])
            else:
                handlers[kind](tx, body)
        tx.event("ProposalCommitted", proposal_id, {"baseRevision": proposal["baseRevision"]})
        self._commit(tx, comment)
        proposal.update(status="Approved", committedRevision=tx.state.revision)
        return proposal

    def events_since(self, revision, event_types):
        return [
            event for event in self.events
            if event["revision"] >= revision and (not event_types or event["eventType"] in event_types)
        ]

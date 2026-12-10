"""Synchronous HTTP client for the OpenAPI 3.1 storage contract."""

import json
import math
import re
from collections.abc import Mapping, Sequence
from http.client import HTTPException
from typing import Any, NoReturn, Optional, Protocol, Union
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

from . import _response
from .models import (
    AxisValuePair,
    JsonObject,
    MemoryItem,
    MemoryKind,
    MemoryScope,
    ProposalOperation,
    TypedLiteral,
)


_API = "/api/v1"
GepId = Union[str, int]
Attributes = Mapping[str, Union[TypedLiteral, Mapping[str, Any]]]
PairInput = Union[AxisValuePair, Mapping[str, Any]]
OperationInput = Union[ProposalOperation, Mapping[str, Any]]


class MetagraphError(Exception):
    """Base class for failures reported by the SDK."""


class TransportError(MetagraphError):
    """The HTTP request could not be completed."""


class ProtocolError(MetagraphError):
    """The server returned a response outside the storage contract."""


class APIError(MetagraphError):
    """The storage API returned an unsuccessful HTTP status."""

    def __init__(self, status_code: int, method: str, path: str, body: Any) -> None:
        self.status_code = status_code
        self.method = method
        self.path = path
        self.body = body
        super().__init__(f"{method} {path} returned HTTP {status_code}")


class NotFoundError(APIError):
    """The resource could not be found (HTTP 404)."""


class ConflictError(APIError):
    """The requested mutation conflicts with storage state (HTTP 409)."""


def _defined(**fields: Any) -> JsonObject:
    return {key: value for key, value in fields.items() if value is not None}


def _attributes(values: Optional[Attributes]) -> Optional[JsonObject]:
    if values is None:
        return None
    return {
        key: value.to_dict() if isinstance(value, TypedLiteral) else dict(value)
        for key, value in values.items()
    }


def _wire_objects(
    values: Optional[Sequence[Union[AxisValuePair, ProposalOperation, Mapping[str, Any]]]],
) -> Optional[list[JsonObject]]:
    if values is None:
        return None
    return [dict(value) if isinstance(value, Mapping) else value.to_dict() for value in values]


def _string_list(values: Optional[Sequence[str]]) -> Optional[list[str]]:
    if isinstance(values, str):
        raise TypeError("expected a sequence of strings, received a string")
    return None if values is None else list(values)


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"{value} is not valid JSON")


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON number is outside the SDK's finite float range")
    return number


def _check_json_strings(value: object) -> None:
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _check_json_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_json_strings(key)
            _check_json_strings(item)


def _decode_json(raw: bytes) -> Any:
    text = raw.decode("utf-8-sig")
    value = json.loads(text, parse_constant=_reject_json_constant, parse_float=_finite_json_float)
    if "\\u" in text:
        # The JSON parser accepts escaped lone surrogates, which are not Unicode scalars.
        _check_json_strings(value)
    return value


def _memory_item(value: JsonObject, path: str) -> MemoryItem:
    try:
        return MemoryItem.from_dict(value)
    except (KeyError, TypeError, ValueError) as error:
        raise ProtocolError(f"POST {path} returned an invalid memory item: {error}") from error


class CredentialProvider(Protocol):
    """Supply fresh authentication headers for a request to the configured endpoint."""

    def __call__(self, method: str, url: str, /) -> Mapping[str, str]: ...


class _RejectRedirects(HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        # Reject the response before urllib even parses an untrusted Location.
        raise HTTPError(req.full_url, code, "Redirect refused", headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_RESERVED = {
    "accept", "connection", "content-length", "content-type", "expect", "host",
    "keep-alive", "te", "trailer", "transfer-encoding", "upgrade", "via", "forwarded",
}


def _credential_headers(provider: CredentialProvider, method: str, url: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    try:
        for name, value in provider(method, url).items():
            if not re.fullmatch(r"[a-zA-Z0-9-]+", name):
                raise ValueError
            key = name.lower()
            if key in headers or key in _RESERVED or key.startswith(("proxy-", "x-forwarded-")):
                raise ValueError
            if not re.fullmatch(r"[ -~]+", value) or value.strip() != value:
                raise ValueError
            headers[key] = value
    except Exception:
        # The provider's exception or an invalid header may contain a secret.
        raise TransportError("Unable to prepare credential headers") from None
    return headers


class MetagraphClient:
    """Client for the storage API. Mutations are sent once, with no automatic retries."""

    def __init__(
        self, base_url: str = "http://localhost:5080", *, timeout: float = 10.0,
        credential_provider: Optional[CredentialProvider] = None,
    ) -> None:
        url = urlsplit(base_url)
        if (url.scheme not in ("http", "https") or not url.hostname or url.query or url.fragment
                or url.username is not None or any(c.isspace() or ord(c) < 32 for c in base_url)):
            raise ValueError("base_url must be an HTTP(S) URL without userinfo, whitespace, query or fragment")
        if credential_provider is not None and url.scheme != "https" and url.hostname not in (
            "127.0.0.1", "localhost", "::1",
        ):
            raise ValueError("Credentials require HTTPS outside loopback")
        self._credential_provider = credential_provider
        self._credential_endpoint = base_url.rstrip("/") if credential_provider is not None else None
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        *,
        response_schema: _response.Validator,
        query: Optional[JsonObject] = None,
        body: Optional[JsonObject] = None,
        status: int = 200,
    ) -> Any:
        url = self.base_url + path
        if query:
            parameters = {
                name: json.dumps(value) if isinstance(value, bool) else value
                for name, value in query.items()
            }
            url += "?" + urlencode(parameters, doseq=True)

        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        provider = self._credential_provider
        if provider is not None:
            if self.base_url != self._credential_endpoint:
                raise TransportError("Credential endpoint changed. Create a new client")
            headers.update(_credential_headers(provider, method, url))
        request = Request(url, data=data, headers=headers, method=method)

        try:
            # Authenticated requests never use ambient proxies or follow a Location.
            send = urlopen if provider is None else build_opener(ProxyHandler({}), _RejectRedirects()).open
            with send(request, timeout=self.timeout) as response:
                status_code = response.status
                raw = response.read()
        except HTTPError as error:
            exception_type = {404: NotFoundError, 409: ConflictError}.get(error.code, APIError)
            with error:
                if provider is not None:
                    # An untrusted server can echo credentials in its reason or body.
                    raise exception_type(error.code, method, path, None) from None
                try:
                    raw = error.read()
                except (OSError, HTTPException):
                    raw = b""
            try:
                detail = _decode_json(raw)
            except (ValueError, RecursionError):
                detail = raw.decode("utf-8", errors="replace")
            raise exception_type(error.code, method, path, detail) from error
        except (URLError, OSError, HTTPException) as error:
            if provider is not None:
                raise TransportError(f"{method} {path} failed") from None
            raise TransportError(f"{method} {path} failed: {error}") from error

        if status_code != status:
            raise ProtocolError(f"{method} {path} returned HTTP {status_code}, expected {status}")
        try:
            result = _decode_json(raw)
        except (ValueError, RecursionError) as error:
            if provider is not None:
                raise ProtocolError(f"{method} {path} returned invalid JSON") from None
            raise ProtocolError(f"{method} {path} returned invalid JSON") from error
        try:
            response_schema(result, "response")
        except ValueError as error:
            if provider is not None:
                raise ProtocolError(f"{method} {path} returned an invalid response") from None
            raise ProtocolError(f"{method} {path} returned an invalid response: {error}") from error
        return result

    def get_health(self) -> JsonObject:
        return self._request("GET", "/health", response_schema=_response.HEALTH)

    def get_head_revision(self) -> JsonObject:
        return self._request("GET", f"{_API}/revisions/head", response_schema=_response.REVISION)

    def create_element(
        self,
        element_type: str,
        *,
        attributes: Optional[Attributes] = None,
        children: Optional[Sequence[str]] = None,
        author: Optional[str] = None,
        comment: Optional[str] = None,
    ) -> JsonObject:
        body = _defined(
            type=element_type,
            attributes=_attributes(attributes),
            children=_string_list(children),
            author=author,
            comment=comment,
        )
        return self._request(
            "POST", f"{_API}/elements", response_schema=_response.ELEMENT_MUTATION, body=body, status=201,
        )

    def get_element(
        self,
        element_id: GepId,
        *,
        revision: Optional[int] = None,
        include_children: Optional[bool] = None,
        include_links: Optional[bool] = None,
    ) -> JsonObject:
        id_segment = quote(str(element_id), safe="")
        query = _defined(revision=revision, includeChildren=include_children, includeLinks=include_links)
        return self._request(
            "GET", f"{_API}/elements/{id_segment}", response_schema=_response.ELEMENT, query=query,
        )

    def update_element(
        self,
        element_id: GepId,
        *,
        set_attributes: Optional[Attributes] = None,
        remove_attributes: Optional[Sequence[str]] = None,
        add_children: Optional[Sequence[str]] = None,
        remove_children: Optional[Sequence[str]] = None,
        author: Optional[str] = None,
        comment: Optional[str] = None,
    ) -> JsonObject:
        id_segment = quote(str(element_id), safe="")
        body = _defined(
            setAttributes=_attributes(set_attributes),
            removeAttributes=_string_list(remove_attributes),
            addChildren=_string_list(add_children),
            removeChildren=_string_list(remove_children),
            author=author,
            comment=comment,
        )
        return self._request(
            "PATCH", f"{_API}/elements/{id_segment}", response_schema=_response.ELEMENT_MUTATION, body=body,
        )

    def get_subgraph(
        self,
        element_id: GepId,
        *,
        revision: Optional[int] = None,
        max_depth: Optional[int] = None,
        follow_containment: Optional[bool] = None,
        follow_edges: Optional[bool] = None,
    ) -> JsonObject:
        id_segment = quote(str(element_id), safe="")
        query = _defined(
            revision=revision,
            maxDepth=max_depth,
            followContainment=follow_containment,
            followEdges=follow_edges,
        )
        return self._request(
            "GET", f"{_API}/elements/{id_segment}/subgraph", response_schema=_response.SUBGRAPH, query=query,
        )

    def intern_key(
        self, pairs: Sequence[PairInput], *, attach_values: Optional[Sequence[str]] = None,
    ) -> JsonObject:
        body = _defined(pairs=_wire_objects(pairs), attachValues=_string_list(attach_values))
        return self._request(
            "POST", f"{_API}/multidimensional/keys/intern", response_schema=_response.INTERN_KEY, body=body,
        )

    def query_slice(
        self,
        *,
        must_contain_pairs: Optional[Sequence[PairInput]] = None,
        contains_gep_id: Optional[str] = None,
        revision: Optional[int] = None,
    ) -> JsonObject:
        body = _defined(
            mustContainPairs=_wire_objects(must_contain_pairs),
            containsGepId=contains_gep_id,
            revision=revision,
        )
        return self._request(
            "POST", f"{_API}/multidimensional/slice", response_schema=_response.SLICE, body=body,
        )

    def mutate_link(
        self,
        kind: str,
        from_id: str,
        to_id: str,
        *,
        active: bool,
        source_port: Optional[str] = None,
        target_port: Optional[str] = None,
        author: Optional[str] = None,
    ) -> JsonObject:
        body = _defined(
            kind=kind,
            fromId=from_id,
            toId=to_id,
            active=active,
            sourcePort=source_port,
            targetPort=target_port,
            author=author,
        )
        return self._request("POST", f"{_API}/links", response_schema=_response.ELEMENT_MUTATION, body=body)

    def execute_structured_query(
        self,
        *,
        element_type: Optional[str] = None,
        filters: Optional[Sequence[Mapping[str, Any]]] = None,
        traversals: Optional[Sequence[Mapping[str, Any]]] = None,
        select_fields: Optional[Sequence[str]] = None,
        group_by_fields: Optional[Sequence[str]] = None,
        aggregates: Optional[Sequence[Mapping[str, Any]]] = None,
        order_by: Optional[Sequence[Mapping[str, Any]]] = None,
        skip: Optional[int] = None,
        take: Optional[int] = None,
        revision: Optional[int] = None,
    ) -> JsonObject:
        """Run a query with nested clauses expressed as OpenAPI JSON objects."""
        body = _defined(
            elementType=element_type,
            filters=_wire_objects(filters),
            traversals=_wire_objects(traversals),
            selectFields=_string_list(select_fields),
            groupByFields=_string_list(group_by_fields),
            aggregates=_wire_objects(aggregates),
            orderBy=_wire_objects(order_by),
            skip=skip,
            take=take,
            revision=revision,
        )
        return self._request(
            "POST", f"{_API}/query/structured", response_schema=_response.STRUCTURED_QUERY, body=body,
        )

    def get_element_history(
        self,
        element_id: GepId,
        *,
        from_revision: Optional[int] = None,
        to_revision: Optional[int] = None,
    ) -> JsonObject:
        id_segment = quote(str(element_id), safe="")
        query = _defined(fromRevision=from_revision, toRevision=to_revision)
        return self._request(
            "GET", f"{_API}/history/elements/{id_segment}", response_schema=_response.HISTORY, query=query,
        )

    def put_memory(
        self,
        scope: MemoryScope,
        memory_kind: MemoryKind,
        content: str,
        *,
        key: Optional[str] = None,
        structured_fact: Optional[Attributes] = None,
        tags: Optional[Sequence[str]] = None,
        source: Optional[str] = None,
        author: Optional[str] = None,
    ) -> MemoryItem:
        path = f"{_API}/memory/items"
        body = _defined(
            scope=scope.to_dict(),
            memoryKind=MemoryKind(memory_kind).value,
            content=content,
            key=key,
            structuredFact=_attributes(structured_fact),
            tags=_string_list(tags),
            source=source,
            author=author,
        )
        result = self._request("POST", path, response_schema=_response.OBJECT, body=body)
        return _memory_item(result, path)

    def search_memory(
        self,
        scope: MemoryScope,
        *,
        memory_kind: Optional[MemoryKind] = None,
        query_text: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        limit: Optional[int] = None,
        revision: Optional[int] = None,
    ) -> list[MemoryItem]:
        path = f"{_API}/memory/search"
        body = _defined(
            scope=scope.to_dict(),
            memoryKind=MemoryKind(memory_kind).value if memory_kind is not None else None,
            queryText=query_text,
            tags=_string_list(tags),
            limit=limit,
            revision=revision,
        )
        items = self._request("POST", path, response_schema=_response.OBJECTS, body=body)
        return [_memory_item(item, path) for item in items]

    def create_proposal(
        self,
        agent_id: str,
        base_revision: int,
        reason: str,
        operations: Sequence[OperationInput],
        *,
        session_id: Optional[str] = None,
    ) -> JsonObject:
        body = _defined(
            agentId=agent_id,
            baseRevision=base_revision,
            reason=reason,
            operations=_wire_objects(operations),
            sessionId=session_id,
        )
        return self._request(
            "POST", f"{_API}/proposals", response_schema=_response.PROPOSAL, body=body, status=201,
        )

    def decide_proposal(
        self, proposal_id: str, *, approve: bool, reviewer: str, comment: Optional[str] = None,
    ) -> JsonObject:
        id_segment = quote(proposal_id, safe="")
        body = _defined(approve=approve, reviewer=reviewer, comment=comment)
        return self._request(
            "POST", f"{_API}/proposals/{id_segment}/decision", response_schema=_response.PROPOSAL, body=body,
        )

    def get_events(
        self, since_revision: int, *, event_types: Optional[Sequence[str]] = None,
    ) -> list[JsonObject]:
        """Poll the events endpoint using its documented JSON batch response."""
        query = _defined(sinceRevision=since_revision, eventTypes=_string_list(event_types))
        return self._request("GET", f"{_API}/events/stream", response_schema=_response.EVENTS, query=query)

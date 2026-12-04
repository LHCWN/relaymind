"""Shared boundary checks for published, versioned schemas (spec section 8).

Each normalized object publishes a JSON Schema under its package's
``schemas/`` directory and is validated at the boundary. RouteDecision
is the first; the objects that follow it (ToolProposal, TraceEvent, and
the rest of the section 8 table) share these helpers, which hold the
checks every such validator starts with: a closed set of fields and an
exact schema version.
"""

import copy
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from importlib import resources
from typing import Any, NoReturn

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from jsonschema.validators import extend
from jsonschema_specifications import REGISTRY as _SPECIFICATIONS
from referencing import Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012, specification_with


def _same_json(left: object, right: object) -> bool:
    """JSON equality that keeps integers, floats, and booleans apart."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, int | float) and isinstance(right, int | float):
        return type(left) is type(right) and left == right
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(_same_json(left[k], right[k]) for k in left)
    if isinstance(left, list | tuple) and isinstance(right, list | tuple):
        return len(left) == len(right) and all(map(_same_json, left, right))
    return type(left) is type(right) and left == right


def _strict_enum(validator: Any, enums: Any, instance: Any, schema: Any) -> Any:
    if not any(_same_json(instance, item) for item in enums):
        yield ValidationError("value is not one of the allowed values")


def _strict_const(validator: Any, const: Any, instance: Any, schema: Any) -> Any:
    if not _same_json(instance, const):
        yield ValidationError("value is not the allowed value")


def _is_strict_integer(checker: Any, instance: object) -> bool:
    return isinstance(instance, int) and not isinstance(instance, bool)


# RM09, section 9: draft 2020-12 counts 60.0 as an integer and as equal
# to 60. The gateway does not: tool handlers and every published v2
# boundary get exactly the declared types.
StrictValidator = extend(
    Draft202012Validator,
    validators={"enum": _strict_enum, "const": _strict_const},
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", _is_strict_integer),
)


def load_packaged_schema(package: str, name: str) -> dict[str, Any]:
    """Load ``schemas/<name>`` published inside a package."""
    return json.loads(resources.files(package).joinpath("schemas", name).read_text("utf-8"))


def check_parameters_schema(schema: Mapping[str, Any]) -> None:
    """Raise SchemaError unless schema is a JSON Schema the gateway can apply (RM09, RM19).

    The schema must pass the draft 2020-12 meta-schema, and every $ref
    and $dynamicRef in it must resolve inside the schema itself or to a
    published meta-schema. The gateway never retrieves a schema from
    anywhere else (RM01), so a reference it cannot resolve here would
    make every argument check fail.
    """
    Draft202012Validator.check_schema(schema)
    dialect = schema.get("$schema")
    specification = specification_with(
        dialect if isinstance(dialect, str) else "urn:unknown-dialect", default=DRAFT202012
    )
    resource = specification.create_resource(schema)
    _check_references(_SPECIFICATIONS.resolver_with_root(resource), resource)


def _check_references(resolver: Any, resource: Resource[Any]) -> None:
    contents = resource.contents
    if isinstance(contents, Mapping):
        for keyword in ("$ref", "$dynamicRef"):
            reference = contents.get(keyword)
            if isinstance(reference, str):
                try:
                    resolver.lookup(reference)
                except Unresolvable:
                    raise SchemaError(f"{keyword} {reference!r} does not resolve") from None
    for subresource in resource.subresources():
        _check_references(resolver.in_subresource(subresource), subresource)


def is_closed_mapping(value: object, fields: Collection[str], *, exact: bool = True) -> bool:
    """True when value is a Mapping with exact field set (or subset when exact=False)."""
    if not isinstance(value, Mapping):
        return False
    expected = fields if isinstance(fields, (set, frozenset)) else set(fields)
    keys = set(value)
    return keys == expected if exact else keys <= expected


def max_bytes_validator(message: str) -> Callable[[Any, Any, Any, Any], Any]:
    """Build a jsonschema keyword validator enforcing UTF-8 byte bounds on strings."""

    def _validate(validator: Any, limit: Any, instance: Any, schema: Any) -> Any:
        if isinstance(instance, str) and len(instance.encode("utf-8")) > limit:
            yield ValidationError(message)

    return _validate


def check_closed_fields(
    data: object,
    fields: Sequence[str],
    error_cls: type[Exception],
    *,
    kind: str,
) -> Mapping[str, Any]:
    """Require a mapping with exactly these fields; return it.

    Unknown fields are named in sorted order, missing fields in schema
    order.
    """
    if not isinstance(data, Mapping):
        raise error_cls(f"a {kind} must be a JSON object")
    unknown = sorted(str(key) for key in data if key not in fields)
    if unknown:
        raise error_cls(f"unknown fields: {', '.join(unknown)}")
    missing = [name for name in fields if name not in data]
    if missing:
        raise error_cls(f"missing fields: {', '.join(missing)}")
    return data


def check_schema_version(value: object, expected: int, error_cls: type[Exception]) -> None:
    """Require schema_version to be exactly the expected integer."""
    # bool is a subclass of int and True == 1, so check the exact type.
    if type(value) is not int or value != expected:
        raise error_cls(f"'schema_version' must be {expected}")


def first_schema_error(validator: Any, instance: object) -> Any:
    """The first validation error in instance-path order, or None.

    validator is a jsonschema validator; the error is a ValidationError.
    """
    errors = sorted(validator.iter_errors(instance), key=lambda error: _path_key(error.path))
    return errors[0] if errors else None


def _path_key(path: Iterable[object]) -> tuple[tuple[int, object], ...]:
    """A sort key for a JSON path whose parts may mix integers and strings.

    Each part is tagged by type, so array indexes sort as numbers among
    themselves, names sort as text, and an index never meets a name in a
    comparison (a mapping with a non-string key would otherwise raise
    TypeError).
    """
    return tuple(
        (0, part) if isinstance(part, int) and not isinstance(part, bool) else (1, str(part))
        for part in path
    )


class FrozenJSONObject(dict[str, Any]):
    """A read-only JSON object from freeze_json.

    It is a dict, so json and jsonschema accept it as they are, but every
    change raises TypeError. copy.deepcopy returns a plain, editable copy.
    """

    __slots__ = ()

    def _read_only(self, *args: object, **kwargs: object) -> NoReturn:
        raise TypeError("a frozen JSON object is read-only")

    __setitem__ = __delitem__ = __ior__ = _read_only
    clear = pop = popitem = setdefault = update = _read_only

    def __copy__(self) -> "FrozenJSONObject":
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> dict[str, Any]:
        return {key: copy.deepcopy(value, memo) for key, value in self.items()}

    def __reduce__(self) -> tuple[type, tuple[dict[str, Any]]]:
        return (type(self), (dict(self),))


class FrozenJSONArray(list[Any]):
    """A read-only JSON array from freeze_json; see FrozenJSONObject."""

    __slots__ = ()

    def _read_only(self, *args: object, **kwargs: object) -> NoReturn:
        raise TypeError("a frozen JSON array is read-only")

    __setitem__ = __delitem__ = __iadd__ = __imul__ = _read_only
    append = clear = extend = insert = pop = remove = reverse = sort = _read_only

    def __copy__(self) -> "FrozenJSONArray":
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> list[Any]:
        return [copy.deepcopy(item, memo) for item in self]

    def __reduce__(self) -> tuple[type, tuple[list[Any]]]:
        return (type(self), (list(self),))


def freeze_json(value: object) -> Any:
    """A deep, read-only copy of a JSON value (RM07, RM08).

    Objects become FrozenJSONObject and arrays FrozenJSONArray, at every
    level; scalars are kept. A registered schema frozen this way cannot
    drift from the hash taken at registration, and it still serializes
    and validates like the plain value.
    """
    if isinstance(value, Mapping):
        return FrozenJSONObject({key: freeze_json(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return FrozenJSONArray(freeze_json(item) for item in value)
    return value

"""Schema layer: validate cases and labels against ``case.schema.json``.

The project carries no JSON Schema dependency, so this is a small Draft 2020-12
evaluator for exactly the keywords the schema uses. A keyword it does not
implement is refused when the schema loads, so a rule can never be skipped
silently. ``$ref`` resolves only local ``#/$defs/...`` pointers.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

from resolveai.settings import repo_root

SCHEMA_PATH = ("docs", "evaluation", "m4", "case.schema.json")

_ANNOTATIONS = {"$schema", "$id", "$defs", "title", "description"}
_KEYWORDS = _ANNOTATIONS | {
    "$ref",
    "type",
    "enum",
    "const",
    "pattern",
    "properties",
    "additionalProperties",
    "required",
    "items",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minimum",
    "maximum",
    "minLength",
    "oneOf",
    "allOf",
    "not",
    "if",
    "then",
    "else",
}


class SchemaError(ValueError):
    """The schema itself uses something this evaluator does not implement."""


def _check_keywords(node: Any, path: str) -> None:
    if isinstance(node, bool):
        return
    if not isinstance(node, dict):
        raise SchemaError(f"{path}: a schema must be an object or a boolean")
    unknown = set(node) - _KEYWORDS
    if unknown:
        raise SchemaError(f"{path}: unsupported keywords {sorted(unknown)}")
    for name, child in node.get("$defs", {}).items():
        _check_keywords(child, f"{path}/$defs/{name}")
    for name, child in node.get("properties", {}).items():
        _check_keywords(child, f"{path}/properties/{name}")
    for key in ("items", "additionalProperties", "not", "if", "then", "else"):
        if key in node:
            _check_keywords(node[key], f"{path}/{key}")
    for key in ("oneOf", "allOf"):
        for index, child in enumerate(node.get(key, [])):
            _check_keywords(child, f"{path}/{key}/{index}")
    ref = node.get("$ref")
    if ref is not None and not str(ref).startswith("#/$defs/"):
        raise SchemaError(f"{path}: only local #/$defs references are supported")


def json_equal(left: Any, right: Any) -> bool:
    """JSON equality: unlike Python, true is not 1 and 1.0 equals 1."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(json_equal, left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(json_equal(left[k], right[k]) for k in left)
    return type(left) is type(right) and left == right


def _is_type(value: Any, name: str) -> bool:
    if name == "null":
        return value is None
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        if isinstance(value, bool):
            return False
        return isinstance(value, int) or (isinstance(value, float) and value.is_integer())
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "string":
        return isinstance(value, str)
    if name == "array":
        return isinstance(value, list)
    if name == "object":
        return isinstance(value, dict)
    raise SchemaError(f"unknown type {name!r}")


class Validator:
    def __init__(self, root: dict[str, Any]) -> None:
        _check_keywords(root, "#")
        self.root = root

    def _resolve(self, ref: str) -> Any:
        node: Any = self.root
        for part in ref[2:].split("/"):
            node = node[part]
        return node

    def errors(self, instance: Any, schema: Any = None, path: str = "$") -> list[str]:
        schema = self.root if schema is None else schema
        if schema is True:
            return []
        if schema is False:
            return [f"{path}: no value is allowed here"]
        found: list[str] = []
        if "$ref" in schema:
            found += self.errors(instance, self._resolve(schema["$ref"]), path)
        if "type" in schema:
            names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
            if not any(_is_type(instance, name) for name in names):
                found.append(f"{path}: expected {'/'.join(names)}")
                return found
        if "enum" in schema and not any(json_equal(instance, v) for v in schema["enum"]):
            found.append(f"{path}: {instance!r} is not one of {schema['enum']}")
        if "const" in schema and not json_equal(instance, schema["const"]):
            found.append(f"{path}: must equal {schema['const']!r}")
        if isinstance(instance, str):
            if "pattern" in schema and not re.search(schema["pattern"], instance):
                found.append(f"{path}: does not match {schema['pattern']}")
            if "minLength" in schema and len(instance) < schema["minLength"]:
                found.append(f"{path}: shorter than {schema['minLength']}")
        if _is_type(instance, "number"):
            if "minimum" in schema and instance < schema["minimum"]:
                found.append(f"{path}: below {schema['minimum']}")
            if "maximum" in schema and instance > schema["maximum"]:
                found.append(f"{path}: above {schema['maximum']}")
        if isinstance(instance, list):
            found += self._array(instance, schema, path)
        if isinstance(instance, dict):
            found += self._object(instance, schema, path)
        for index, child in enumerate(schema.get("allOf", [])):
            found += self.errors(instance, child, path)
        if "oneOf" in schema:
            passing = [not self.errors(instance, child, path) for child in schema["oneOf"]]
            if sum(passing) != 1:
                found.append(f"{path}: must match exactly one alternative, matched {sum(passing)}")
        if "not" in schema and not self.errors(instance, schema["not"], path):
            found.append(f"{path}: matches a forbidden form")
        if "if" in schema:
            branch = "then" if not self.errors(instance, schema["if"], path) else "else"
            if branch in schema:
                found += self.errors(instance, schema[branch], path)
        return found

    def _array(self, instance: list, schema: dict, path: str) -> list[str]:
        found: list[str] = []
        if "minItems" in schema and len(instance) < schema["minItems"]:
            found.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            found.append(f"{path}: more than {schema['maxItems']} items")
        if schema.get("uniqueItems"):
            for i, left in enumerate(instance):
                if any(json_equal(left, right) for right in instance[i + 1 :]):
                    found.append(f"{path}: items are not unique")
                    break
        if "items" in schema:
            for index, item in enumerate(instance):
                found += self.errors(item, schema["items"], f"{path}[{index}]")
        return found

    def _object(self, instance: dict, schema: dict, path: str) -> list[str]:
        found = [
            f"{path}: missing {name}" for name in schema.get("required", []) if name not in instance
        ]
        properties = schema.get("properties", {})
        for name, value in instance.items():
            if name in properties:
                found += self.errors(value, properties[name], f"{path}.{name}")
            elif "additionalProperties" in schema:
                found += self.errors(value, schema["additionalProperties"], f"{path}.{name}")
        return found


@lru_cache(maxsize=1)
def load_schema() -> dict[str, Any]:
    return json.loads(repo_root().joinpath(*SCHEMA_PATH).read_text(encoding="utf-8"))


@lru_cache(maxsize=2)
def _branch(kind: str) -> Validator:
    schema = load_schema()
    titles = [branch.get("title") for branch in schema["oneOf"]]
    branch = schema["oneOf"][titles.index(kind)]
    return Validator({"$defs": schema["$defs"], **branch})


def record_errors(record: Any, kind: str) -> list[str]:
    """Schema errors for one case (kind "case") or one label (kind "label")."""
    if kind not in ("case", "label"):
        raise ValueError(kind)
    found = _branch(kind).errors(record)
    if not found and Validator(load_schema()).errors(record):
        found.append("$: valid as a branch but not under the schema's top-level oneOf")
    return found

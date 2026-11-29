"""Deterministic Tier-1 normalisation of a candidate CIR/SCIR program.

Only rewrites with a single unambiguous mapping are applied, and every rewrite is
recorded in ``normalizations`` so the feedback can tell the model exactly what was
changed. Sid names are **never** rewritten (that would break traceability); an
ill-formed sid is reported in ``sid_issues`` instead.
"""

from __future__ import annotations

import copy
import re
from typing import Any

# `s<n>` is the canonical sid; `L<n>` is an instrumenter label used by the
# tool-driven extraction protocol (both are left untouched by the normalizer).
SID_RE = re.compile(r"^(s|L)[0-9]+$")

# Field aliases (from the authoritative schema): (kind, wrong) -> right.
FIELD_ALIASES: dict[tuple[str, str], str] = {
    ("write_shared", "var"): "resource",
    ("write_shared", "value"): "expr",
    ("read_shared", "var"): "resource",
    ("assign_local", "dst"): "target",
    ("mutex_lock", "var"): "resource",
    ("mutex_unlock", "var"): "resource",
    ("rwlock_read_guard", "lock"): "resource",
    ("rwlock_write_guard", "lock"): "resource",
    ("lock_guard", "lock"): "resource",
    ("semaphore_acquire", "sem"): "resource",
    ("semaphore_release", "sem"): "resource",
    ("condvar_wait", "mutex"): "lock",
    ("condvar_wait", "m"): "lock",
    ("condvar_notify", "condition"): "condvar",
    ("condvar_notify_all", "condition"): "condvar",
    ("channel_send", "ch"): "channel",
    ("channel_send", "expr"): "value",
    ("channel_recv", "ch"): "channel",
    ("channel_recv", "target"): "dst",
    ("atomic_load", "target"): "dst",
    ("atomic_cas", "target"): "dst",
    ("atomic_store", "expr"): "value",
    ("seq_hole", "id_hole"): "id",
}

EXPR_KINDS = {"bool", "int", "float", "string", "str", "enum"}

VALUE_TYPES = {"Var", "Atomic"}
SYNC_TYPES = {"Channel", "Condvar", "Mutex", "RwLock", "Semaphore"}
RESOURCE_SYNC_MODE = "Sync"

ALLOWED_RESOURCE_FIELDS = {"name", "kind", "type", "mode", "count", "base", "init", "capacity", "req"}
ALLOWED_PROTECTION_FIELDS = {"var", "lock"}
ALLOWED_TYPEDEF_FIELDS = {"name", "type"}
ALLOWED_MODELED_UPDATE_FIELDS = {"target", "expr"}

SCALAR_FIELDS = (
    "expr", "cond", "value", "expected", "desired", "resource",
    "channel", "lock", "condvar", "func", "var", "dst", "src",
    "then", "else", "default", "target", "handle",
)
DROP_EMPTY_STRING_LIST = ("else", "default")
FUNC_FIELDS = {"spawn": ("func",), "call": ("func",), "scope": ("funcs",), "async_call": ("func",)}
DEFAULT_PARAM_TYPE = "Int"

PROTECTION_ALIASES = {
    "resource": "var",
    "protected_by": "lock",
    "mutex": "lock",
    "lock_var": "lock",
    "variable": "var",
}

TYPE_ALIASES = {
    "bool": "Bool", "boolean": "Bool",
    "i8": "Int", "i16": "Int", "i32": "Int", "i64": "Int", "i128": "Int",
    "u8": "Int", "u16": "Int", "u32": "Int", "u64": "Int", "u128": "Int",
    "usize": "Int", "isize": "Int", "int": "Int",
    "f32": "Float", "f64": "Float", "float": "Float",
    "str": "String", "string": "String", "String": "String", "&str": "String",
}

STRUCTURED_WRAPPER_KINDS = {
    "stmt",
    "lock_guard",
    "rwlock_read_guard",
    "rwlock_write_guard",
    "if_else",
    "while_loop",
    "while_wait",
}

RAW_OP_KINDS = {
    "nop",
    "assign_local",
    "read_shared",
    "write_shared",
    "abstract_step",
    "seq_hole",
    "atomic_load",
    "atomic_store",
    "atomic_cas",
    "mutex_lock",
    "mutex_unlock",
    "rwlock_read",
    "rwlock_write",
    "rwlock_unlock",
    "channel_send",
    "channel_recv",
    "condvar_wait",
    "condvar_notify",
    "condvar_notify_all",
    "semaphore_acquire",
    "semaphore_release",
    "call",
    "spawn",
    "scope",
    "join",
    "async_call",
    "await",
    "goto",
    "branch",
    "switch",
    "return",
    "select",
}

NON_CIR_TOKENS = ("Arc::new", "vec!", "Vec<", "Arc<")


def _canonical_resource_type(value: Any) -> tuple[Any, bool, str | None]:
    """Map a Rust-ish resource type to the CIR type name, or report it."""
    if not isinstance(value, str):
        return value, False, None
    compact = value.replace(" ", "")
    if "RwLock" in compact:
        return "RwLock", compact != "RwLock", None
    if "Mutex" in compact:
        return "Mutex", compact != "Mutex", None
    if "Condvar" in compact:
        return "Condvar", compact != "Condvar", None
    if "Semaphore" in compact:
        return "Semaphore", compact != "Semaphore", None
    if "mpsc" in compact or "channel" in compact.lower() or "Channel" in compact:
        return "Channel", compact != "Channel", None
    if "Atomic" in compact:
        return "Atomic", compact != "Atomic", None
    if compact in ("Var", "Int", "Bool", "String", "Float"):
        return value, False, None
    return value, False, compact


def _canonical_type(value: Any) -> tuple[Any, bool]:
    if not isinstance(value, str):
        return value, False
    if value in ("Int", "Bool", "Float", "String"):
        return value, False
    if value in TYPE_ALIASES:
        return TYPE_ALIASES[value], TYPE_ALIASES[value] != value
    return "Int", True


DROP_ON_VALUE_RESOURCE = ("mode",)


def _expr_string(value: Any) -> tuple[Any, dict | None]:
    """Turn an ``{kind:..,value:..}`` expression object into a source string."""
    if not isinstance(value, dict):
        return value, None
    kind = str(value.get("kind", "")).lower()
    if kind not in EXPR_KINDS or "value" not in value:
        return value, None
    raw = value["value"]
    if kind == "bool":
        text = "true" if raw else "false"
    elif kind in ("int", "float"):
        text = str(raw)
    else:
        text = '"%s"' % str(raw).replace('"', '\\"')
    return text, {"field": None, "from": value, "to": text, "rule": "expr_object_to_string"}


def _infer_base(resource: dict) -> dict | None:
    if resource.get("kind") != "var" or "base" in resource:
        return None
    if "init" not in resource:
        return None
    init = resource["init"]
    if isinstance(init, bool):
        base = "Bool"
    elif isinstance(init, int):
        base = "Int"
    elif isinstance(init, str):
        base = "String"
    else:
        return None
    return {"rule": "infer_base", "resource": resource.get("name"), "base": base}


def _pointer(
    module_idx: int,
    function_idx: int | None = None,
    statement_idx: int | None = None,
    field: str | None = None,
) -> str:
    pointer = f"/modules/{module_idx}"
    if function_idx is not None:
        pointer += f"/functions/{function_idx}"
    if statement_idx is not None:
        pointer += f"/body/{statement_idx}"
    if field:
        pointer += f"/{field}"
    return pointer


def _as_list(value: Any, name_key: str = "name") -> list | None:
    if isinstance(value, list):
        return value
    if not isinstance(value, dict):
        return None
    items = []
    for key, item in value.items():
        if isinstance(item, dict):
            item = dict(item)
            item.setdefault(name_key, key)
            items.append(item)
        else:
            items.append({name_key: key, "value": item})
    return items


def _strip_module_prefix(name: Any, module_name: str | None) -> Any:
    if not isinstance(name, str) or not module_name:
        return name
    prefix = f"{module_name}::"
    while name.startswith(prefix):
        name = name[len(prefix):]
    return name


def _function_fqns(modules: list) -> dict[str, list[str]]:
    by_name: dict[str, list[str]] = {}
    for module in modules:
        if not isinstance(module, dict):
            continue
        mname = module.get("name")
        for function in module.get("functions", []) or []:
            if isinstance(function, dict) and function.get("name"):
                by_name.setdefault(str(function["name"]), []).append(
                    f"{mname}::{function['name']}"
                )
    return by_name


def _resource_index(modules: list) -> tuple[set[str], dict[str, str]]:
    """Return ``(declared_var_atomic_names, resource_primitive_base_types)``."""
    declared_slots: set[str] = set()
    base_types: dict[str, str] = {}
    for module in modules:
        if not isinstance(module, dict):
            continue
        mname = str(module.get("name") or "")
        for res in module.get("resources", []) or []:
            if not isinstance(res, dict) or not res.get("name"):
                continue
            rname = str(res["name"])
            fqn = f"{mname}::{rname}" if mname else rname
            if res.get("kind") == "var" or res.get("type") in VALUE_TYPES:
                declared_slots.add(rname)
                declared_slots.add(fqn)
            base = res.get("base")
            if isinstance(base, str) and base in ("Int", "Bool", "Float", "String"):
                base_types[rname] = base
                base_types[fqn] = base
            elif isinstance(base, dict) and "Int" in base:
                base_types[rname] = "Int"
                base_types[fqn] = "Int"
    return declared_slots, base_types


def _fix_fqn(name: Any, module_name: str | None, fn_fqns: dict[str, list[str]]) -> Any:
    if not isinstance(name, str) or not name or "::" in name:
        return name
    candidates = fn_fqns.get(name) or []
    if len(candidates) == 1:
        return candidates[0]
    if module_name:
        return f"{module_name}::{name}"
    return name


def _normalize_locals(locals_: Any, function: dict, records: list[dict], location: str) -> None:
    if not isinstance(locals_, list):
        return
    changed = False
    fixed = []
    for i, item in enumerate(locals_):
        if isinstance(item, str):
            fixed.append({"name": item, "type": DEFAULT_PARAM_TYPE})
            records.append({
                "rule": "local_string",
                "location": f"{location}/{i}",
                "from": item,
                "to": {"name": item, "type": DEFAULT_PARAM_TYPE},
            })
            changed = True
        elif isinstance(item, dict) and item.get("name") and "type" not in item:
            new = dict(item)
            new["type"] = DEFAULT_PARAM_TYPE
            fixed.append(new)
            records.append({
                "rule": "local_missing_type",
                "location": f"{location}/{i}",
                "to": DEFAULT_PARAM_TYPE,
            })
            changed = True
        else:
            fixed.append(item)
    if changed:
        function["locals"] = fixed


def _normalize_params(params: Any, function: dict, records: list[dict], location: str) -> None:
    if not isinstance(params, list):
        return
    changed = False
    fixed = []
    for i, param in enumerate(params):
        if isinstance(param, str):
            fixed.append({"name": param, "type": DEFAULT_PARAM_TYPE})
            records.append({
                "rule": "param_string",
                "location": f"{location}/{i}",
                "from": param,
                "to": {"name": param, "type": DEFAULT_PARAM_TYPE},
            })
            changed = True
        elif isinstance(param, dict) and param.get("name") and "type" not in param:
            new = dict(param)
            new["type"] = DEFAULT_PARAM_TYPE
            fixed.append(new)
            records.append({
                "rule": "param_missing_type",
                "location": f"{location}/{i}",
                "to": DEFAULT_PARAM_TYPE,
            })
            changed = True
        elif isinstance(param, dict) and "type" in param:
            new = dict(param)
            canon, was = _canonical_type(new["type"])
            if was:
                new["type"] = canon
                records.append({
                    "rule": "param_type",
                    "location": f"{location}/{i}",
                    "from": param["type"],
                    "to": canon,
                })
                changed = True
            fixed.append(new)
        else:
            fixed.append(param)
    if changed:
        function["params"] = fixed


def _normalize_op_dict(
    stmt: dict,
    *,
    module_name: str | None,
    module_idx: int,
    fn_idx: int,
    fn_name: Any,
    stmt_idx: int,
    sid: str,
    fn_fqns: dict[str, list[str]],
    records: list[dict],
    sid_issues: list[dict],
    strict_arrays: bool,
    slot_candidates: dict[str, str],
    declared_slots: set[str],
    res_base_types: dict[str, str],
) -> None:
    kind = str(stmt.get("kind", ""))
    for (alias_kind, bad), right in FIELD_ALIASES.items():
        if kind == alias_kind and bad in stmt and right not in stmt:
            stmt[right] = stmt.pop(bad)
            records.append({
                "rule": "field_alias",
                "function": fn_name,
                "sid": sid,
                "from": bad,
                "to": right,
            })

    if kind == "seq_hole":
        updates = stmt.get("updates_modeled")
        if isinstance(updates, list):
            cleaned_updates = []
            for upd in updates:
                if not isinstance(upd, dict):
                    continue
                if "target" not in upd:
                    for alias_k in ("var", "resource"):
                        if alias_k in upd:
                            upd["target"] = upd.pop(alias_k)
                            records.append({
                                "rule": "modeled_update_alias",
                                "function": fn_name,
                                "sid": sid,
                                "from": alias_k,
                                "to": "target",
                            })
                            break
                if "expr" not in upd and "value" in upd:
                    upd["expr"] = upd.pop("value")
                    records.append({
                        "rule": "modeled_update_alias",
                        "function": fn_name,
                        "sid": sid,
                        "from": "value",
                        "to": "expr",
                    })
                for extra_k in [k for k in list(upd.keys()) if k not in ALLOWED_MODELED_UPDATE_FIELDS]:
                    upd.pop(extra_k, None)
                    records.append({
                        "rule": "drop_modeled_update_field",
                        "function": fn_name,
                        "sid": sid,
                        "field": extra_k,
                    })
                if isinstance(upd.get("target"), str) and isinstance(upd.get("expr"), str):
                    cleaned_updates.append(upd)
            stmt["updates_modeled"] = cleaned_updates

    for ffield in FUNC_FIELDS.get(kind, ()):
        value = stmt.get(ffield)
        if isinstance(value, list):
            for i, item in enumerate(value):
                fixed = _fix_fqn(item, module_name, fn_fqns)
                if fixed != item:
                    value[i] = fixed
                    records.append({
                        "rule": "fqn_prefix",
                        "function": fn_name,
                        "sid": sid,
                        "field": ffield,
                        "from": item,
                        "to": fixed,
                    })
        else:
            fixed = _fix_fqn(value, module_name, fn_fqns)
            if fixed != value:
                stmt[ffield] = fixed
                records.append({
                    "rule": "fqn_prefix",
                    "function": fn_name,
                    "sid": sid,
                    "field": ffield,
                    "from": value,
                    "to": fixed,
                })

    dst_field = None
    inferred_local_ty = DEFAULT_PARAM_TYPE
    if kind == "assign_local":
        dst_field = "target"
    elif kind in ("read_shared", "atomic_load", "atomic_cas", "channel_recv", "call"):
        dst_field = "dst"
        ref_key = stmt.get("channel") if kind == "channel_recv" else stmt.get("resource")
        if isinstance(ref_key, str):
            stripped_ref = _strip_module_prefix(ref_key, module_name)
            inferred_local_ty = (
                res_base_types.get(ref_key)
                or res_base_types.get(stripped_ref)
                or DEFAULT_PARAM_TYPE
            )

    if dst_field and isinstance(stmt.get(dst_field), str):
        slot = stmt[dst_field].strip()
        if slot and slot != "_" and "::" not in slot and slot not in declared_slots:
            slot_candidates.setdefault(slot, inferred_local_ty)

    for field in SCALAR_FIELDS:
        if field not in stmt:
            continue
        value = stmt[field]
        location = _pointer(module_idx, fn_idx, stmt_idx, field)
        if isinstance(value, list):
            if len(value) == 1 and isinstance(value[0], str):
                stmt[field] = value[0]
                records.append({
                    "rule": "array_unwrap",
                    "function": fn_name,
                    "sid": sid,
                    "field": field,
                    "location": location,
                    "to": value[0],
                })
            elif not value and field in DROP_EMPTY_STRING_LIST:
                stmt.pop(field, None)
                records.append({
                    "rule": "drop_empty_field",
                    "function": fn_name,
                    "sid": sid,
                    "field": field,
                    "location": location,
                })
            elif strict_arrays:
                sid_issues.append({
                    "stage": "normalize",
                    "pointer": location,
                    "reason": "expected a string, got an array",
                    "rule": "reject_array_field",
                    "field": field,
                })
            continue
        if (
            isinstance(value, str)
            and field in ("expr", "cond", "value", "expected", "desired")
            and any(tok in value for tok in NON_CIR_TOKENS)
        ):
            if strict_arrays:
                sid_issues.append({
                    "stage": "normalize",
                    "pointer": location,
                    "reason": f"non-cir expression in '{field}'",
                    "rule": "reject_non_cir_type",
                    "field": field,
                })
            continue
        if field in ("expr", "cond", "value", "expected", "desired"):
            new_value, record = _expr_string(value)
            if record:
                stmt[field] = new_value
                record.update({"function": fn_name, "sid": sid, "field": field})
                records.append(record)


def _normalize_structured_stmts(
    stmts: list,
    *,
    module_name: str | None,
    module_idx: int,
    fn_idx: int,
    fn_name: Any,
    fn_fqns: dict[str, list[str]],
    records: list[dict],
    sid_issues: list[dict],
    strict_arrays: bool,
    slot_candidates: dict[str, str],
    declared_slots: set[str],
    res_base_types: dict[str, str],
    id_counter: list[int],
) -> list:
    normalized: list = []
    for idx, raw_item in enumerate(stmts):
        if not isinstance(raw_item, dict):
            continue
        item = raw_item
        kind = str(item.get("kind") or "")
        if not kind and isinstance(item.get("op"), dict):
            item["kind"] = "stmt"
            kind = "stmt"
            records.append({"rule": "scir_default_stmt_kind", "function": fn_name})

        # Unwrapped flat Op written directly inside structured_body -> wrap as StructuredStmt::Stmt.
        if kind in RAW_OP_KINDS and "op" not in item:
            op_dict = dict(item)
            if kind == "seq_hole":
                hole_id = str(op_dict.get("id") or op_dict.pop("id_hole", "") or "")
                if not hole_id:
                    id_counter[0] += 1
                    hole_id = f"h_auto_{id_counter[0]}"
                op_dict["id"] = hole_id
                stmt_id = str(op_dict.pop("sid", "") or f"b_{hole_id}")
            else:
                stmt_id = str(op_dict.pop("id", "") or op_dict.pop("sid", "") or "")
                if not stmt_id:
                    id_counter[0] += 1
                    stmt_id = f"b_auto_{id_counter[0]}"
            stmt_req = op_dict.pop("req", [])
            stmt_ms = op_dict.pop("milestone", None)
            wrapped: dict[str, Any] = {"id": stmt_id, "kind": "stmt", "op": op_dict}
            if stmt_req:
                wrapped["req"] = stmt_req
                if kind == "seq_hole":
                    op_dict["req"] = list(stmt_req)
            if stmt_ms is not None:
                wrapped["milestone"] = stmt_ms
            item = wrapped
            kind = "stmt"
            records.append({"rule": "scir_wrap_flat_op", "function": fn_name, "id": stmt_id})

        if not item.get("id"):
            id_counter[0] += 1
            item["id"] = f"b_auto_{id_counter[0]}"
        item_id = str(item["id"])

        for (alias_kind, bad), right in FIELD_ALIASES.items():
            if kind == alias_kind and bad in item and right not in item:
                item[right] = item.pop(bad)
                records.append({
                    "rule": "scir_field_alias",
                    "function": fn_name,
                    "id": item_id,
                    "from": bad,
                    "to": right,
                })

        if kind == "stmt":
            if "op" not in item and isinstance(item.get("stmt"), dict):
                item["op"] = item.pop("stmt")
            op = item.get("op")
            if isinstance(op, dict):
                # Hoist stray req/milestone from non-seq_hole op onto enclosing StructuredStmt.
                if op.get("kind") != "seq_hole" and "req" in op:
                    extra_req = op.pop("req")
                    if extra_req and not item.get("req"):
                        item["req"] = extra_req
                    records.append({
                        "rule": "scir_hoist_op_req",
                        "function": fn_name,
                        "id": item_id,
                    })
                if "milestone" in op:
                    ms = op.pop("milestone")
                    if ms is not None and "milestone" not in item:
                        item["milestone"] = ms
                _normalize_op_dict(
                    op,
                    module_name=module_name,
                    module_idx=module_idx,
                    fn_idx=fn_idx,
                    fn_name=fn_name,
                    stmt_idx=idx,
                    sid=item_id,
                    fn_fqns=fn_fqns,
                    records=records,
                    sid_issues=sid_issues,
                    strict_arrays=strict_arrays,
                    slot_candidates=slot_candidates,
                    declared_slots=declared_slots,
                    res_base_types=res_base_types,
                )
        elif kind in ("lock_guard", "rwlock_read_guard", "rwlock_write_guard", "while_loop", "while_wait"):
            body = item.get("body")
            if isinstance(body, list):
                item["body"] = _normalize_structured_stmts(
                    body,
                    module_name=module_name,
                    module_idx=module_idx,
                    fn_idx=fn_idx,
                    fn_name=fn_name,
                    fn_fqns=fn_fqns,
                    records=records,
                    sid_issues=sid_issues,
                    strict_arrays=strict_arrays,
                    slot_candidates=slot_candidates,
                    declared_slots=declared_slots,
                    res_base_types=res_base_types,
                    id_counter=id_counter,
                )
        elif kind == "if_else":
            if "then_body" not in item and isinstance(item.get("then"), list):
                item["then_body"] = item.pop("then")
            if "else_body" not in item and isinstance(item.get("else"), list):
                item["else_body"] = item.pop("else")
            if isinstance(item.get("then_body"), list):
                item["then_body"] = _normalize_structured_stmts(
                    item["then_body"],
                    module_name=module_name,
                    module_idx=module_idx,
                    fn_idx=fn_idx,
                    fn_name=fn_name,
                    fn_fqns=fn_fqns,
                    records=records,
                    sid_issues=sid_issues,
                    strict_arrays=strict_arrays,
                    slot_candidates=slot_candidates,
                    declared_slots=declared_slots,
                    res_base_types=res_base_types,
                    id_counter=id_counter,
                )
            if isinstance(item.get("else_body"), list):
                item["else_body"] = _normalize_structured_stmts(
                    item["else_body"],
                    module_name=module_name,
                    module_idx=module_idx,
                    fn_idx=fn_idx,
                    fn_name=fn_name,
                    fn_fqns=fn_fqns,
                    records=records,
                    sid_issues=sid_issues,
                    strict_arrays=strict_arrays,
                    slot_candidates=slot_candidates,
                    declared_slots=declared_slots,
                    res_base_types=res_base_types,
                    id_counter=id_counter,
                )
        normalized.append(item)
    return normalized


def normalize(
    program: dict,
    *,
    strict_arrays: bool = False,
) -> tuple[dict, list[dict], list[dict]]:
    """Return ``(normalized, normalizations, sid_issues)``.

    With ``strict_arrays=True`` a scalar field serialised as a multi-element or
    non-string array is recorded as a rejection issue (with a JSON pointer)
    instead of being silently left for the verifier.
    """
    out = copy.deepcopy(program)
    records: list[dict] = []
    sid_issues: list[dict] = []

    allowed = {"program", "version", "entry", "modules"}
    for key in [k for k in list(out.keys()) if k not in allowed]:
        out.pop(key, None)
        records.append({"rule": "drop_top_level", "field": key})

    if out.get("version") != "3.5.0":
        records.append({"rule": "version", "from": out.get("version"), "to": "3.5.0"})
        out["version"] = "3.5.0"

    if isinstance(out.get("modules"), dict):
        coerced = _as_list(out.get("modules"))
        if coerced is not None:
            out["modules"] = coerced
            records.append({"rule": "collection_map_to_list", "scope": "modules"})
    for mi, module in enumerate(out.get("modules", []) or []):
        if not isinstance(module, dict):
            continue
        for coll in ("resources", "functions", "protection"):
            if isinstance(module.get(coll), dict):
                coerced = _as_list(module[coll])
                if coerced is not None:
                    module[coll] = coerced
                    records.append({
                        "rule": "collection_map_to_list",
                        "scope": coll,
                        "location": _pointer(mi),
                    })
        for fi, function in enumerate(module.get("functions", []) or []):
            if not isinstance(function, dict):
                continue
            stripped = _strip_module_prefix(function.get("name"), module.get("name"))
            if stripped != function.get("name"):
                records.append({
                    "rule": "strip_module_prefix",
                    "location": _pointer(mi, fi),
                    "from": function.get("name"),
                    "to": stripped,
                })
                function["name"] = stripped
            if isinstance(function.get("body"), dict):
                coerced = _as_list(function["body"], name_key="sid")
                if coerced is not None:
                    function["body"] = coerced
                    records.append({
                        "rule": "collection_map_to_list",
                        "scope": "body",
                        "location": _pointer(mi, fi),
                    })

    modules = out.get("modules", []) or []
    fn_fqns = _function_fqns(modules)

    entry = out.get("entry")
    if isinstance(entry, str) and "::" not in entry:
        owner = None
        for m in modules:
            if any(isinstance(f, dict) and f.get("name") == entry for f in m.get("functions", []) or []):
                owner = m.get("name")
                break
        if owner is None and modules:
            owner = modules[0].get("name")
        if owner:
            out["entry"] = f"{owner}::{entry}"
            records.append({"rule": "entry_fqn", "from": entry, "to": out["entry"]})

    # Normalize resources, types, protection first so _resource_index sees canonical fields.
    for module_idx, module in enumerate(modules):
        if not isinstance(module, dict):
            continue
        mname = module.get("name")
        for tdef in module.get("types", []) or []:
            if not isinstance(tdef, dict):
                continue
            if "type" not in tdef and "ty" in tdef:
                tdef["type"] = tdef.pop("ty")
                records.append({"rule": "typedef_alias", "type": tdef.get("name"), "from": "ty", "to": "type"})
            ty_obj = tdef.get("type")
            if isinstance(ty_obj, dict) and isinstance(ty_obj.get("Hole"), dict):
                hole_obj = ty_obj["Hole"]
                if "req" in tdef and not hole_obj.get("req"):
                    hole_obj["req"] = list(tdef["req"]) if isinstance(tdef["req"], list) else [str(tdef["req"])]
                if "description" in tdef and not hole_obj.get("description"):
                    hole_obj["description"] = tdef["description"]
            for extra_k in [k for k in list(tdef.keys()) if k not in ALLOWED_TYPEDEF_FIELDS]:
                tdef.pop(extra_k, None)
                records.append({
                    "rule": "drop_typedef_field",
                    "type": tdef.get("name"),
                    "field": extra_k,
                })

        for res_idx, resource in enumerate(module.get("resources", []) or []):
            if not isinstance(resource, dict):
                continue
            canon_type, type_changed, type_problem = _canonical_resource_type(resource.get("type"))
            if type_changed:
                records.append({
                    "rule": "resource_type",
                    "scope": "resource",
                    "resource": resource.get("name"),
                    "location": f"/modules/{module_idx}/resources/{res_idx}/type",
                    "from": resource.get("type"),
                    "to": canon_type,
                })
                resource["type"] = canon_type
            elif type_problem and strict_arrays:
                sid_issues.append({
                    "stage": "normalize",
                    "pointer": f"/modules/{module_idx}/resources/{res_idx}/type",
                    "reason": f"non-cir resource type '{type_problem}'",
                    "rule": "reject_non_cir_type",
                })
            rtype = resource.get("type")
            if rtype in VALUE_TYPES:
                inferred_kind = "var"
            elif rtype in SYNC_TYPES:
                inferred_kind = "sync"
            else:
                inferred_kind = None
            if inferred_kind and "kind" not in resource:
                resource["kind"] = inferred_kind
                records.append({
                    "rule": "resource_kind",
                    "scope": "resource",
                    "resource": resource.get("name"),
                    "location": _pointer(module_idx),
                    "to": inferred_kind,
                })
            if resource.get("kind") == "sync" and "mode" not in resource:
                resource["mode"] = RESOURCE_SYNC_MODE
                records.append({
                    "rule": "resource_mode",
                    "scope": "resource",
                    "resource": resource.get("name"),
                    "location": _pointer(module_idx),
                    "to": RESOURCE_SYNC_MODE,
                })
            if resource.get("kind") == "sync" and "init" in resource:
                resource.pop("init", None)
                records.append({
                    "rule": "drop_sync_init",
                    "resource": resource.get("name"),
                    "location": _pointer(module_idx),
                })
            if rtype == "Semaphore" and "permits" in resource and "count" not in resource:
                resource["count"] = resource.pop("permits")
                records.append({
                    "rule": "semaphore_permits_to_count",
                    "resource": resource.get("name"),
                    "to": resource["count"],
                })
            if isinstance(resource.get("base"), str):
                canon, _ = _canonical_type(resource["base"])
                if canon in ("Int", "Bool", "Float", "String"):
                    resource["base"] = canon
            if resource.get("kind") == "var" and isinstance(resource.get("init"), str):
                base = resource.get("base")
                if base == "Int":
                    try:
                        resource["init"] = int(resource["init"])
                        records.append({
                            "rule": "init_int",
                            "resource": resource.get("name"),
                            "location": f"/modules/{module_idx}/resources/{res_idx}/init",
                        })
                    except ValueError:
                        pass
                elif base == "Bool" and resource["init"].lower() in ("true", "false"):
                    resource["init"] = resource["init"].lower() == "true"
                    records.append({
                        "rule": "init_bool",
                        "resource": resource.get("name"),
                        "location": f"/modules/{module_idx}/resources/{res_idx}/init",
                    })
            if resource.get("kind") == "var":
                for field in DROP_ON_VALUE_RESOURCE:
                    if field in resource:
                        resource.pop(field)
                        records.append({
                            "rule": "drop_field",
                            "scope": "resource",
                            "resource": resource.get("name"),
                            "field": field,
                        })
            inferred = _infer_base(resource)
            if inferred:
                resource["base"] = inferred["base"]
                records.append(inferred)
            for extra_k in [k for k in list(resource.keys()) if k not in ALLOWED_RESOURCE_FIELDS]:
                resource.pop(extra_k, None)
                records.append({
                    "rule": "drop_resource_field",
                    "resource": resource.get("name"),
                    "field": extra_k,
                })

        for entry in module.get("protection", []) or []:
            if not isinstance(entry, dict):
                continue
            for wrong, right in PROTECTION_ALIASES.items():
                if wrong in entry and right not in entry:
                    entry[right] = entry.pop(wrong)
                    records.append({
                        "rule": "protection_alias",
                        "scope": "protection",
                        "from": wrong,
                        "to": right,
                    })
            for pfield in ("var", "lock"):
                if isinstance(entry.get(pfield), str):
                    stripped = _strip_module_prefix(entry[pfield], mname)
                    if stripped != entry[pfield]:
                        entry[pfield] = stripped
                        records.append({
                            "rule": "strip_protection_prefix",
                            "field": pfield,
                            "to": stripped,
                        })
            for extra_k in [k for k in list(entry.keys()) if k not in ALLOWED_PROTECTION_FIELDS]:
                entry.pop(extra_k, None)
                records.append({
                    "rule": "drop_protection_field",
                    "scope": "protection",
                    "field": extra_k,
                })

    declared_slots, res_base_types = _resource_index(modules)

    for module_idx, module in enumerate(modules):
        if not isinstance(module, dict):
            continue
        mname = module.get("name")
        for fn_idx, function in enumerate(module.get("functions", []) or []):
            if not isinstance(function, dict):
                continue
            if "kind" not in function:
                function["kind"] = "normal"
                records.append({
                    "rule": "function_kind",
                    "function": function.get("name"),
                    "location": _pointer(module_idx, fn_idx),
                })
            _normalize_params(
                function.get("params"),
                function,
                records,
                _pointer(module_idx, fn_idx, None, "params"),
            )
            _normalize_locals(
                function.get("locals"),
                function,
                records,
                _pointer(module_idx, fn_idx, None, "locals"),
            )
            for local in function.get("locals", []) or []:
                if isinstance(local, dict) and "type" in local:
                    canon, changed = _canonical_type(local["type"])
                    if changed:
                        records.append({
                            "rule": "local_type",
                            "function": function.get("name"),
                            "from": local["type"],
                            "to": canon,
                        })
                        local["type"] = canon

            slot_candidates: dict[str, str] = {}

            # Normalize structured_body recursively if present.
            sbody = function.get("structured_body")
            if isinstance(sbody, list) and sbody:
                function["structured_body"] = _normalize_structured_stmts(
                    sbody,
                    module_name=mname,
                    module_idx=module_idx,
                    fn_idx=fn_idx,
                    fn_name=function.get("name"),
                    fn_fqns=fn_fqns,
                    records=records,
                    sid_issues=sid_issues,
                    strict_arrays=strict_arrays,
                    slot_candidates=slot_candidates,
                    declared_slots=declared_slots,
                    res_base_types=res_base_types,
                    id_counter=[0],
                )

            body = function.get("body", []) or []
            for stmt in body:
                if isinstance(stmt, dict) and "kind" not in stmt and "op" in stmt:
                    stmt["kind"] = stmt.pop("op")
                    records.append({
                        "rule": "statement_kind_alias",
                        "function": function.get("name"),
                        "sid": str(stmt.get("sid", "")),
                        "from": "op",
                        "to": "kind",
                    })
            deduped: list = []
            seen_ctrl: dict[tuple, dict] = {}
            for stmt in body:
                if isinstance(stmt, dict) and stmt.get("kind") in ("spawn", "join", "scope"):
                    key = (
                        stmt.get("kind"),
                        stmt.get("func"),
                        stmt.get("handle"),
                        tuple(stmt.get("funcs") or []),
                    )
                    if key in seen_ctrl:
                        prev = seen_ctrl[key]
                        new_is_label = str(stmt.get("sid", "")).startswith("L")
                        prev_is_label = str(prev.get("sid", "")).startswith("L")
                        if new_is_label and not prev_is_label:
                            deduped[deduped.index(prev)] = stmt
                            seen_ctrl[key] = stmt
                        records.append({
                            "rule": "dedup_statement",
                            "function": function.get("name"),
                            "kept": (stmt if new_is_label else prev).get("sid"),
                            "dropped": (prev if new_is_label else stmt).get("sid"),
                        })
                        continue
                    seen_ctrl[key] = stmt
                deduped.append(stmt)
            body = deduped
            function["body"] = body

            sid_map: dict[str, str] = {}
            used = {str(s.get("sid")) for s in body if SID_RE.match(str(s.get("sid", "")))}
            n = 1
            for stmt in body:
                sid = stmt.get("sid")
                if sid is None or not SID_RE.match(str(sid)):
                    while f"s{n}" in used:
                        n += 1
                    new = f"s{n}"
                    used.add(new)
                    n += 1
                    if sid is not None:
                        sid_map[str(sid)] = new
                    stmt["sid"] = new
                    records.append({
                        "rule": "sid_rename",
                        "function": function.get("name"),
                        "from": sid,
                        "to": new,
                    })
            if sid_map:
                for stmt in body:
                    target = stmt.get("target")
                    if isinstance(target, str) and target in sid_map:
                        stmt["target"] = sid_map[target]
                    if stmt.get("kind") == "branch":
                        for key in ("then", "else"):
                            if isinstance(stmt.get(key), str) and stmt[key] in sid_map:
                                stmt[key] = sid_map[stmt[key]]
                    if stmt.get("kind") == "switch":
                        cases = stmt.get("cases") or {}
                        for k, v in list(cases.items()):
                            if isinstance(v, str) and v in sid_map:
                                cases[k] = sid_map[v]
                        if isinstance(stmt.get("default"), str) and stmt["default"] in sid_map:
                            stmt["default"] = sid_map[stmt["default"]]
            for stmt_idx, stmt in enumerate(body):
                if not isinstance(stmt, dict):
                    continue
                _normalize_op_dict(
                    stmt,
                    module_name=mname,
                    module_idx=module_idx,
                    fn_idx=fn_idx,
                    fn_name=function.get("name"),
                    stmt_idx=stmt_idx,
                    sid=str(stmt.get("sid", "")),
                    fn_fqns=fn_fqns,
                    records=records,
                    sid_issues=sid_issues,
                    strict_arrays=strict_arrays,
                    slot_candidates=slot_candidates,
                    declared_slots=declared_slots,
                    res_base_types=res_base_types,
                )

            param_names = {
                p.get("name") for p in (function.get("params") or []) if isinstance(p, dict)
            }
            declared = {
                l.get("name") for l in (function.get("locals") or []) if isinstance(l, dict)
            } | param_names
            new_locals = [
                {"name": name, "type": slot_candidates[name]}
                for name in sorted(slot_candidates)
                if name not in declared
            ]
            if new_locals:
                function.setdefault("locals", [])
                function["locals"].extend(new_locals)
                records.append({
                    "rule": "add_local",
                    "function": function.get("name"),
                    "names": [l["name"] for l in new_locals],
                })

            mod_res_names = {
                str(r.get("name"))
                for r in (module.get("resources") or [])
                if isinstance(r, dict) and r.get("name")
            }
            req_block = module.get("requires")
            if isinstance(req_block, dict):
                for rr in (req_block.get("resources") or []):
                    mod_res_names.add(str(rr))
                    if isinstance(rr, str) and "::" in rr:
                        mod_res_names.add(rr.split("::", 1)[-1])
            fn_local_names = (declared | set(slot_candidates.keys())) - mod_res_names - declared_slots
            if fn_local_names:
                _prune_local_footprints_in_fn(
                    function=function,
                    fn_local_names=fn_local_names,
                    mod_res_names=mod_res_names,
                    module_name=mname,
                    records=records,
                )
    _sanitize_all_modeled_updates(out, records)
    return out, records, sid_issues


def _sanitize_all_modeled_updates(node: Any, records: list[dict]) -> None:
    """Recursively normalize any ``updates_modeled`` array regardless of nesting structure."""
    if isinstance(node, list):
        for elem in node:
            _sanitize_all_modeled_updates(elem, records)
        return
    if not isinstance(node, dict):
        return
    updates = node.get("updates_modeled")
    if isinstance(updates, list):
        cleaned: list[dict[str, Any]] = []
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            if "target" not in upd:
                for alias_k in ("var", "resource", "name", "field"):
                    if alias_k in upd:
                        upd["target"] = upd.pop(alias_k)
                        records.append({"rule": "modeled_update_alias", "from": alias_k, "to": "target"})
                        break
            if "expr" not in upd and "value" in upd:
                upd["expr"] = upd.pop("value")
                records.append({"rule": "modeled_update_alias", "from": "value", "to": "expr"})
            for extra_k in [k for k in list(upd.keys()) if k not in ALLOWED_MODELED_UPDATE_FIELDS]:
                upd.pop(extra_k, None)
                records.append({"rule": "drop_modeled_update_field", "field": extra_k})
            if isinstance(upd.get("target"), str) and isinstance(upd.get("expr"), str):
                cleaned.append(upd)
        node["updates_modeled"] = cleaned
    for val in node.values():
        if isinstance(val, (dict, list)):
            _sanitize_all_modeled_updates(val, records)


def _prune_local_footprints_in_fn(
    *,
    function: dict[str, Any],
    fn_local_names: set[str],
    mod_res_names: set[str],
    module_name: str | None,
    records: list[dict],
) -> None:
    """Drop function-local identifiers from ``seq_hole`` shared-resource footprints."""
    fn_name = function.get("name")

    def _is_local_only(entry: Any) -> bool:
        if not isinstance(entry, str):
            return False
        raw = entry.strip()
        short = _strip_module_prefix(raw, module_name)
        return (raw in fn_local_names or short in fn_local_names) and (
            raw not in mod_res_names and short not in mod_res_names
        )

    def _clean_op(op: dict[str, Any]) -> None:
        if op.get("kind") != "seq_hole":
            return
        for key in ("reads", "writes"):
            vals = op.get(key)
            if isinstance(vals, list):
                kept = [v for v in vals if not _is_local_only(v)]
                if len(kept) != len(vals):
                    op[key] = kept
                    records.append({
                        "rule": "prune_local_seq_hole_footprint",
                        "function": fn_name,
                        "field": key,
                    })
        upds = op.get("updates_modeled")
        if isinstance(upds, list):
            kept_upds = [
                u for u in upds
                if not (isinstance(u, dict) and _is_local_only(u.get("target")))
            ]
            if len(kept_upds) != len(upds):
                op["updates_modeled"] = kept_upds
                records.append({
                    "rule": "prune_local_seq_hole_footprint",
                    "function": fn_name,
                    "field": "updates_modeled",
                })

    def _walk_structured(items: Any) -> None:
        if not isinstance(items, list):
            return
        for st in items:
            if not isinstance(st, dict):
                continue
            if st.get("kind") == "stmt" and isinstance(st.get("op"), dict):
                _clean_op(st["op"])
            for sub_key in ("body", "then_body", "else_body"):
                if isinstance(st.get(sub_key), list):
                    _walk_structured(st[sub_key])

    _walk_structured(function.get("structured_body"))
    for st in function.get("body", []) or []:
        if isinstance(st, dict):
            _clean_op(st)

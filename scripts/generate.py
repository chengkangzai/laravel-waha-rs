#!/usr/bin/env python3
"""Generate a typed WAHA client from the WAHA OpenAPI spec.

Usage:
    python3 scripts/generate.py go   openapi/waha.openapi.json .
    python3 scripts/generate.py rust openapi/waha.openapi.json src

The same script lives in laravel-waha-go and laravel-waha-rs. Keep both
copies identical so the two SDKs expose the same operations and models.

Conventions shared by both languages:
- Deprecated operations are skipped.
- Operations are grouped by their first tag (emoji stripped), e.g. Chatting.
- A `session` path parameter, query parameter or body field is filled from
  the client's session when left empty, so callers rarely pass it.
- oneOf/anyOf schemas become an untyped JSON value.
"""

import json
import keyword
import re
import subprocess
import sys
from collections import Counter, OrderedDict

HTTP_METHODS = ("get", "post", "put", "patch", "delete")

GO_INITIALISMS = {"id": "ID", "url": "URL", "api": "API", "http": "HTTP", "json": "JSON",
                  "lid": "LID", "qr": "QR", "pn": "PN", "jid": "JID", "mcp": "MCP", "cpu": "CPU"}

RUST_KEYWORDS = {"as", "break", "const", "continue", "crate", "else", "enum", "extern", "false",
                 "fn", "for", "if", "impl", "in", "let", "loop", "match", "mod", "move", "mut",
                 "pub", "ref", "return", "self", "Self", "static", "struct", "super", "trait",
                 "true", "type", "unsafe", "use", "where", "while", "async", "await", "dyn",
                 "abstract", "become", "box", "do", "final", "macro", "override", "priv",
                 "typeof", "unsized", "virtual", "yield", "try", "gen"}


# --------------------------------------------------------------------------
# Naming helpers
# --------------------------------------------------------------------------

def words(name):
    """Split camelCase, snake_case, dotted and spaced names into lowercase words."""
    name = re.sub(r"[^A-Za-z0-9]+", " ", name)
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", name)
    return [w.lower() for w in name.split() if w]


def pascal(name, initialisms=False):
    out = []
    for w in words(name):
        if initialisms and w in GO_INITIALISMS:
            out.append(GO_INITIALISMS[w])
        else:
            out.append(w[:1].upper() + w[1:])
    result = "".join(out) or "Value"
    if result[0].isdigit():
        result = "N" + result
    return result


def snake(name):
    result = "_".join(words(name)) or "value"
    if result[0].isdigit():
        result = "n" + result
    return result


def go_ident(name):
    return pascal(name, initialisms=True)


def go_param(name):
    ws = words(name) or ["value"]
    ident = ws[0] + "".join(GO_INITIALISMS.get(w, w[:1].upper() + w[1:]) for w in ws[1:])
    if keyword.iskeyword(ident) or ident in {"type", "func", "range", "map", "chan", "go",
                                               "select", "interface", "package", "var",
                                               "default", "case", "fallthrough", "defer",
                                               "const", "struct", "switch", "ctx", "c", "s"}:
        ident += "Value"
    return ident


def rust_field(name):
    ident = snake(name)
    if ident in RUST_KEYWORDS:
        ident += "_"
    return ident


def tag_group(tag):
    return pascal(re.sub(r"^[^A-Za-z]+", "", tag))


def doc_lines(text, width=96):
    if not text:
        return []
    text = re.sub(r"<[^>]+>", "", str(text)).strip()
    lines = []
    for para in text.splitlines():
        para = para.strip()
        while len(para) > width:
            cut = para.rfind(" ", 0, width)
            if cut <= 0:
                cut = width
            lines.append(para[:cut])
            para = para[cut:].strip()
        lines.append(para)
    while lines and not lines[-1]:
        lines.pop()
    return lines


# --------------------------------------------------------------------------
# Intermediate representation
# --------------------------------------------------------------------------
# A type is one of:
#   ("string",) ("bool",) ("number",) ("integer",) ("any",) ("object_any",) ("bytes",)
#   ("ref", Name) ("array", type)

class Field:
    def __init__(self, json_name, typ, required, description):
        self.json_name = json_name
        self.typ = typ
        self.required = required
        self.description = description


class Model:
    def __init__(self, name, description):
        self.name = name
        self.description = description
        self.fields = []


# Names the hand-written code in both SDKs uses. A WAHA schema with one of
# these names gets a "Waha" prefix, e.g. the Channel schema becomes WahaChannel.
RESERVED_NAMES = {"Channel", "Client", "Config", "Connection", "Message", "Notifiable", "Waha",
                  "Error", "Result", "Ptr", "New", "From", "ChatID", "WahaServiceProvider",
                  "WahaConfig", "WahaConnections", "WahaMessage", "WahaChannel", "Section",
                  "Method"}


def model_name(raw):
    name = pascal(raw)
    return "Waha" + name if name in RESERVED_NAMES else name


class Spec:
    def __init__(self, raw):
        self.raw = raw
        self.schemas = raw["components"]["schemas"]
        self.models = OrderedDict()
        self.operations = []

    # ---- schemas -------------------------------------------------------

    def ref_name(self, ref):
        return model_name(ref.split("/")[-1])

    def resolve_type(self, schema, context):
        """Turn a schema into an IR type, emitting inline models under `context`."""
        if not schema:
            return ("any",)
        if "$ref" in schema:
            name = self.ref_name(schema["$ref"])
            self.ensure_model(schema["$ref"].split("/")[-1])
            return ("ref", name)
        if "allOf" in schema:
            parts = schema["allOf"]
            if len(parts) == 1:
                return self.resolve_type(parts[0], context)
            return self.inline_model(self.merge_all_of(parts), context)
        if "oneOf" in schema or "anyOf" in schema:
            return ("any",)
        t = schema.get("type")
        if isinstance(t, list):
            t = next((x for x in t if x != "null"), None)
        if t == "string":
            if schema.get("format") == "binary":
                return ("bytes",)
            return ("string",)
        if t == "boolean":
            return ("bool",)
        if t == "integer":
            return ("integer",)
        if t == "number":
            return ("number",)
        if t == "array":
            return ("array", self.resolve_type(schema.get("items", {}), context + "Item"))
        if t == "object" or "properties" in schema:
            if schema.get("properties"):
                return self.inline_model(schema, context)
            return ("object_any",)
        if "enum" in schema:
            return ("string",)
        return ("any",)

    def merge_all_of(self, parts):
        merged = {"type": "object", "properties": OrderedDict(), "required": []}
        for part in parts:
            if "$ref" in part:
                part = self.schemas[part["$ref"].split("/")[-1]]
            if "allOf" in part:
                part = self.merge_all_of(part["allOf"])
            merged["properties"].update(part.get("properties", {}))
            merged["required"] += part.get("required", [])
        return merged

    def inline_model(self, schema, context):
        name = model_name(context)
        if name not in self.models:
            self.build_model(name, schema)
        return ("ref", name)

    def ensure_model(self, raw_name):
        name = model_name(raw_name)
        if name in self.models:
            return
        schema = self.schemas[raw_name]
        if "allOf" in schema:
            schema = self.merge_all_of(schema["allOf"])
        if not schema.get("properties"):
            # Enums and free-form objects become aliases.
            scalar = {k: v for k, v in schema.items() if k != "properties"}
            typ = ("object_any",) if schema.get("type") == "object" else self.resolve_type(scalar, name)
            self.models[name] = ("alias", typ, schema.get("description"))
            return
        self.build_model(name, schema)

    def build_model(self, name, schema):
        model = Model(name, schema.get("description"))
        self.models[name] = model  # register first: schemas can be recursive
        required = set(schema.get("required", []))
        for json_name, prop in schema.get("properties", {}).items():
            typ = self.resolve_type(prop, name + pascal(json_name))
            nullable = prop.get("nullable", False)
            model.fields.append(Field(json_name, typ, json_name in required and not nullable,
                                      prop.get("description")))

    # ---- operations ----------------------------------------------------

    def build_operations(self):
        for path, item in self.raw["paths"].items():
            for method in HTTP_METHODS:
                op = item.get(method)
                if not op:
                    continue
                op_id = op["operationId"]
                if op.get("deprecated") or re.search(r"DEPR[EA]CATED", op_id):
                    continue
                controller, _, action = op_id.partition("_")
                self.operations.append({
                    "path": path, "method": method.upper(), "op": op,
                    "group": tag_group(op.get("tags", ["Misc"])[0]),
                    "action": action, "controller": controller.replace("Controller", ""),
                })

        # Disambiguate method names within a group.
        per_group = Counter((o["group"], o["action"]) for o in self.operations)
        for o in self.operations:
            if per_group[(o["group"], o["action"])] > 1:
                o["name"] = pascal(o["controller"] + " " + o["action"])
            else:
                o["name"] = pascal(o["action"])

        for o in self.operations:
            op = o["op"]
            o["summary"] = op.get("summary") or ""
            o["description"] = op.get("description") or ""
            o["path_params"] = [p["name"] for p in op.get("parameters", []) if p["in"] == "path"]
            o["query"] = []
            for p in op.get("parameters", []):
                if p["in"] != "query":
                    continue
                schema = p.get("schema", {})
                t = schema.get("type")
                if t == "number" or t == "integer":
                    typ = ("integer",)
                elif t == "boolean":
                    typ = ("bool",)
                elif t == "array":
                    typ = ("array", ("string",))
                else:
                    typ = ("string",)
                o["query"].append({"name": p["name"], "type": typ,
                                   "description": p.get("description")})
            body = op.get("requestBody", {}).get("content", {}).get("application/json")
            o["body"] = self.resolve_type(body["schema"], o["group"] + o["name"] + "Request") if body else None
            o["body_has_session"] = False
            if o["body"] and o["body"][0] == "ref":
                model = self.models.get(o["body"][1])
                if isinstance(model, Model):
                    session = next((f for f in model.fields
                                    if f.json_name == "session" and f.typ == ("string",)), None)
                    o["body_has_session"] = session is not None
                    o["body_session_required"] = bool(session and session.required)
            o["response"] = self.response_type(o)
            if o["query"]:
                params_name = o["group"] + o["name"] + "Params"
                o["params_model"] = params_name

    def response_type(self, o):
        responses = o["op"].get("responses", {})
        for code in sorted(responses):
            if not code.startswith("2"):
                continue
            content = responses[code].get("content", {})
            if not content:
                continue
            ct, media = next(iter(content.items()))
            if ct != "application/json":
                o["response_ct"] = ct
                return ("bytes",)
            return self.resolve_type(media.get("schema", {}), o["group"] + o["name"] + "Response")
        # The spec doesn't describe the body, but WAHA often sends one anyway:
        # return it as untyped JSON (nil/null when the body is empty).
        return ("any",)


# --------------------------------------------------------------------------
# Go emitter
# --------------------------------------------------------------------------

def go_type(t):
    kind = t[0]
    return {
        "string": "string", "bool": "bool", "number": "float64", "integer": "int64",
        "any": "any", "object_any": "map[string]any", "bytes": "[]byte",
    }.get(kind) or ("[]" + go_type(t[1]) if kind == "array" else t[1])


def go_field_type(f):
    base = go_type(f.typ)
    if f.required:
        return base
    if f.typ[0] in ("bool", "number", "integer", "ref"):
        return "*" + base
    return base


def go_comment(lines, indent=""):
    return "".join(f"{indent}// {l}".rstrip() + "\n" for l in lines)


def emit_go(spec, out_dir):
    header = "// Code generated by scripts/generate.py from the WAHA OpenAPI spec. DO NOT EDIT.\n\npackage waha\n\n"

    # ---- models ----
    m = [header]
    for name, model in spec.models.items():
        if isinstance(model, tuple):
            _, typ, desc = model
            m.append(go_comment(doc_lines(desc) or [f"{name} is a WAHA value."]))
            m.append(f"type {name} = {go_type(typ)}\n\n")
            continue
        m.append(go_comment(doc_lines(model.description) or [f"{name} is a WAHA object."]))
        m.append(f"type {name} struct {{\n")
        used = Counter()
        for f in model.fields:
            ident = go_ident(f.json_name)
            used[ident] += 1
            if used[ident] > 1:
                ident += str(used[ident])
            m.append(go_comment(doc_lines(f.description), "\t"))
            tag = f.json_name if f.required else f.json_name + ",omitempty"
            m.append(f"\t{ident} {go_field_type(f)} `json:\"{tag}\"`\n")
        m.append("}\n\n")

    # ---- query param structs ----
    for o in spec.operations:
        if not o["query"]:
            continue
        m.append(f"// {o['params_model']} holds the query parameters of {o['group']}.{o['name']}.\n")
        m.append(f"type {o['params_model']} struct {{\n")
        for q in o["query"]:
            m.append(go_comment(doc_lines(q["description"]), "\t"))
            t = go_type(q["type"])
            if q["type"][0] in ("bool", "integer"):
                t = "*" + t
            m.append(f"\t{go_ident(q['name'])} {t}\n")
        m.append("}\n\n")
        # encoder
        m.append(f"func (p *{o['params_model']}) values(session string) url.Values {{\n\tv := url.Values{{}}\n")
        m.append("\tif p == nil {\n\t\tp = &" + o["params_model"] + "{}\n\t}\n")
        for q in o["query"]:
            ident = go_ident(q["name"])
            name = q["name"]
            kind = q["type"][0]
            if kind == "string":
                if name == "session":
                    m.append(f"\tif p.{ident} == \"\" {{\n\t\tp.{ident} = session\n\t}}\n")
                m.append(f"\tif p.{ident} != \"\" {{\n\t\tv.Set(\"{name}\", p.{ident})\n\t}}\n")
            elif kind == "bool":
                m.append(f"\tif p.{ident} != nil {{\n\t\tv.Set(\"{name}\", strconv.FormatBool(*p.{ident}))\n\t}}\n")
            elif kind == "integer":
                m.append(f"\tif p.{ident} != nil {{\n\t\tv.Set(\"{name}\", strconv.FormatInt(*p.{ident}, 10))\n\t}}\n")
            else:
                m.append(f"\tfor _, item := range p.{ident} {{\n\t\tv.Add(\"{name}\", item)\n\t}}\n")
        m.append("\treturn v\n}\n\n")

    models_src = "".join(m)
    imports = []
    if "url.Values" in models_src:
        imports.append('"net/url"')
    if "strconv." in models_src:
        imports.append('"strconv"')
    if imports:
        models_src = models_src.replace(header, header + "import (\n\t" + "\n\t".join(imports) + "\n)\n\n", 1)
    with open(f"{out_dir}/models_gen.go", "w") as fh:
        fh.write(models_src)

    # ---- operations ----
    groups = OrderedDict()
    for o in spec.operations:
        groups.setdefault(go_ident(o["group"]), []).append(o)

    s = [header, 'import (\n\t"context"\n)\n\n']
    s.append("// services holds one field per WAHA API group.\ntype services struct {\n")
    for g in groups:
        s.append(f"\t// {g} calls the WAHA {g} endpoints.\n\t{g} *{g}Service\n")
    s.append("}\n\nfunc (c *Client) initServices() {\n")
    for g in groups:
        s.append(f"\tc.{g} = &{g}Service{{client: c}}\n")
    s.append("}\n\n")

    for g, ops in groups.items():
        s.append(f"// {g}Service calls the WAHA {g} endpoints.\ntype {g}Service struct {{\n\tclient *Client\n}}\n\n")
        for o in ops:
            args = ["ctx context.Context"]
            pairs = []
            for p in o["path_params"]:
                if p == "session":
                    pairs.append(f'"session", s.client.session')
                else:
                    args.append(f"{go_param(p)} string")
                    pairs.append(f'"{p}", {go_param(p)}')
            if o["body"]:
                args.append(f"body {go_type(o['body'])}")
            if o["query"]:
                args.append(f"params *{o['params_model']}")
            resp = o["response"]
            ret = "error" if resp is None else f"({go_type(resp)}, error)"
            doc = doc_lines(o["summary"]) + ([""] + doc_lines(o["description"]) if o["description"] and o["description"] != o["summary"] else [])
            doc.append("")
            doc.append(f"{o['method']} {o['path']}")
            s.append(f"// {o['name']} — " + doc[0] + "\n" + go_comment(doc[1:]))
            s.append(f"func (s *{g}Service) {o['name']}({', '.join(args)}) {ret} {{\n")
            if o["body_has_session"]:
                s.append("\tif body.Session == \"\" {\n\t\tbody.Session = s.client.session\n\t}\n")
            chain = "s.client.request()"
            if pairs:
                chain += f".URLParameters({', '.join(pairs)})"
            if o["query"]:
                chain += ".Query(params.values(s.client.session))"
            if o["body"]:
                chain += ".JSON(body)"
            if o.get("response_ct"):
                chain += f'.Accept("{o["response_ct"]}")'
            call = f'{chain}.Send(ctx, "{o["method"]}", "{o["path"]}")'
            if resp is None:
                s.append(f"\t_, err := {call}\n\treturn err\n}}\n\n")
            elif resp[0] == "bytes":
                s.append(f"\tres, err := {call}\n\tif err != nil {{\n\t\treturn nil, err\n\t}}\n\treturn res.Body, nil\n}}\n\n")
            else:
                s.append(f"\treturn decode[{go_type(resp)}]({call})\n}}\n\n")
    with open(f"{out_dir}/operations_gen.go", "w") as fh:
        fh.write("".join(s))
    subprocess.run(["gofmt", "-w", f"{out_dir}/models_gen.go", f"{out_dir}/operations_gen.go"], check=True)


# --------------------------------------------------------------------------
# Rust emitter
# --------------------------------------------------------------------------

def rust_type(t):
    kind = t[0]
    return {
        "string": "String", "bool": "bool", "number": "f64", "integer": "i64",
        "any": "serde_json::Value", "object_any": "serde_json::Map<String, serde_json::Value>",
        "bytes": "Vec<u8>",
    }.get(kind) or (f"Vec<{rust_type(t[1])}>" if kind == "array" else t[1])


def rust_doc(lines, indent=""):
    return "".join(f"{indent}/// {l}".rstrip() + "\n" for l in lines)


def emit_rust(spec, out_dir):
    header = "// Code generated by scripts/generate.py from the WAHA OpenAPI spec. DO NOT EDIT.\n#![allow(clippy::all, missing_docs)]\n\n"

    # Models that (transitively) contain themselves must be boxed.
    m = [header, "use serde::{Deserialize, Serialize};\n\n"]
    for name, model in spec.models.items():
        if isinstance(model, tuple):
            _, typ, desc = model
            m.append(rust_doc(doc_lines(desc) or [f"{name} is a WAHA value."]))
            m.append(f"pub type {name} = {rust_type(typ)};\n\n")
            continue
        m.append(rust_doc(doc_lines(model.description) or [f"{name} is a WAHA object."]))
        m.append("#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]\n#[serde(default)]\n")
        m.append(f"pub struct {name} {{\n")
        used = Counter()
        for f in model.fields:
            ident = rust_field(f.json_name)
            used[ident] += 1
            if used[ident] > 1:
                ident += str(used[ident])
            typ = rust_type(f.typ)
            if f.typ == ("ref", name):
                typ = f"Box<{typ}>"
            m.append(rust_doc(doc_lines(f.description), "    "))
            attrs = [f'rename = "{f.json_name}"']
            if f.required:
                attrs.append('deserialize_with = "crate::de::null_default"')
            else:
                typ = f"Option<{typ}>"
                attrs.append('skip_serializing_if = "Option::is_none"')
            m.append(f"    #[serde({', '.join(attrs)})]\n    pub {ident}: {typ},\n")
        m.append("}\n\n")

    for o in spec.operations:
        if not o["query"]:
            continue
        m.append(f"/// Query parameters of `{snake(o['group'])}().{snake(o['name'])}`.\n")
        m.append("#[derive(Debug, Clone, Default, PartialEq, Serialize)]\n")
        m.append(f"pub struct {o['params_model']} {{\n")
        for q in o["query"]:
            m.append(rust_doc(doc_lines(q["description"]), "    "))
            m.append(f"    pub {rust_field(q['name'])}: Option<{rust_type(q['type'])}>,\n")
        m.append("}\n\n")
        session_arg = "session" if any(q["name"] == "session" for q in o["query"]) else "_session"
        m.append(f"impl {o['params_model']} {{\n    pub(crate) fn pairs(&self, {session_arg}: &str) -> Vec<(&'static str, String)> {{\n        let mut pairs = Vec::new();\n")
        for q in o["query"]:
            ident = rust_field(q["name"])
            kind = q["type"][0]
            name = q["name"]
            if name == "session" and kind == "string":
                m.append(f"        pairs.push((\"{name}\", self.{ident}.clone().unwrap_or_else(|| session.to_owned())));\n")
            elif kind == "array":
                m.append(f"        for item in self.{ident}.iter().flatten() {{\n            pairs.push((\"{name}\", item.clone()));\n        }}\n")
            else:
                m.append(f"        if let Some(value) = &self.{ident} {{\n            pairs.push((\"{name}\", value.to_string()));\n        }}\n")
        m.append("        pairs\n    }\n}\n\n")

    with open(f"{out_dir}/models.rs", "w") as fh:
        fh.write("".join(m))

    groups = OrderedDict()
    for o in spec.operations:
        groups.setdefault(o["group"], []).append(o)

    s = [header, "use crate::models::*;\nuse crate::Waha;\n\n"]
    s.append("impl Waha {\n")
    for g in groups:
        s.append(f"    /// The WAHA {g} endpoints.\n    pub fn {snake(g)}(&self) -> {g}<'_> {{\n        {g} {{ waha: self }}\n    }}\n\n")
    s.append("}\n\n")
    for g, ops in groups.items():
        s.append(f"/// The WAHA {g} endpoints. Get one with [`Waha::{snake(g)}`].\n")
        s.append(f"pub struct {g}<'a> {{\n    waha: &'a Waha,\n}}\n\nimpl {g}<'_> {{\n")
        for o in ops:
            args = ["&self"]
            params = []
            for p in o["path_params"]:
                if p == "session":
                    params.append('("session", self.waha.session())')
                else:
                    args.append(f"{rust_field(p)}: &str")
                    params.append(f'("{p}", {rust_field(p)})')
            if o["body"]:
                body_t = rust_type(o["body"])
                mut = "mut " if o["body_has_session"] else ""
                args.append(f"{mut}body: {body_t}")
            if o["query"]:
                args.append(f"params: {o['params_model']}")
            resp = o["response"]
            ret = "crate::Result<()>" if resp is None else f"crate::Result<{rust_type(resp)}>"
            doc = doc_lines(o["summary"]) + ([""] + doc_lines(o["description"]) if o["description"] and o["description"] != o["summary"] else [])
            doc += ["", f"`{o['method']} {o['path']}`"]
            s.append(rust_doc(doc, "    "))
            s.append(f"    pub async fn {rust_field(o['name'])}({', '.join(args)}) -> {ret} {{\n")
            if o["body_has_session"] and o["body_session_required"]:
                s.append("        if body.session.is_empty() {\n            body.session = self.waha.session().to_owned();\n        }\n")
            elif o["body_has_session"]:
                s.append("        if body.session.is_none() {\n            body.session = Some(self.waha.session().to_owned());\n        }\n")
            s.append(f"        let request = self.waha.request(laravel::http::Method::{o['method']}, \"{o['path']}\")?")
            if params:
                s.append(f"\n            .url_parameters([{', '.join(params)}])")
            if o["query"]:
                s.append("\n            .query(params.pairs(self.waha.session()))")
            if o["body"]:
                s.append("\n            .json(&body)")
            if o.get("response_ct"):
                s.append(f'\n            .accept("{o["response_ct"]}")')
            s.append(";\n")
            if resp is None:
                s.append("        request.await?;\n        Ok(())\n    }\n\n")
            elif resp[0] == "bytes":
                s.append("        Ok(request.await?.bytes().to_vec())\n    }\n\n")
            else:
                s.append("        crate::decode(request.await?)\n    }\n\n")
        s.append("}\n\n")
    with open(f"{out_dir}/operations.rs", "w") as fh:
        fh.write("".join(s))
    subprocess.run(["rustfmt", "--edition", "2024", f"{out_dir}/models.rs", f"{out_dir}/operations.rs"], check=True)


def main():
    lang, spec_path, out_dir = sys.argv[1:4]
    with open(spec_path) as fh:
        spec = Spec(json.load(fh))
    spec.build_operations()
    # Make sure every component schema exists, even if no operation uses it.
    for raw_name in spec.schemas:
        spec.ensure_model(raw_name)
    if lang == "go":
        emit_go(spec, out_dir)
    elif lang == "rust":
        emit_rust(spec, out_dir)
    else:
        raise SystemExit(f"unknown language {lang}")
    print(f"{len(spec.operations)} operations, {len(spec.models)} models -> {out_dir}")


if __name__ == "__main__":
    main()

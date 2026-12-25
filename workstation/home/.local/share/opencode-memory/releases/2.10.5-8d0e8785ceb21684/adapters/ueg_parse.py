"""UEG code/structure adapter: the definitions, imports and calls of a file's exact bytes, from tree-sitter.

Reads JSON lines on stdin: {"id": ..., "lang": "python", "b64": "<the file's bytes>"}; writes one JSON line per request:
{"id": ..., "items": [...], "coverage": "parsed" | "partial" | "outline" | "unsupported", "errors": n}. Deterministic: the same bytes and
language give the same items. Byte offsets are into the given bytes. Nothing is read from disk but the grammars.

Grammars are the files libtree_sitter_<lang>.so of one folder (argv[1]), which comes with the release: they are loaded from there
and from nowhere else. (Until 2026-12-13 the language pack loaded them, which fetches a missing one from the internet and runs it:
in a sealed place every parse failed, and elsewhere a new language meant unannounced code from outside.)

Items: {kind, name, path, start, end, line_from, line_to, parent, sig, calls?, module?}
  kind    class | function | method | interface | type | enum | struct | trait | impl | module | variable | key | import
  path    the symbol path inside the file (Outer.inner); a repeated path gets "#2", "#3" in order
  parent  index of the enclosing item, or -1
  sig     the structural signature: kind, name and the parameter list as written (whitespace collapsed)
  calls   names called inside a definition (as written: obj.method or name), for static call relations
  module  for an import: the module named
"""
import base64
import ctypes
import functools
import json
import os
import re
import sys

from tree_sitter import Language, Parser


class NoGrammar(Exception):
    pass


@functools.lru_cache(None)
def parser_of(lang):
    """The parser of a language whose grammar is here; NoGrammar otherwise."""
    at = os.path.join(sys.argv[1], f"libtree_sitter_{lang}.so")
    if not re.fullmatch(r"[a-z_]+", lang) or not os.path.isfile(at):
        raise NoGrammar(lang)
    make = getattr(ctypes.CDLL(at), f"tree_sitter_{lang}")
    make.restype = ctypes.c_void_p
    capsule = ctypes.pythonapi.PyCapsule_New
    capsule.restype, capsule.argtypes = ctypes.py_object, (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p)
    return Parser(Language(capsule(make(), b"tree_sitter.Language", None)))

DEF = {
    "class_definition": "class", "class_declaration": "class", "class_specifier": "class", "class": "class",
    "function_definition": "function", "function_declaration": "function", "function_item": "function", "generator_function_declaration": "function",
    "method_definition": "method", "method_declaration": "method",
    "interface_declaration": "interface", "type_alias_declaration": "type", "type_declaration": "type", "type_spec": "type",
    "enum_declaration": "enum", "enum_item": "enum", "enum_specifier": "enum",
    "struct_item": "struct", "struct_specifier": "struct", "trait_item": "trait", "impl_item": "impl",
    "mod_item": "module", "namespace_definition": "module", "module": None,
}
IMPORT = {"import_statement", "import_from_statement", "import_declaration", "use_declaration", "preproc_include", "import_spec"}
CALL = {"call", "call_expression", "method_invocation", "macro_invocation"}
KEYED = {"json": ("pair",), "yaml": ("block_mapping_pair", "flow_pair"), "toml": ("pair", "table", "table_array_element")}
KEY_LEVELS = 2  # a data file is outlined to this many levels of keys; deeper keys are read when asked for (coverage "outline")
# the records of a list (an array of objects, a YAML sequence) are data, not structure: their keys are not outlined
SEQUENCES = {"array", "block_sequence", "flow_sequence"}
WS = re.compile(r"\s+")


def text(src, node):
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")


def name_of(src, node):
    n = node.child_by_field_name("name")
    if n is not None:
        return text(src, n)
    if node.type == "impl_item":
        t = node.child_by_field_name("type")
        return text(src, t) if t is not None else None
    if node.type in ("function_definition",):  # C/C++: the declarator holds the name
        d = node.child_by_field_name("declarator")
        while d is not None and d.child_by_field_name("declarator") is not None:
            d = d.child_by_field_name("declarator")
        return text(src, d) if d is not None else None
    return None


def arrow_name(src, node):
    """const f = () => {...} / const f = function () {...}: a function named by its declarator."""
    if node.type != "variable_declarator":
        return None
    v = node.child_by_field_name("value")
    if v is not None and v.type in ("arrow_function", "function_expression", "function"):
        n = node.child_by_field_name("name")
        return text(src, n) if n is not None else None
    return None


def parse(lang, src):
    parser = parser_of(lang)
    tree = parser.parse(src)
    items, paths = [], {}
    errors = 0

    def add(kind, name, node, parent, extra=None):
        base = (items[parent]["path"] + "." if parent >= 0 else "") + (name or f"<{kind}>")
        n = paths.get(base, 0) + 1
        paths[base] = n
        params = node.child_by_field_name("parameters")
        item = {
            "kind": kind, "name": name, "path": base if n == 1 else f"{base}#{n}",
            "start": node.start_byte, "end": node.end_byte,
            "line_from": node.start_point[0] + 1, "line_to": node.end_point[0] + 1, "parent": parent,
            "sig": WS.sub(" ", f"{kind} {name or ''}{text(src, params) if params is not None else ''}").strip(),
        }
        if extra:
            item.update(extra)
        items.append(item)
        return len(items) - 1

    def calls_in(node):
        out, stack = [], [node]
        while stack:
            n = stack.pop()
            if n.type in CALL:
                f = n.child_by_field_name("function") or n.child_by_field_name("name") or n.child_by_field_name("macro")
                if f is not None:
                    out.append(WS.sub("", text(src, f))[:120])
            stack.extend(reversed(n.children))
        seen, uniq = set(), []
        for c in out:
            if c not in seen:
                seen.add(c)
                uniq.append(c)
        return uniq[:200]

    keyed = KEYED.get(lang)
    limited = False

    def key_level(parent):
        n = 0
        while parent >= 0:
            n += items[parent]["kind"] == "key"
            parent = items[parent]["parent"]
        return n

    def in_sequence(node):
        p = node.parent
        while p is not None:
            if p.type in SEQUENCES:
                return True
            p = p.parent
        return False

    def walk(node, parent, depth):
        nonlocal errors, limited
        if node.type == "ERROR" or node.is_missing:
            errors += 1
        here = parent
        kind = DEF.get(node.type) if node.is_named else None  # a keyword token ("class") is not a definition
        if kind and node.type != "module":
            if lang in ("typescript", "tsx", "javascript") and node.type == "class":
                kind = "class"
            if kind == "function" and parent >= 0 and items[parent]["kind"] in ("class", "impl", "interface", "trait", "struct"):
                kind = "method"
            here = add(kind, name_of(src, node), node, parent, {"calls": calls_in(node)} if kind in ("function", "method") else None)
        elif arrow_name(src, node):
            here = add("function", arrow_name(src, node), node, parent, {"calls": calls_in(node)})
        elif parent == -1 and node.type == "variable_declarator" and node.child_by_field_name("name") is not None:
            add("variable", text(src, node.child_by_field_name("name")), node, parent)  # a module-level constant or variable
        elif parent == -1 and node.type == "assignment" and node.parent is not None and (
                node.parent.type == "module" or (node.parent.type == "expression_statement" and node.parent.parent is not None and node.parent.parent.type == "module")):
            # a module-level assignment: directly under the module in newer grammars, inside an expression statement in older
            left = node.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                add("variable", text(src, left), node, parent)
        elif node.type in IMPORT:
            mod = (node.child_by_field_name("source") or node.child_by_field_name("module_name") or node.child_by_field_name("path")
                   or node.child_by_field_name("argument") or node.child_by_field_name("name"))
            m = text(src, mod).strip("\"'<>") if mod is not None else WS.sub(" ", text(src, node))[:160]
            add("import", m, node, parent, {"module": m})  # an import is named by what it imports
            return
        elif keyed and node.type in keyed:
            if key_level(parent) >= KEY_LEVELS or in_sequence(node):
                limited = True
                return
            k = node.child_by_field_name("key") or (node.children[1] if node.type in ("table", "table_array_element") and len(node.children) > 1 else None)
            name = text(src, k).strip("\"'[] ") if k is not None else None
            here = add("key", name, node, parent)
        for c in node.children:
            walk(c, here, depth + 1)

    walk(tree.root_node, -1, 0)
    return items, ("partial" if errors else "outline" if limited else "parsed"), errors


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        try:
            items, coverage, errors = parse(req["lang"], base64.b64decode(req["b64"]))
            out = {"id": req["id"], "items": items, "coverage": coverage, "errors": errors}
        except NoGrammar:
            out = {"id": req["id"], "items": [], "coverage": "unsupported", "errors": 0, "error": f"this release has no grammar for {req['lang']}"}
        except Exception as e:  # a parser failure is reported, never hidden
            out = {"id": req["id"], "items": [], "coverage": "failed", "errors": 1, "error": f"{type(e).__name__}: {e}"[:300]}
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()

"""JinjaX-style component tags (``<x-card>``, ``<x-alert>``, ``<x-slot>``).

Templates can invoke reusable Jinja components from ``resources/html/components/``
(or Lila's built-in ``lila/components/``) using HTML-like syntax without imports:

    <x-card title="Summary" class="mb-6">
      <p>Content here</p>
      <x-slot name="footer">
        <x-badge color="green">Active</x-badge>
      </x-slot>
    </x-card>

Props:
- ``prop="literal"`` -> string prop
- ``:prop="expr"``   -> evaluated Python/Jinja expression
- ``flag``           -> boolean ``True``
- HTML attributes (``class``, ``id``, ``style``, ``data-*``, ``aria-*``, ``role``,
  ``target``, ``rel``, ``hx-*``) are collected into ``attrs`` (which exposes
  ``{{ attrs }}`` and ``{{ attrs.merge("default-classes") }}``).
"""

from __future__ import annotations

import html
import re
import weakref
from typing import Any, Dict, List, Optional, Set, Tuple

from jinja2 import TemplateNotFound, meta, pass_context
from jinja2.ext import Extension
from markupsafe import Markup

_PROTECTED_RE = re.compile(
    r"\{#.*?#\}|\{%-?\s*raw\s*-?%\}.*?\{%-?\s*endraw\s*-?%\}|<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>",
    re.DOTALL | re.IGNORECASE,
)

_ATTR_SPAN = r"(?:\s+[^\s=<>\"'/]+(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s<>\"']+))?)*"

_SELF_CLOSING_RE = re.compile(
    rf"<x-([a-zA-Z0-9_.:-]+)({_ATTR_SPAN})\s*/>",
    re.DOTALL,
)

_PAIRED_RE = re.compile(
    rf"<x-(?!slot\b)([a-zA-Z0-9_.:-]+)({_ATTR_SPAN})\s*>"
    r"((?:(?!<x-(?!slot\b)[a-zA-Z0-9_.:-]+).)*?)"
    r"</x-\1\s*>",
    re.DOTALL,
)

_SLOT_RE = re.compile(
    r"<x-slot\s+name=[\"']([a-zA-Z0-9_-]+)[\"']\s*>(.*?)</x-slot\s*>",
    re.DOTALL,
)

_ATTR_RE = re.compile(
    r"""([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?""",
    re.DOTALL,
)

_HTML_ATTR_EXACT = frozenset({"class", "id", "style", "role", "target", "rel", "tabindex", "hidden"})
_HTML_ATTR_PREFIXES = ("data-", "aria-", "hx-")
# Names that are props when the component template uses them (``<x-card
# title="...">``) and plain HTML attributes otherwise (``<x-button title="tip">``).
_PROP_OR_ATTR = frozenset({"title"})
_INTERP_RE = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)
_TEMPLATE_VARS: "weakref.WeakKeyDictionary[Any, Set[str]]" = weakref.WeakKeyDictionary()

_INHERITED_CONTEXT_KEYS = (
    "request",
    "translate",
    "t",
    "lang",
    "ui",
    "public",
    "asset",
    "csrf_token",
    "csrf_input",
    "nonce_attr",
    "csp_nonce",
    "flashes",
    "can",
    "has_role",
    "debug",
    "page_meta",
    "app_url",
)


class _Attrs(dict):
    """Escaped HTML attribute bag passed to components as ``attrs``."""

    def merge(self, default_class: str = "", **defaults: Any) -> "_Attrs":
        merged = _Attrs(self)
        default_cls = str(defaults.pop("class_", "") or default_class or "").strip()
        caller_cls = str(merged.get("class") or "").strip()
        if default_cls and caller_cls:
            merged["class"] = f"{default_cls} {caller_cls}"
        elif default_cls:
            merged["class"] = default_cls
        for k, v in defaults.items():
            attr_name = str(k).rstrip("_").replace("_", "-")
            if attr_name not in merged and v is not None and v is not False:
                merged[attr_name] = v
        return merged

    def __html__(self) -> Markup:
        parts: List[str] = []
        for k, v in self.items():
            if v is None or v is False:
                continue
            name = html.escape(str(k), quote=True)
            if v is True:
                parts.append(f" {name}")
            else:
                parts.append(f' {name}="{html.escape(str(v), quote=True)}"')
        return Markup("".join(parts))

    def __str__(self) -> str:
        return str(self.__html__())


def _is_html_attr(name: str) -> bool:
    low = name.lower()
    return low in _HTML_ATTR_EXACT or low.startswith(_HTML_ATTR_PREFIXES)


def _py_str(value: str) -> str:
    return repr(value)


def _literal_expr(value: str) -> str:
    """Jinja expression for a literal attribute value.

    ``title="Hello {{ user.name }}"`` interpolates like any HTML attribute in a
    Jinja template, compiled to ``('Hello ' ~ (user.name))``.
    """
    if "{{" not in value or "}}" not in value:
        return _py_str(value)
    parts: List[str] = []
    pos = 0
    for m in _INTERP_RE.finditer(value):
        if m.start() > pos:
            parts.append(_py_str(value[pos:m.start()]))
        expr = m.group(1).strip()
        if expr:
            parts.append(f"({expr})")
        pos = m.end()
    if pos < len(value):
        parts.append(_py_str(value[pos:]))
    return "(" + (" ~ ".join(["''"] + parts)) + ")"


def _parse_tag_attrs(raw_attrs: str) -> Tuple[str, str]:
    """Returns ``(props_dict_expr, extra_attrs_dict_expr)`` for Jinja evaluation."""
    props: List[str] = []
    extra: List[str] = []
    for match in _ATTR_RE.finditer(raw_attrs or ""):
        raw_name = match.group(1)
        if not raw_name or raw_name == "/":
            continue
        q_double, q_single, bare = match.group(2), match.group(3), match.group(4)
        has_val = q_double is not None or q_single is not None or bare is not None
        raw_val = q_double if q_double is not None else (q_single if q_single is not None else (bare or ""))

        if raw_name.startswith(":"):
            prop_name = raw_name[1:].replace("-", "_")
            expr = raw_val.strip() or "None"
            target = extra if _is_html_attr(raw_name[1:]) else props
            key = raw_name[1:] if target is extra else prop_name
            target.append(f"{_py_str(key)}: ({expr})")
        elif _is_html_attr(raw_name):
            val_expr = _literal_expr(raw_val) if has_val else "True"
            extra.append(f"{_py_str(raw_name)}: {val_expr}")
        else:
            prop_name = raw_name.replace("-", "_")
            val_expr = _literal_expr(raw_val) if has_val else "True"
            props.append(f"{_py_str(prop_name)}: {val_expr}")

    return "{" + ", ".join(props) + "}", "{" + ", ".join(extra) + "}"


def _pad_newlines(replacement: str, original: str) -> str:
    diff = original.count("\n") - replacement.count("\n")
    if diff > 0:
        return replacement + ("\n" * diff)
    return replacement


def preprocess_components(source: str) -> str:
    """Compiles ``<x-*>`` tags in Jinja templates into ``_lila_component()`` calls."""
    if "<x-" not in source:
        return source

    protected: List[str] = []

    def _stash(match: "re.Match[str]") -> str:
        idx = len(protected)
        protected.append(match.group(0))
        return f"__LILA_COMP_PROT_{idx}__"

    text = _PROTECTED_RE.sub(_stash, source)
    slot_counter = 0

    for _ in range(20):
        changed = False

        def _replace_self(match: "re.Match[str]") -> str:
            nonlocal changed
            changed = True
            name = match.group(1)
            props_expr, extra_expr = _parse_tag_attrs(match.group(2))
            call_expr = f"{{{{ _lila_component({_py_str(name)}, {props_expr}, {extra_expr}) }}}}"
            return _pad_newlines(call_expr, match.group(0))

        text = _SELF_CLOSING_RE.sub(_replace_self, text)

        def _replace_paired(match: "re.Match[str]") -> str:
            nonlocal changed, slot_counter
            changed = True
            name = match.group(1)
            inner = match.group(3)
            props_expr, extra_expr = _parse_tag_attrs(match.group(2))
            slot_sets: List[str] = []
            slot_entries: List[str] = []

            def _extract_slot(sm: "re.Match[str]") -> str:
                nonlocal slot_counter
                sname = sm.group(1)
                sbody = sm.group(2)
                var = f"__lila_slot_{slot_counter}"
                slot_counter += 1
                slot_sets.append(f"{{% set {var} %}}{sbody}{{% endset %}}")
                slot_entries.append(f"{_py_str(sname)}: {var}")
                return "\n" * sm.group(0).count("\n")

            body = _SLOT_RE.sub(_extract_slot, inner)
            slots_expr = "{" + ", ".join(slot_entries) + "}"
            prefix = "".join(slot_sets)
            return (
                f"{prefix}{{% call _lila_component({_py_str(name)}, {props_expr}, {extra_expr}, {slots_expr}) %}}"
                f"{body}"
                f"{{% endcall %}}"
            )

        text = _PAIRED_RE.sub(_replace_paired, text)
        if not changed:
            break

    for idx, original in enumerate(protected):
        text = text.replace(f"__LILA_COMP_PROT_{idx}__", original)
    return text


class LilaComponentExtension(Extension):
    """Jinja2 extension preprocessing ``<x-*>`` component tags."""

    def preprocess(self, source: str, name: Optional[str], filename: Optional[str] = None) -> str:
        return preprocess_components(source)


def _component_candidates(name: str) -> List[str]:
    clean = str(name or "").strip().strip("/").replace(".", "/")
    if not clean or ".." in clean:
        raise ValueError(f"Invalid component name: {name!r}")
    names = [clean]
    if "-" in clean:
        names.append(clean.replace("-", "_"))
    candidates: List[str] = []
    for item in names:
        candidates.extend([
            f"components/{item}.jinja",
            f"components/{item}.html",
            f"components/{item}/index.jinja",
            f"lila/components/{item}.jinja",
        ])
    return candidates


def _template_variables(env: Any, tmpl: Any) -> Set[str]:
    """Undeclared variables a component template reads (cached per template)."""
    try:
        cached = _TEMPLATE_VARS.get(tmpl)
    except TypeError:
        cached = None
    if cached is not None:
        return cached
    names: Set[str] = set()
    try:
        source = env.loader.get_source(env, tmpl.name)[0]
        names = set(meta.find_undeclared_variables(env.parse(source)))
    except Exception:
        names = set(_PROP_OR_ATTR)  # unknown: keep the v2.2.8 prop behaviour
    try:
        _TEMPLATE_VARS[tmpl] = names
    except TypeError:
        pass
    return names


@pass_context
def render_component(
    ctx: Any,
    name: str,
    props: Optional[Dict[str, Any]] = None,
    extra_attrs: Optional[Dict[str, Any]] = None,
    slots: Optional[Dict[str, Any]] = None,
    caller: Any = None,
) -> Markup:
    """Renders a JinjaX-style component template with props, attrs and slots."""
    env = ctx.environment
    tmpl = None
    for candidate in _component_candidates(name):
        try:
            tmpl = env.get_template(candidate)
            break
        except TemplateNotFound:
            continue
    if tmpl is None:
        raise TemplateNotFound(f"Component '{name}' not found in components/ or lila/components/")

    props = dict(props or {})
    extra_attrs = dict(extra_attrs or {})
    ambiguous = [k for k in props if k in _PROP_OR_ATTR]
    if ambiguous:
        used = _template_variables(env, tmpl)
        for key in ambiguous:
            if key not in used:
                extra_attrs.setdefault(key, props.pop(key))

    comp_ctx: Dict[str, Any] = {}
    for key in _INHERITED_CONTEXT_KEYS:
        if key in ctx:
            comp_ctx[key] = ctx[key]
    comp_ctx.update(props)
    comp_ctx["props"] = dict(props)
    comp_ctx["attrs"] = _Attrs(extra_attrs)
    comp_ctx["slot"] = Markup(caller()) if caller is not None else Markup("")
    comp_ctx["slots"] = {k: Markup(v) for k, v in (slots or {}).items()}
    return Markup(tmpl.render(comp_ctx))


@pass_context
def component(
    ctx: Any,
    name: str,
    slot: Any = "",
    slots: Optional[Dict[str, Any]] = None,
    attrs: Optional[Dict[str, Any]] = None,
    **props: Any,
) -> Markup:
    """Programmatic component helper: ``{{ component("card", title="Hi", slot="Body") }}``."""
    return render_component(
        ctx,
        name,
        props=props,
        extra_attrs=attrs,
        slots=slots,
        caller=(lambda: slot) if slot else None,
    )

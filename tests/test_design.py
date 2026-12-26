"""The look shared by the Jinja pages and the React kit: one palette, one set of icons, no broken pieces."""
import glob
import os
import re
import unittest

from jinja2 import ChoiceLoader, DictLoader

from lila.core import templates as tpl
from lila.core.icons import ICONS, icon

ROOT = os.path.join(os.path.dirname(__file__), "..", "lila")
KIT = os.path.join(ROOT, "resources", "react_scaffold", "common", "resources", "react", "components", "ui")


def _read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as fh:
        return fh.read()


def _palette(css):
    """Every ``--name: value`` of the base, by block (light, dark)."""
    light = re.search(r":root \{(.*?)\}", css, re.S).group(1)
    dark = re.search(r':root\[data-theme="dark"\] \{(.*?)\}', css, re.S).group(1)
    return [dict(re.findall(r"(--[\w-]+):\s*([^;]+);", block)) for block in (light, dark)]


def _luminance(color):
    channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    x, y = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (x + 0.05) / (y + 0.05)


class PaletteTests(unittest.TestCase):
    def test_jinja_and_react_share_the_palette(self):
        self.assertEqual(
            _palette(_read(ROOT, "resources", "html", "lila", "tailwind.jinja")), _palette(_read(KIT, "ui.css"))
        )

    def test_text_is_readable_in_both_themes(self):
        light, dark = _palette(_read(KIT, "ui.css"))
        for colors in (light, {**light, **dark}):
            for text in ("--ink", "--dim", "--lila-primary"):
                for back in ("--surface", "--bg-body", "--soft"):
                    with self.subTest(text=text, back=back, value=colors[text]):
                        self.assertGreaterEqual(_contrast(colors[text], colors[back]), 4.5)
            self.assertGreaterEqual(_contrast(colors["--lila-on-primary"], colors["--lila-primary"]), 4.5)


class IconTests(unittest.TestCase):
    def test_react_has_the_same_icons(self):
        source = _read(KIT, "Icon.tsx")
        for name, body in ICONS.items():
            self.assertIn(body, source, name)

    def test_templates_only_use_known_icons(self):
        files = glob.glob(os.path.join(ROOT, "resources", "html", "**", "*.jinja"), recursive=True)
        files += glob.glob(os.path.join(ROOT, "cli", "auth", "templates", "*.jinja"))
        used = {}
        for path in files:
            text = _read(path)
            for name in re.findall(r'<x-icon name="([\w-]+)"|(?<![\w-])icon\("([\w-]+)"|"icon": "([\w-]+)"', text):
                used[next(filter(None, name))] = path
        self.assertGreater(len(used), 10)
        self.assertEqual({name: path for name, path in used.items() if name not in ICONS and not name.startswith("btn-")}, {})

    def test_class_is_escaped_and_unknown_is_empty(self):
        self.assertNotIn('"><b', icon("home", '"><b'))
        self.assertEqual(icon("nope"), "")


class ShellTests(unittest.TestCase):
    def _render(self, source, **context):
        saved = tpl.jinja_env.loader.inner
        tpl.jinja_env.loader.inner = ChoiceLoader([DictLoader({"t.jinja": source}), saved])
        try:
            return tpl.jinja_env.get_template("t.jinja").render(translate={}, **context)
        finally:
            tpl.jinja_env.loader.inner = saved

    def test_menu_escapes_names_and_marks_the_page(self):
        html = self._render(
            """<x-app-shell :nav="nav" :user="name" logout="/logout">Content</x-app-shell>""",
            nav=[{"href": "/a", "label": "<i>A</i>", "icon": "home", "active": True}, {"section": "More"}, {"href": "/b", "label": "B"}],
            name="<b>Ana</b>",
        )
        self.assertNotIn("<b>Ana", html)
        self.assertNotIn("<i>A", html)
        self.assertEqual(html.count('aria-current="page"'), 2)  # sidebar and drawer
        self.assertIn("Content", html)
        self.assertIn('href="/logout"', html)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""设计系统静态自检：对比度、token 完整性、主题机制、断点与降级。"""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
CSS = BASE / "web" / "css" / "style.css"
THEME_JS = BASE / "web" / "js" / "theme.js"
HTML = ["index.html", "chat.html", "settings.html", "overlay.html"]


def _luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in rgb]
    return .2126 * lin[0] + .7152 * lin[1] + .0722 * lin[2]


def contrast(fg: str, bg: str) -> float:
    a, b = _luminance(fg), _luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + .05) / (lo + .05)


def _blend(fg: str, bg: str) -> str:
    """把 rgba() 前景按 alpha 叠到不透明底色上，返回等效十六进制。"""

    m = re.match(r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([\d.]+)\s*\)", fg)
    if not m:
        return fg
    a = float(m.group(4))
    f = [int(m.group(i)) for i in (1, 2, 3)]
    b = [int(bg.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)]
    out = [round(f[i] * a + b[i] * (1 - a)) for i in range(3)]
    return "#" + "".join(f"{v:02x}" for v in out)


def tokens(css: str, selector: str) -> dict:
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css, re.S)
    assert m, selector
    return {k: v.strip() for k, v in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", m.group(1))}


class ContrastTests(unittest.TestCase):
    def setUp(self) -> None:
        self.css = CSS.read_text(encoding="utf-8")
        root = tokens(self.css, ":root")
        overrides = tokens(self.css, '[data-theme="dark"]')
        self.light = root
        self.dark = dict(root, **overrides)

    def _check(self, t: dict, bg_key: str, label: str) -> None:
        bg = t[bg_key]
        for key in ("--color-text-primary", "--color-text-secondary", "--color-text-tertiary"):
            ratio = contrast(t[key], bg)
            self.assertGreaterEqual(ratio, 4.5, f"{label} {key} on {bg_key}: {ratio:.2f}")

    def test_light_text_on_base_and_surface(self) -> None:
        self._check(self.light, "--color-bg-base", "浅色")
        self._check(self.light, "--color-surface-solid", "浅色")
        self._check(self.light, "--color-bg-alt", "浅色")

    def test_dark_text_on_base_and_surface(self) -> None:
        self._check(self.dark, "--color-bg-base", "深色")
        self._check(self.dark, "--color-surface-solid", "深色")
        self._check(self.dark, "--color-bg-alt", "深色")

    def test_accent_button_contrast(self) -> None:
        for label, t in (("浅色", self.light), ("深色", self.dark)):
            for bg in ("--color-accent", "--color-accent-hover"):
                ratio = contrast(t["--color-on-accent"], t[bg])
                self.assertGreaterEqual(ratio, 4.5, f"{label} 主按钮文字 on {bg}: {ratio:.2f}")

    def _blended_check(self, t: dict, surface: str, label: str, keys=(
            "--color-text-primary", "--color-text-secondary", "--color-text-tertiary")) -> None:
        bg = _blend(t[surface], t["--color-bg-base"])
        for key in keys:
            ratio = contrast(t[key], bg)
            self.assertGreaterEqual(ratio, 4.5, f"{label} {key} on {surface}: {ratio:.2f}")

    def test_glass_surface_blended_contrast(self) -> None:
        for label, t in (("浅色", self.light), ("深色", self.dark)):
            self._blended_check(t, "--color-surface", label)
            self._blended_check(t, "--color-surface-glass", label,
                                ("--color-text-primary", "--color-text-secondary"))

    def test_dark_float_readability_on_both_bases(self) -> None:
        for label, t in (("浅色", self.light), ("深色", self.dark)):
            bg = _blend(t["--color-float-bg"], t["--color-bg-base"])
            ratio = contrast(t["--color-on-float"], bg)
            self.assertGreaterEqual(ratio, 4.5, f"{label} 深色浮层文字: {ratio:.2f}")

    def test_no_pure_white_black_or_cold_base(self) -> None:
        for label, t in (("浅色", self.light), ("深色", self.dark)):
            for key in ("--color-bg-base", "--color-bg-alt"):
                self.assertNotIn(t[key].lower(), ("#ffffff", "#fff", "#000000", "#000"),
                                 f"{label} {key} 不应为纯白/纯黑")
            self.assertEqual(t["--color-accent"].upper(), "#D97757")


class TokenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.css = CSS.read_text(encoding="utf-8")
        self.all_tokens = set(tokens(self.css, ":root")) | set(tokens(self.css, '[data-theme="dark"]'))

    def test_every_var_reference_is_defined(self) -> None:
        used = set(re.findall(r"var\(\s*(--[\w-]+)", self.css))
        missing = used - self.all_tokens
        self.assertFalse(missing, f"未定义 token: {sorted(missing)}")

    def test_no_hardcoded_colors_in_rules(self) -> None:
        # 去掉注释与变量定义区后，规则里不应再出现硬编码色
        body = self.css.split("* { box-sizing: border-box; }", 1)[1]
        body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
        found = re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)", body)
        self.assertFalse(found, f"规则内硬编码色: {sorted(set(found))}")

    def test_design_token_groups_present(self) -> None:
        for prefix in ("--color-", "--r-", "--sp-", "--shadow", "--glass-", "--z-", "--dur-", "--font-"):
            self.assertTrue(any(t.startswith(prefix) for t in self.all_tokens), prefix)

    def test_glass_material_and_highlight(self) -> None:
        self.assertIn("blur(24px) saturate(1.4)", self.css)
        self.assertIn("inset 0 1px 0 var(--color-glass-highlight)", self.css)
        self.assertIn("backdrop-filter: var(--glass-blur)", self.css)

    def test_font_stacks(self) -> None:
        root = tokens(self.css, ":root")
        self.assertIn("Georgia", root["--font-head"])
        self.assertIn("-apple-system", root["--font-ui"])
        self.assertEqual(root["--font-body"], "var(--font-ui)")

    def test_card_variants_and_z_layers(self) -> None:
        for sel in (".card.gradient", ".card.outline", ".card.clickable"):
            self.assertIn(sel, self.css)
        for layer in ("--z-content", "--z-glass", "--z-float", "--z-modal", "--z-toast"):
            self.assertTrue(layer + ";" in self.css or layer + ":" in self.css, layer)


class ThemeTests(unittest.TestCase):
    def test_all_pages_load_theme_early(self) -> None:
        for name in HTML:
            text = (BASE / "web" / name).read_text(encoding="utf-8")
            head = text.split("</head>", 1)[0]
            self.assertIn("js/theme.js", head, f"{name} 应在 head 引入 theme.js")

    def test_three_state_mechanism(self) -> None:
        s = THEME_JS.read_text(encoding="utf-8")
        for token in ("localStorage", "prefers-color-scheme: dark", "matchMedia",
                      "data-theme", "DOMContentLoaded", "themeToggle", "system', 'light', 'dark'"):
            self.assertIn(token, s, token)

    def test_overlay_has_no_button_injection_target(self) -> None:
        text = (BASE / "web" / "overlay.html").read_text(encoding="utf-8")
        self.assertNotIn('class="topbar"', text)
        self.assertNotIn('class="center-page"', text)


class ResponsiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.css = CSS.read_text(encoding="utf-8")

    def test_five_breakpoints(self) -> None:
        for bp in ("min-width: 1280px", "max-width: 1024px", "max-width: 768px",
                   "max-width: 640px", "max-width: 420px"):
            self.assertIn(bp, self.css, bp)

    def test_touch_target_and_reduced_motion(self) -> None:
        self.assertIn("min-height: 44px", self.css)
        self.assertIn("prefers-reduced-motion: reduce", self.css)
        self.assertIn("transition-duration: .01ms !important", self.css)

    def test_motion_tokens_within_range(self) -> None:
        root = tokens(self.css, ":root")
        for key in ("--dur-fast", "--dur", "--dur-slow"):
            ms = int(root[key].replace("ms", ""))
            self.assertTrue(150 <= ms <= 300, key)

    def test_js_syntax(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node 不可用")
        for path in sorted((BASE / "web" / "js").glob("*.js")):
            out = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, f"{path.name}: {out.stderr}")


if __name__ == "__main__":
    unittest.main()

"""生成坐标路由 conformance 用的合成 fixture 截图与标注。

覆盖裁剪 / padding / 不同分辨率 / 不同语种标签 / 目标缺失；原始输出与
转换后坐标由 runner 记录在报告中，便于区分解析器错误与模型错误。
"""

from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw

FIXTURES = [
    # id, w, h, lang, coordinate_space, transform, target_missing, bad_output
    ("f01", 1920, 1080, "zh", "normalized_1000", None, False, None),
    ("f02", 1280, 720, "en", "normalized_1000", None, False, None),
    ("f03", 2560, 1440, "ja", "normalized_1000", None, False, None),
    ("f04", 1920, 1080, "zh", "normalized_1000", {"type": "crop", "offset_x": 100, "offset_y": 50}, False, None),
    ("f05", 1920, 1080, "en", "normalized_1000", {"type": "padding", "pad_x": 40, "pad_y": 20}, False, None),
    ("f06", 1440, 900, "de", "normalized_1000", {"type": "scale", "scale_x": 0.9, "scale_y": 0.9}, False, None),
    ("f07", 1366, 768, "fr", "normalized_1000", None, False, None),
    ("f08", 1920, 1080, "zh", "normalized_1000", None, True, None),
    ("f09", 1600, 900, "ko", "pixels", None, False, None),
    ("f10", 1024, 768, "es", "normalized_1", None, False, None),
    ("f11", 1920, 1080, "zh", "normalized_1000", None, False, "out_of_bounds"),
    ("f12", 1920, 1080, "en", "normalized_1000", None, False, "non_numeric"),
]


def build(spec_dir: str | Path) -> list[dict]:
    out = Path(spec_dir) / "fixtures"
    out.mkdir(parents=True, exist_ok=True)
    items = []
    for fid, w, h, lang, space, transform, missing, bad in FIXTURES:
        img = Image.new("RGB", (w, h), (28, 32, 40))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, w - 1, h - 1], outline=(70, 80, 95), width=3)
        rect = None
        if not missing:
            x0, y0, x1, y1 = int(w * 0.4), int(h * 0.35), int(w * 0.58), int(h * 0.52)
            d.rectangle([x0, y0, x1, y1], fill=(48, 120, 200), outline=(220, 235, 255), width=3)
            rect = {"x0": x0 * 1000 / w, "y0": y0 * 1000 / h,
                    "x1": x1 * 1000 / w, "y1": y1 * 1000 / h}
        d.text((int(w * 0.05), int(h * 0.08)), f"{fid} / {lang}", fill=(200, 210, 225))
        img.save(out / f"{fid}.png")
        items.append({"id": fid, "image": f"{fid}.png", "width": w, "height": h,
                      "label_language": lang, "coordinate_space": space,
                      "transform": transform, "target_missing": missing,
                      "target_rect": rect, "bad_output": bad})
    (out / "fixtures.json").write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    return items


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2] / "spec"
    print("生成", len(build(root)), "张 fixture")

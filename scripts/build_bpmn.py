"""Сборка всех 5 BPMN 2.0 диаграмм «Монитора» напрямую через официальный движок bpmn.io (bpmn-js).

Что делает скрипт:
1. Копирует официальные ассеты bpmn-js (Modeler, NavigatedViewer, CSS и шрифт bpmn-font)
   из web/node_modules/bpmn-js/dist/ в docs/bpmn/assets/ для полностью офлайн-просмотра.
2. Запускает headless Chromium (Playwright) со страницей BpmnModeler и скриптом scripts/bpmn_builder.js.
3. Для каждой из 5 диаграмм строит BPMN 2.0 модель через нативный Modeling API bpmn.io,
   проверяет повторный importXML (0 ошибок и 0 предупреждений) и сохраняет:
   - docs/bpmn/<id>.bpmn
   - docs/bpmn/rendered/<id>.svg
   - docs/bpmn/rendered/<id>.png (2x, белый фон)
4. Формирует docs/bpmn/assets/diagrams.js для автономного открытия docs/bpmn/index.html по file://.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
BPMN_DIST = ROOT / "web" / "node_modules" / "bpmn-js" / "dist"
BUILDER_JS = ROOT / "scripts" / "bpmn_builder.js"
OUT_DIR = ROOT / "docs" / "bpmn"
RENDER_DIR = OUT_DIR / "rendered"
ASSETS_DIR = OUT_DIR / "assets"


def copy_bpmn_assets() -> None:
    if not BPMN_DIST.exists():
        raise SystemExit(
            f"Не найден {BPMN_DIST}. Сначала установите bpmn-js: npm --prefix web install --save-dev bpmn-js"
        )
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    for fname in (
        "bpmn-modeler.production.min.js",
        "bpmn-navigated-viewer.production.min.js",
    ):
        shutil.copy2(BPMN_DIST / fname, ASSETS_DIR / fname)

    for rel in (
        Path("assets") / "diagram-js.css",
        Path("assets") / "bpmn-js.css",
    ):
        shutil.copy2(BPMN_DIST / rel, ASSETS_DIR / rel.name)

    font_src = BPMN_DIST / "assets" / "bpmn-font"
    font_dst = ASSETS_DIR / "bpmn-font"
    if font_dst.exists():
        shutil.rmtree(font_dst)
    shutil.copytree(font_src, font_dst)


def launch_chromium(pw):
    last_err = None
    for kwargs in ({"channel": "chrome"}, {"channel": "msedge"}, {}):
        try:
            return pw.chromium.launch(headless=True, **kwargs)
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Не удалось запустить Chromium/Chrome/Edge: {last_err}")


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    RENDER_DIR.mkdir(parents=True, exist_ok=True)
    copy_bpmn_assets()

    harness_html = OUT_DIR / "_harness.html"
    harness_html.write_text(
        """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <link rel="stylesheet" href="assets/diagram-js.css" />
  <link rel="stylesheet" href="assets/bpmn-js.css" />
  <link rel="stylesheet" href="assets/bpmn-font/css/bpmn.css" />
  <style>
    html, body { margin: 0; padding: 0; width: 100%; height: 100%; background: #ffffff; overflow: hidden; }
    #canvas { width: 100vw; height: 100vh; background: #ffffff; }
    .djs-palette, .bjs-powered-by { display: none !important; }
  </style>
  <script src="assets/bpmn-modeler.production.min.js"></script>
</head>
<body>
  <div id="canvas"></div>
</body>
</html>
""",
        encoding="utf-8",
    )

    builder_src = BUILDER_JS.read_text(encoding="utf-8")
    exported_meta: list[dict] = []

    try:
        with sync_playwright() as pw:
            browser = launch_chromium(pw)
            context = browser.new_context(viewport={"width": 2200, "height": 1100}, device_scale_factor=2)
            page = context.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            page.goto(harness_html.as_uri(), wait_until="load")
            page.add_script_tag(content=builder_src)

            diagrams = page.evaluate(
                "() => window.MONITOR_BPMN.DIAGRAMS.map(d => ({ id: d.id, title: d.title, description: d.description }))"
            )

            for idx, info in enumerate(diagrams):
                did = info["id"]
                result = page.evaluate(
                    """async (index) => {
                        const container = document.getElementById('canvas');
                        container.innerHTML = '';
                        const modeler = new window.BpmnJS({ container });
                        const spec = window.MONITOR_BPMN.DIAGRAMS[index];
                        const res = await window.MONITOR_BPMN.buildDiagram(modeler, spec);
                        const bbox = modeler.get('canvas').viewbox().inner;
                        window.__lastModeler = modeler;
                        return {
                            xml: res.xml,
                            svg: res.svg,
                            warnings: res.warnings.map(w => String(w.message || w)),
                            bbox: { x: bbox.x, y: bbox.y, width: bbox.width, height: bbox.height },
                        };
                    }""",
                    idx,
                )

                warnings = result["warnings"]
                xml = result["xml"]
                svg = result["svg"]
                bbox = result["bbox"]

                bpmn_path = OUT_DIR / f"{did}.bpmn"
                svg_path = RENDER_DIR / f"{did}.svg"
                png_path = RENDER_DIR / f"{did}.png"

                bpmn_path.write_text(xml, encoding="utf-8")
                svg_path.write_text(svg, encoding="utf-8")

                # Подгоняем viewport под реальный размер диаграммы с аккуратными полями 32px и делаем 2x PNG
                pad = 36
                w = max(900, min(2600, int(bbox["width"] + pad * 2)))
                h = max(480, min(1600, int(bbox["height"] + pad * 2)))
                page.set_viewport_size({"width": w, "height": h})
                page.evaluate(
                    """({ x, y, width, height, pad }) => {
                        const canvas = window.__lastModeler.get('canvas');
                        canvas.viewbox({ x: x - pad, y: y - pad, width: width + pad * 2, height: height + pad * 2 });
                    }""",
                    {"x": bbox["x"], "y": bbox["y"], "width": bbox["width"], "height": bbox["height"], "pad": pad},
                )
                page.screenshot(path=str(png_path), full_page=False)

                exported_meta.append(
                    {
                        "id": did,
                        "title": info["title"],
                        "description": info["description"],
                        "xml": xml,
                    }
                )
                status = "OK" if not warnings else f"WARNINGS({len(warnings)}): {warnings}"
                print(f"[{did}] {w}x{h} -> {status}")

            browser.close()
            if console_errors:
                print("Ошибки JS при сборке:", console_errors, file=sys.stderr)
                return 1
    finally:
        if harness_html.exists():
            harness_html.unlink()

    # Сохраняем встроенный реестр XML для автономной работы docs/bpmn/index.html по file://
    diagrams_js = (
        "// Сгенерировано scripts/build_bpmn.py через официальный движок bpmn-js (bpmn.io)\n"
        f"window.MONITOR_BPMN_DIAGRAMS = {json.dumps(exported_meta, ensure_ascii=False, indent=2)};\n"
    )
    (ASSETS_DIR / "diagrams.js").write_text(diagrams_js, encoding="utf-8")
    print(f"Готово: {len(exported_meta)} диаграмм в {OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

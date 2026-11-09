"""Regression: collapsed source panels are expanded before collecting links."""

from __future__ import annotations

import tempfile
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.share_shot import capture  # noqa: E402


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="answerbit-expand-") as tmp:
        root = Path(tmp)
        html = root / "share.html"
        links = "\n".join(
            f'<a href="https://source{i}.example/article">{i}</a>'
            for i in range(1, 12)
        )
        html.write_text(
            """<!doctype html><html><body>
            <div style="height:300px">""" + ("answer body " * 40) + """</div>
            <span id="count">11 个网页</span>
            <div id="sources"></div>
            <script>
              document.querySelector('#count').addEventListener('click', () => {
                document.querySelector('#sources').innerHTML = `""" + links + """`;
              });
            </script></body></html>""",
            encoding="utf-8",
        )
        shot = root / "shot.png"
        result = capture(html.as_uri(), shot)
        assert result["ok"] is True, result
        assert result["source_toggle_clicked"] is True
        assert len(set(result["links"])) == 11, result["links"]

        # 元宝：入口是 aria-label 的 div，来源卡使用 data-url 而非 a[href]
        html.write_text(
            """<!doctype html><html><body>
            <div style="height:300px">""" + ("answer body " * 40) + """</div>
            <div id="source" aria-label="引用2篇资料作为参考"><span>源</span></div>
            <div id="sources"></div>
            <script>
              document.querySelector('#source').addEventListener('click', () => {
                document.querySelector('#sources').innerHTML =
                  '<div class="source-card" data-url="https://source-a.example/a">A</div>' +
                  '<div class="source-card" data-url="https://source-b.example/b">B</div>';
              });
            </script></body></html>""",
            encoding="utf-8",
        )
        yuanbao_result = capture(html.as_uri(), shot)
        assert yuanbao_result["ok"] is True, yuanbao_result
        assert yuanbao_result["source_toggle_clicked"] is True, yuanbao_result
        assert set(yuanbao_result["links"]) == {
            "https://source-a.example/a",
            "https://source-b.example/b",
        }, yuanbao_result["links"]
    print("share source expand: OK")


if __name__ == "__main__":
    main()

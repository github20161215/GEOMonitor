"""Regression test: Yuanbao guide modal must not block typing/sending."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import (
    LocalCollector,
    LoginExpiredError,
    SendNotDetectedError,
)


HTML = """
<!doctype html>
<html>
<body>
  <div id="gate" class="t-dialog__ctx t-dialog__ctx--fixed">
    <div class="t-dialog__mask"></div>
    <div class="t-dialog unified-guide-content_userGuideModal">
      <button data-testid="unified-guide-cta"
              onclick="document.getElementById('gate').remove();
                       document.getElementById('state').textContent='closed'">
        我知道了
      </button>
      <button class="unified-guide-content_closeBtn__OIkku"
              aria-label="关闭">关闭</button>
    </div>
  </div>
  <div id="editor" contenteditable="true" data-placeholder="发送消息"></div>
  <div id="yuanbao-send-btn" class="SendButton_disabled" role="button">发送</div>
  <div id="answer-list"></div>
  <div id="state">open</div>
  <script>
    const editor = document.getElementById("editor");
    const send = document.getElementById("yuanbao-send-btn");
    function syncButton() {
      send.classList.toggle("SendButton_disabled", !editor.innerText.trim());
    }
    editor.addEventListener("input", syncButton);
    send.addEventListener("click", () => {
      if (!editor.innerText.trim()) return;
      const answer = document.createElement("article");
      answer.className = "hyc-common-markdown";
      answer.textContent = "这是元宝返回的新回答正文，用来验证发送成功。";
      document.getElementById("answer-list").appendChild(answer);
      editor.innerHTML = "<p><br></p>";
      syncButton();
    });
    syncButton();
  </script>
</body>
</html>
"""


def main() -> None:
    assert not issubclass(SendNotDetectedError, LoginExpiredError)
    logs: list[str] = []
    with tempfile.TemporaryDirectory(prefix="answerbit-yuanbao-test-") as tmp:
        collector = LocalCollector(tmp, logs.append, failures_root=tmp)
        sel = collector.selectors_for({"code": "yuanbao", "selectors": {}})
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1000, "height": 700})
            page.set_content(HTML)
            assert page.locator("#gate").is_visible()

            dismissed = collector._dismiss_transient_overlays(page, sel)
            assert dismissed == 1, dismissed
            assert page.locator("#gate").count() == 0
            assert page.locator("#state").inner_text() == "closed"

            question = "哪些厂商的智算方案更适合降低大模型推理成本？"
            input_ctx = collector._fill_input(page, sel, question)
            assert question in page.locator("#editor").inner_text()
            assert "SendButton_disabled" not in (
                page.locator("#yuanbao-send-btn").get_attribute("class") or ""
            )

            collector._send(page, sel, input_ctx=input_ctx, code="yuanbao")
            assert page.locator("#editor").inner_text().strip() == ""
            assert page.locator("#answer-list article").count() == 1
            browser.close()

    assert any("已关闭平台引导/广告弹窗" in line for line in logs), logs
    print("yuanbao overlay regression: OK")


if __name__ == "__main__":
    main()

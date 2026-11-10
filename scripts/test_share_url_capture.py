"""回归：统一分享链接规则与 ShareUrlCapturer。

覆盖：
- 公开/私有 URL 规则（平台域名、路径、utm/fragment、混合文本）
- 网络分享接口返回 URL / 只返回 shareId（元宝 URL builder）
- div + aria-label 分享入口、弹窗 input/data-url、剪贴板混合文本
- 只取本轮最后一条回答、接口失败回退剪贴板、重试后成功/失败
"""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import LocalCollector  # noqa: E402
from shared.share_capture import ShareUrlCapturer  # noqa: E402
from shared.share_url import (  # noqa: E402
    first_share_url_from_text,
    normalize_share_url,
    platform_from_url,
)

YUANBAO = "https://yb.tencent.com/s/FHJh76TEpVn8"


def test_url_rules() -> None:
    # 公开链接
    assert normalize_share_url("https://chat.deepseek.com/share/abc", "deepseek") == \
        "https://chat.deepseek.com/share/abc"
    assert normalize_share_url("https://www.doubao.com/thread/abc", "doubao") == \
        "https://www.doubao.com/thread/abc"
    assert normalize_share_url("https://qianwen.my.cn/share/chat/abc", "qwen") == \
        "https://qianwen.my.cn/share/chat/abc"
    assert normalize_share_url(YUANBAO, "yuanbao") == YUANBAO
    # 自动识别平台
    assert platform_from_url(YUANBAO) == "yuanbao"
    assert platform_from_url("https://www.kimi.com/share/abc") == "kimi"
    # 去 fragment / utm / 保留其余 query
    cleaned = normalize_share_url(
        "https://chat.deepseek.com/share/abc?utm_source=x&keep=1#frag", "deepseek")
    assert cleaned == "https://chat.deepseek.com/share/abc?keep=1", cleaned
    # 私有会话地址
    for bad, code in (
        ("https://chat.deepseek.com/a/chat/s/abc", "deepseek"),
        ("https://www.qianwen.com/chat/abc", "qwen"),
        ("https://example.com/conversation/abc", ""),
        ("https://example.com/not-a-share", ""),
    ):
        assert normalize_share_url(bad, code) == "", (bad, code)
    # 平台与域名冲突
    assert normalize_share_url("https://www.doubao.com/thread/x", "deepseek") == ""
    # share/manual 是占位平台，按通用公开规则处理
    assert normalize_share_url("https://chat.example/share/x", "share") == \
        "https://chat.example/share/x"
    # 混合文本（元宝真实剪贴板形态）
    assert first_share_url_from_text(
        "数据中心交换机主流厂商分析\r\n" + YUANBAO + "\r\n", "yuanbao") == YUANBAO


HTML_BASE = """
<div class="conv-item">
  <div class="hyc-common-markdown">回答正文</div>
  <div id="share" aria-label="分享"><span>分享</span></div>
  <div id="dialog" role="dialog" style="display:none">__DIALOG__</div>
</div>
<script>
  const dialog = document.querySelector('#dialog');
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') dialog.style.display = 'none';
  });
  document.querySelector('#share').addEventListener('click', async () => {
    dialog.style.display = 'block';
    __ACTION__
  });
</script>
"""


def page_html(dialog: str = "", action: str = "") -> str:
    return HTML_BASE.replace("__DIALOG__", dialog).replace("__ACTION__", action)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: A003
        pass

    def _send(self, body: bytes, ctype: str = "text/html; charset=utf-8",
              status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/share/general_share":
            payload = ({"data": {"share_url": "https://yb.tencent.com/s/full-url"}}
                       if "full=1" in self.path
                       else {"data": {"shareId": "abc123"}})
            self._send(json.dumps(payload).encode(), "application/json")
            return
        if path == "/api/share/broken":
            self._send(b"<html>temporary error</html>", "text/html", 500)
            return
        if path == "/wrong-session":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">第一条回答</div>
              <div id="share1" aria-label="分享">分享</div>
              <div id="d1" role="dialog" style="display:none">
                <input value="https://yb.tencent.com/s/first">
              </div>
            </div>
            <div class="conv-item">
              <div class="hyc-common-markdown">第二条回答</div>
              <div id="share2" aria-label="分享">分享</div>
              <div id="d2" role="dialog" style="display:none">
                <input value="https://yb.tencent.com/s/second">
              </div>
            </div>
            <script>
              document.querySelector('#share1').onclick = () =>
                document.querySelector('#d1').style.display = 'block';
              document.querySelector('#share2').onclick = () =>
                document.querySelector('#d2').style.display = 'block';
            </script>
            """
            self._send(html.encode())
            return
        if path == "/share-bar":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div id="share" aria-label="分享">分享</div>
              <div id="bar" class="agent-chat__share-bar" style="display:none">
                <div class="agent-chat__share-bar__item">
                  <div class="agent-chat__share-bar__item__logo"
                       data-share-type="link" aria-label="复制链接" role="button"
                       onclick="window.__copied='https://yb.tencent.com/s/copied'">复制</div>
                </div>
              </div>
            </div>
            <script>
              document.querySelector('#share').onclick = () =>
                document.querySelector('#bar').style.display = 'block';
            </script>
            """
            self._send(html.encode())
            return
        if path == "/ref-noise":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div class="hyc-common-markdown__ref-list__item">
                <input value="https://yb.tencent.com/s/ref-wrong">
              </div>
              <div id="share" aria-label="分享">分享</div>
              <div role="dialog" style="display:none">
                <input value="https://yb.tencent.com/s/correct-answer">
              </div>
            </div>
            <script>
              document.querySelector('#share').onclick = () =>
                document.querySelector('[role=dialog]').style.display = 'block';
            </script>
            """
            self._send(html.encode())
            return
        if path == "/retry":
            html = page_html(
                '<input id="url" value="">',
                """window.__clicks = (window.__clicks || 0) + 1;
                   if (window.__clicks >= 2) {
                     document.querySelector('#url').value =
                       'https://yb.tencent.com/s/retry-ok';
                   }""")
            self._send(html.encode())
            return
        if path == "/tooltip-share":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div class="toolbar">
                <button id="copy" aria-label="复制">复制</button>
                <button id="icon-share"><span>▣</span></button>
                <div id="tip" role="tooltip"
                     style="display:none;position:absolute">分享</div>
              </div>
              <div id="dialog" role="dialog" style="display:none">
                <input value="https://chat.deepseek.com/share/tooltip-share">
              </div>
            </div>
            <script>
              document.querySelector('#icon-share').addEventListener('mouseenter', () => {
                document.querySelector('#tip').style.display = 'block';
              });
              document.querySelector('#icon-share').addEventListener('mouseleave', () => {
                document.querySelector('#tip').style.display = 'none';
              });
              document.querySelector('#icon-share').onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
            </script>
            """
            self._send(html.encode())
            return
        if path == "/more-share":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <button id="more" aria-label="更多">更多</button>
              <div id="menu" role="menu" style="display:none">
                <button role="menuitem">分享</button>
              </div>
              <div id="dialog" role="dialog" style="display:none">
                <input value="https://qianwen.my.cn/share/chat/more-share">
              </div>
            </div>
            <script>
              document.querySelector('#more').onclick = () => {
                document.querySelector('#menu').style.display = 'block';
              };
              document.querySelector('#menu [role=menuitem]').onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
            </script>
            """
            self._send(html.encode())
            return
        if path == "/more-tooltip-only":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <button id="more">⋯</button>
              <div id="tip" role="tooltip"
                   style="display:none;position:absolute">更多</div>
              <div id="menu" role="menu" style="display:none">
                <button role="menuitem">分享</button>
              </div>
              <div id="dialog" role="dialog" style="display:none">
                <input value="https://qianwen.my.cn/share/chat/more-tooltip">
              </div>
            </div>
            <script>
              const more = document.querySelector('#more');
              more.addEventListener('mouseenter', () => {
                document.querySelector('#tip').style.display = 'block';
              });
              more.addEventListener('mouseleave', () => {
                document.querySelector('#tip').style.display = 'none';
              });
              more.onclick = () => {
                document.querySelector('#menu').style.display = 'block';
              };
              document.querySelector('#menu [role=menuitem]').onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
            </script>
            """
            self._send(html.encode())
            return
        if path == "/more-without-share":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <button id="more" aria-label="更多">更多</button>
              <div id="menu" role="menu" style="display:none">
                <button role="menuitem">删除</button>
              </div>
            </div>
            <script>
              const menu = document.querySelector('#menu');
              document.querySelector('#more').onclick = () => {
                menu.style.display = 'block';
              };
              document.addEventListener('keydown', e => {
                if (e.key === 'Escape' && menu.style.display !== 'none') {
                  window.__menuEscaped = true;
                  menu.style.display = 'none';
                }
              });
            </script>
            """
            self._send(html.encode())
            return
        if path == "/qwen-icon-share":
            html = """
            <div class="chat-answers-card-wrap">
              <div class="message-card-j_n6rq">
                <div class="answer-common-card"><div class="markdown">上一条回答</div></div>
                <button id="old-share" aria-label="分享">分享</button>
                <div id="old-dialog" role="dialog" style="display:none">
                  <input value="https://qianwen.my.cn/share/chat/old">
                </div>
              </div>
            </div>
            <div class="chat-answers-card-wrap">
              <div class="message-card-j_n6rq">
                <div class="answer-common-card"><div class="markdown">当前回答</div></div>
                <div class="toolbar">
                  <div id="copy" class="flex size-6 cursor-pointer">复制</div>
                  <div id="share-icon" class="flex size-6 cursor-pointer"
                       aria-describedby="tip-share"><span>▣</span></div>
                </div>
                <div id="tip-share" role="tooltip"
                     style="display:none;position:absolute">分享</div>
                <div id="dialog" role="dialog" style="display:none">
                  <input value="https://qianwen.my.cn/share/chat/current">
                </div>
              </div>
            </div>
            <script>
              document.querySelector('#old-share').onclick = () => {
                document.querySelector('#old-dialog').style.display = 'block';
              };
              const qs = document.querySelector('#share-icon');
              qs.addEventListener('mouseenter', () => {
                document.querySelector('#tip-share').style.display = 'block';
              });
              qs.addEventListener('mouseleave', () => {
                document.querySelector('#tip-share').style.display = 'none';
              });
              qs.onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
            </script>
            """
            self._send(html.encode())
            return
        if path == "/kimi-icon-share":
            html = """
            <div class="chat-content-list">
              <div class="chat-content-item chat-content-item-assistant">
                <div class="segment segment-assistant">
                  <div class="markdown">上一条回答</div>
                  <div class="segment-assistant-actions">
                    <div class="icon-button" id="old-share">▣</div>
                  </div>
                </div>
                <div id="old-dialog" role="dialog" style="display:none">
                  <input value="https://www.kimi.com/share/old">
                </div>
              </div>
              <div class="chat-content-item chat-content-item-assistant">
                <div class="segment segment-assistant">
                  <div class="markdown">当前回答</div>
                  <div class="segment-assistant-actions">
                    <div class="icon-button" id="copy">▣</div>
                    <div class="icon-button" id="retry">▣</div>
                    <div class="icon-button" id="share"
                         aria-describedby="tip-share">▣</div>
                  </div>
                  <div id="tip-share" role="tooltip"
                       style="display:none;position:absolute">分享</div>
                </div>
                <div id="dialog" role="dialog" style="display:none">
                  <input value="https://www.kimi.com/share/current">
                </div>
              </div>
            </div>
            <script>
              document.querySelector('#old-share').onclick = () => {
                document.querySelector('#old-dialog').style.display = 'block';
              };
              const ks = document.querySelector('#share');
              ks.addEventListener('mouseenter', () => {
                document.querySelector('#tip-share').style.display = 'block';
              });
              ks.addEventListener('mouseleave', () => {
                document.querySelector('#tip-share').style.display = 'none';
              });
              ks.onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
            </script>
            """
            self._send(html.encode())
            return
        if path == "/doubao-testid-share":
            html = """
            <div data-testid="receive_message" class="receiveMessage">
              <div data-testid="message_content">
                <div class="md-box-root">上一条回答</div>
                <button data-testid="message_action_share"
                        id="old-share">▣</button>
                <div id="old-dialog" role="dialog" style="display:none">
                  <input value="https://www.doubao.com/thread/old">
                </div>
              </div>
            </div>
            <div data-testid="receive_message" class="receiveMessage">
              <div data-testid="message_content">
                <div class="md-box-root">当前回答</div>
                <button data-testid="message_action_share"
                        aria-describedby="tip-share">▣</button>
                <div id="tip-share" role="tooltip"
                     style="display:none;position:absolute">分享</div>
                <div id="dialog" role="dialog" style="display:none">
                  <input value="https://www.doubao.com/thread/current">
                </div>
              </div>
            </div>
            <script>
              document.querySelector('#old-share').onclick = () => {
                document.querySelector('#old-dialog').style.display = 'block';
              };
              const ds = document.querySelectorAll(
                '[data-testid=message_action_share]')[1];
              ds.addEventListener('mouseenter', () => {
                document.querySelector('#tip-share').style.display = 'block';
              });
              ds.addEventListener('mouseleave', () => {
                document.querySelector('#tip-share').style.display = 'none';
              });
              ds.onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
            </script>
            """
            self._send(html.encode())
            return
        if path == "/cross-answer-no-scope":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">上一条回答</div>
              <div id="old-share" aria-label="分享">分享</div>
              <div id="old-dialog" role="dialog" style="display:none">
                <input value="https://yb.tencent.com/s/previous">
              </div>
            </div>
            <div class="conv-item">
              <div class="hyc-common-markdown">当前回答没有分享按钮</div>
            </div>
            <script>
              document.querySelector('#old-share').onclick = () => {
                document.querySelector('#old-dialog').style.display = 'block';
              };
            </script>
            """
            self._send(html.encode())
            return
        if path == "/link-preview-share":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">
                回答正文 <a href="#wrong" id="cite" aria-label="来源">来源</a>
              </div>
              <div id="cite-tip" role="tooltip"
                   style="display:none;position:absolute;left:0;top:0">
                这是网页预览，正文提到分享和收藏，但不是分享按钮。
              </div>
              <div class="toolbar">
                <button id="share" aria-describedby="tip-share">▣</button>
              </div>
              <div id="tip-share" role="tooltip"
                   style="display:none;position:absolute;left:120px;top:0">分享</div>
              <div id="dialog" role="dialog" style="display:none">
                <input value="https://yb.tencent.com/s/link-preview">
              </div>
            </div>
            <script>
              const cite = document.querySelector('#cite');
              cite.addEventListener('mouseenter', () => {
                document.querySelector('#cite-tip').style.display = 'block';
              });
              cite.addEventListener('mouseleave', () => {
                document.querySelector('#cite-tip').style.display = 'none';
              });
              cite.onclick = (e) => {
                e.preventDefault();
                window.__linkClicked = true;
              };
              const ls = document.querySelector('#share');
              ls.addEventListener('mouseenter', () => {
                document.querySelector('#tip-share').style.display = 'block';
              });
              ls.addEventListener('mouseleave', () => {
                document.querySelector('#tip-share').style.display = 'none';
              });
              ls.onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
            </script>
            """
            self._send(html.encode())
            return
        if path == "/deadline-share":
            buttons = "".join(
                f'<button id="b{i}">操作{i}</button>' for i in range(30))
            html = f"""
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div class="toolbar">{buttons}</div>
            </div>
            """
            self._send(html.encode())
            return
        if path == "/scoped-create-share":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div id="share" aria-label="分享">分享</div>
              <button id="decoy" style="position:fixed;right:0;top:0">
                创建分享链接
              </button>
              <div id="dialog" role="dialog" style="display:none">
                <button id="create">创建分享链接</button>
                <button id="confirm" style="display:none">创建并复制</button>
                <input id="url" value="">
              </div>
            </div>
            <script>
              document.querySelector('#decoy').onclick = () => {
                window.__decoyClicked = true;
              };
              document.querySelector('#share').onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
              document.querySelector('#create').onclick = () => {
                document.querySelector('#confirm').style.display = 'block';
              };
              document.querySelector('#confirm').onclick = () => {
                document.querySelector('#url').value =
                  'https://yb.tencent.com/s/scoped';
              };
            </script>
            """
            self._send(html.encode())
            return
        if path == "/stale-tooltip":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div class="toolbar">
                <button id="decoy">锚点</button>
                <button id="share"><span>▣</span></button>
                <div id="tip" role="tooltip"
                     style="display:none;position:absolute;left:8px;top:8px">分享</div>
              </div>
            </div>
            <script>
              const tip = document.querySelector('#tip');
              const share = document.querySelector('#share');
              share.addEventListener('mouseenter', () => {
                tip.style.display = 'block';
              });
              // 模拟淡出动画/延迟消失：鼠标离开后旧 tooltip 仍然可见。
              share.addEventListener('mouseleave', () => {
                setTimeout(() => {
                  if (!window.__keepTip) tip.style.display = 'none';
                }, 60000);
              });
            </script>
            """
            self._send(html.encode())
            return
        if path == "/stale-panel":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div id="share" aria-label="分享">分享</div>
              <div id="old-panel" role="dialog">
                <button id="old-create">创建分享链接</button>
                <input id="old-url" value="https://yb.tencent.com/s/stale">
              </div>
              <div id="dialog" role="dialog" style="display:none">
                <span>分享暂时不可用</span>
              </div>
            </div>
            <script>
              document.querySelector('#share').onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
              document.querySelector('#old-create').onclick = () => {
                window.__stalePanelClicked = true;
                document.querySelector('#old-url').value =
                  'https://yb.tencent.com/s/stale-created';
              };
              document.addEventListener('keydown', e => {
                if (e.key === 'Escape') {
                  document.querySelector('#dialog').style.display = 'none';
                }
              });
            </script>
            """
            self._send(html.encode())
            return
        if path == "/unrelated-menu":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div id="share" aria-label="分享">分享</div>
              <div id="other-menu" role="menu">
                <input value="https://yb.tencent.com/s/unrelated">
                <button role="menuitem">导出</button>
              </div>
              <div id="dialog" role="dialog" style="display:none">
                <span>分享暂时不可用</span>
              </div>
            </div>
            <script>
              document.querySelector('#share').onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
              document.addEventListener('keydown', e => {
                if (e.key === 'Escape') {
                  document.querySelector('#dialog').style.display = 'none';
                }
              });
            </script>
            """
            self._send(html.encode())
            return
        if path == "/page-decoy":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div id="share" aria-label="分享">分享</div>
              <div id="dialog" role="dialog" style="display:none">
                <span>分享设置</span>
              </div>
            </div>
            <button id="page-decoy"
                    style="position:fixed;right:8px;bottom:8px">创建分享链接</button>
            <script>
              document.querySelector('#share').onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
              document.querySelector('#page-decoy').onclick = () => {
                window.__pageDecoyClicked = true;
              };
              document.addEventListener('keydown', e => {
                if (e.key === 'Escape') {
                  document.querySelector('#dialog').style.display = 'none';
                }
              });
            </script>
            """
            self._send(html.encode())
            return
        if path == "/panel-link":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div id="share" aria-label="分享">分享</div>
              <div id="dialog" role="dialog" style="display:none">
                <a href="#wrong" id="fake-create">创建分享链接</a>
                <button id="create">创建分享链接</button>
                <button id="confirm" style="display:none">创建并复制</button>
                <input id="url" value="">
              </div>
            </div>
            <script>
              document.querySelector('#share').onclick = () => {
                document.querySelector('#dialog').style.display = 'block';
              };
              document.querySelector('#fake-create').onclick = (e) => {
                e.preventDefault();
                window.__panelLinkClicked = true;
              };
              document.querySelector('#create').onclick = () => {
                document.querySelector('#confirm').style.display = 'block';
              };
              document.querySelector('#confirm').onclick = () => {
                document.querySelector('#url').value =
                  'https://yb.tencent.com/s/panel-link';
              };
              document.addEventListener('keydown', e => {
                if (e.key === 'Escape') {
                  document.querySelector('#dialog').style.display = 'none';
                }
              });
            </script>
            """
            self._send(html.encode())
            return
        if path == "/missing":
            self._send(page_html("<span>暂无链接</span>").encode())
            return
        if path == "/modal":
            self._send(page_html(
                '<input value="https://yb.tencent.com/s/modal">').encode())
            return
        if path == "/private":
            self._send(page_html(
                '<input value="https://chat.deepseek.com/a/chat/s/private">')
                .encode())
            return
        if path == "/broken":
            self._send(page_html(
                "", "try { await fetch('/api/share/broken'); } catch (e) {}")
                .encode())
            return
        if path == "/full-url":
            self._send(page_html(
                "", "try { await fetch('/api/share/general_share?full=1'); } catch (e) {}")
                .encode())
            return
        if path == "/network":
            self._send(page_html(
                "", "try { await fetch('/api/share/general_share'); } catch (e) {}")
                .encode())
            return
        self._send(page_html().encode())


def main() -> None:
    test_url_rules()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()

            def run(path: str, clipboard: str = "", platform: str = "yuanbao"):
                page.goto(base + path, wait_until="domcontentloaded")
                capturer = ShareUrlCapturer(
                    page, platform, {"answer": '[class*="hyc-common-markdown"]'},
                    base + path,
                    clipboard_read=lambda: clipboard,
                    clipboard_clear=lambda: None,
                )
                return capturer.capture()

            def run_sel(path: str, answer: str, platform: str = "yuanbao",
                        deadline_secs: float | None = None):
                page.goto(base + path, wait_until="domcontentloaded")
                kwargs = dict(clipboard_read=lambda: "", clipboard_clear=lambda: None)
                if deadline_secs is not None:
                    kwargs["deadline_secs"] = deadline_secs
                capturer = ShareUrlCapturer(
                    page, platform, {"answer": answer}, base + path, **kwargs)
                return capturer.capture()

            def run_full(path: str, code: str, answer: str):
                """按桌面端真实 selectors_for 路径构造，验证适配器入口不被默认值覆盖。"""
                page.goto(base + path, wait_until="domcontentloaded")
                sel = LocalCollector.selectors_for({"code": code})
                sel["answer"] = answer
                capturer = ShareUrlCapturer(
                    page, code, sel, base + path,
                    clipboard_read=lambda: "", clipboard_clear=lambda: None)
                return capturer.capture()

            # 1) 网络接口返回 shareId -> 元宝 URL builder
            result = run("/network")
            assert result.url == "https://yb.tencent.com/s/abc123", result
            assert result.source == "network_api" and result.status == "success", result

            # 2) 网络接口直接返回分享 URL
            result = run("/full-url")
            assert result.url == "https://yb.tencent.com/s/full-url", result
            assert result.source == "network_api", result

            # 3) 接口返回 500 -> 剪贴板混合文本兜底
            result = run("/broken", clipboard="标题\n" + YUANBAO)
            assert result.url == YUANBAO and result.source == "clipboard", result

            # 4) 纯剪贴板混合文本
            result = run("/missing", clipboard="标题\n" + YUANBAO)
            assert result.url == YUANBAO and result.source == "clipboard", result

            # 5) 弹窗 input
            result = run("/modal")
            assert result.url == "https://yb.tencent.com/s/modal", result
            assert result.source == "dom", result

            # 6) 私有链接拒绝
            result = run("/private", platform="deepseek")
            assert result.url == "" and result.status == "missing", result

            # 7) 不串历史回答：只取最后一条
            page.goto(base + "/wrong-session", wait_until="domcontentloaded")
            capturer = ShareUrlCapturer(
                page, "yuanbao", {"answer": '[class*="hyc-common-markdown"]'},
                base + "/wrong-session",
                clipboard_read=lambda: "", clipboard_clear=lambda: None,
            )
            result = capturer.capture()
            assert result.url == "https://yb.tencent.com/s/second", result

            # 7.1) 引用/来源卡命中 markdown 选择器时不能被当成回答容器
            result = run("/ref-noise")
            assert result.url == "https://yb.tencent.com/s/correct-answer", result

            # 7.2) 元宝分享栏：复制按钮在 share-bar 内，点击后写入剪贴板
            page.goto(base + "/share-bar", wait_until="domcontentloaded")
            capturer = ShareUrlCapturer(
                page, "yuanbao", {"answer": '[class*="hyc-common-markdown"]'},
                base + "/share-bar",
                clipboard_read=lambda: page.evaluate("window.__copied || ''"),
                clipboard_clear=lambda: None,
            )
            result = capturer.capture()
            assert result.url == "https://yb.tencent.com/s/copied", result

            # 8) 第一次失败、第二次重试成功
            page.goto(base + "/retry", wait_until="domcontentloaded")
            capturer = ShareUrlCapturer(
                page, "yuanbao", {"answer": '[class*="hyc-common-markdown"]'},
                base + "/retry",
                clipboard_read=lambda: "", clipboard_clear=lambda: None,
            )
            result = capturer.capture()
            assert result.url == "https://yb.tencent.com/s/retry-ok", result
            assert result.attempt == 2, result

            # 9) 纯图标分享按钮：hover tooltip 才显示“分享”
            result = run("/tooltip-share", platform="deepseek")
            assert result.url == "https://chat.deepseek.com/share/tooltip-share", result

            # 10) 分享收在“更多”菜单内
            result = run("/more-share", platform="qwen")
            assert result.url == "https://qianwen.my.cn/share/chat/more-share", result

            # 10.1) “更多”只有 tooltip，无文字/aria/title
            result = run("/more-tooltip-only", platform="qwen")
            assert result.url == \
                "https://qianwen.my.cn/share/chat/more-tooltip", result

            # 10.2) 菜单里没有“分享”时必须关闭菜单
            result = run("/more-without-share")
            assert result.url == "", result
            assert page.evaluate("window.__menuEscaped || false") is True
            assert page.locator("#menu").is_visible() is False

            # 11) 千问真实形态：无文字 div.cursor-pointer + aria-describedby tooltip
            result = run_sel("/qwen-icon-share", ".answer-common-card",
                             platform="qwen")
            assert result.url == "https://qianwen.my.cn/share/chat/current", result

            # 12) Kimi 真实形态：scope 是 assistant 单元，入口是 icon-button
            result = run_sel("/kimi-icon-share", ".chat-content-item-assistant",
                             platform="kimi")
            assert result.url == "https://www.kimi.com/share/current", result

            # 13) 豆包真实形态：data-testid 直接分享按钮
            #（走桌面端 selectors_for，确认适配器入口不被默认 share_trigger 覆盖）
            result = run_full(
                "/doubao-testid-share", "doubao",
                '[data-testid="receive_message"] [class*="md-box-root"]')
            assert result.url == "https://www.doubao.com/thread/current", result

            # 14) 当前回答没有分享入口时，不能回退到上一条回答
            result = run("/cross-answer-no-scope")
            assert result.url == "", result

            # 15) 引用预览卡里出现“分享”不能误点链接
            result = run("/link-preview-share")
            assert result.url == "https://yb.tencent.com/s/link-preview", result
            assert page.evaluate("window.__linkClicked || false") is False

            # 16) 失败扫描必须受 deadline 约束
            started = time.monotonic()
            result = run_sel("/deadline-share", '[class*="hyc-common-markdown"]',
                             platform="yuanbao", deadline_secs=2.0)
            elapsed = time.monotonic() - started
            assert elapsed < 6.0, elapsed
            assert result.status in ("timeout", "missing"), result

            # 17) “创建分享链接/创建并复制”只在可见分享面板内点击
            result = run("/scoped-create-share")
            assert result.url == "https://yb.tencent.com/s/scoped", result
            assert page.evaluate("window.__decoyClicked || false") is False

            # 17.1) 页面同名诱饵：存在分享面板时不得回退到全页文字
            result = run("/page-decoy")
            assert result.url == "", result
            assert page.evaluate("window.__pageDecoyClicked || false") is False

            # 17.2) 上一轮分享面板仍在页面：旧面板不能被当成当前面板
            result = run("/stale-panel")
            assert result.url == "", result
            assert page.evaluate("window.__stalePanelClicked || false") is False

            # 17.3) 相邻无关菜单：不能读取/点击无关菜单里的内容
            result = run("/unrelated-menu")
            assert result.url == "", result

            # 17.4) 分享面板内的同名链接不能点，必须点真实按钮
            result = run("/panel-link")
            assert result.url == "https://yb.tencent.com/s/panel-link", result
            assert page.evaluate("window.__panelLinkClicked || false") is False

            # 17.5) 旧 tooltip 延迟消失：不能把残留 tooltip 绑定到相邻控件
            page.goto(base + "/stale-tooltip", wait_until="domcontentloaded")
            capturer = ShareUrlCapturer(
                page, "deepseek", {"answer": '[class*="hyc-common-markdown"]'},
                base + "/stale-tooltip",
                clipboard_read=lambda: "", clipboard_clear=lambda: None,
            )
            assert capturer._mark_answer_scope() is True
            page.hover("#share")
            page.wait_for_timeout(120)
            assert capturer._tooltip_boxes(), "tooltip should be visible"
            page.mouse.move(1, 1)
            page.wait_for_timeout(80)
            assert capturer._tooltip_boxes(), "tooltip should linger"
            found = capturer._find_control_by_tooltip(("分享",))
            assert found is None, "stale tooltip must not bind to a wrong control"
            page.evaluate(
                """() => {
                  window.__keepTip = true;
                  document.querySelector('#tip').style.display = 'none';
                }""")
            found = capturer._find_control_by_tooltip(("分享",))
            assert found is not None, "share control should be found after clear"
            assert found.get_attribute("id") == "share", "wrong control bound"

            # 18) 两次重试后仍没有链接 -> missing
            page.goto(base + "/missing", wait_until="domcontentloaded")
            capturer = ShareUrlCapturer(
                page, "yuanbao", {"answer": '[class*="hyc-common-markdown"]'},
                base + "/missing",
                clipboard_read=lambda: "", clipboard_clear=lambda: None,
            )
            result = capturer.capture()
            assert result.url == "" and result.status == "missing", result
            assert result.attempt == 3, result

            browser.close()
    finally:
        server.shutdown()

    print("share url capture: OK")


if __name__ == "__main__":
    main()

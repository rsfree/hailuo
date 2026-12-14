#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真实浏览器传输层（Playwright + Chromium）：请求从站内页面上下文发出。

## 为什么需要它

上游 `hailuoai.video` 的边缘防护是 **Akamai Bot Manager**（拦截页 403 带
`Reference #18.…` 与 `errors.edgesuite.net`，首访种下 `_abck` / `bm_sz` /
`ak_bmsc`）。它逐请求做概率评分：仅伪装 TLS/UA（curl_cffi chrome）时，建单接口
单次通过率实测只有约 45~60%（2026-12-15，node-0 / node-3 两个出口一致）。
拦截发生在建单之前（不建单、不计费）。

真实 Chromium 打开同源页面 ⇒ 页面脚本执行 Akamai 的 sensor 采集并持续上报，
`_abck` 等会话证据由浏览器自己维护；**在页面上下文里 `fetch()`** 发出的请求，
Cookie / UA / TLS / HTTP2 / 头顺序全部与站内前端 XHR 一致。这是目前唯一能把
通过率拉到接近 100% 的路径（2026-12-15 实测）。

## 进程模型

Playwright 同步 API 绑定创建它的线程 ⇒ 用**单线程执行器**（ThreadPoolExecutor
max_workers=1）独占一个 Chromium，所有调用投递到该线程串行执行。
本服务 gunicorn 单 worker（见 `gunicorn_conf.py`），因此进程内**共享一个**
`BrowserTransport` 实例（由 `credentials._browser_for` 持有），多账号复用同一页面。

## 失败语义（与 `_send` 的契约对齐）

- `fetch` 超时（AbortController）⇒ `httpx.ReadTimeout`
- 页面 / 浏览器不可用、启动失败 ⇒ `httpx.ConnectError`
- 任何 HTTP 状态码（含 403 WAF 页）⇒ 以正常响应返回。WAF 判定与重试仍由
  `HailuoClient.request()` / coordinator 负责 —— 本层**不偷偷重试**计费请求。
  被 WAF 拦（403 + HTML）时置 `_needs_reload`，下一次调用前重载页面重新过一遍。
"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import httpx
from loguru import logger

#: 页面 URL（预热/承载 fetch 的同源页面）。默认与本项目抓包页面一致。
DEFAULT_PAGE = "https://hailuoai.video/zh-Intl/create/image-generation"

#: 不允许通过 fetch 设置的请求头（浏览器会自动维护，硬设既无效又显得可疑）。
_FORBIDDEN = {
    "origin", "referer", "cookie", "host", "content-length", "connection",
    "accept-encoding", "user-agent", "priority",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
    "sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site",
}

#: 在页面上下文里发 fetch。返回 {status, text}；失败返回 {error}。
_FETCH_JS = """
async ({url, method, body, headers, timeoutMs}) => {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const init = {method, headers: headers || {}, credentials: 'include', signal: ctl.signal};
    if (body !== null && method !== 'GET' && method !== 'HEAD') init.body = body;
    const r = await fetch(url, init);
    const text = await r.text();
    return {status: r.status, text: text};
  } catch (e) {
    return {error: String((e && e.name) || e)};
  } finally {
    clearTimeout(timer);
  }
}
"""

#: 去掉自动化特征：navigator.webdriver。真实 Chrome 里它是 undefined。
_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
"""


def _looks_like_markup(text: str) -> bool:
    """响应体是不是一张 HTML 页面（与 client._looks_like_markup 同判据）。"""
    return (text or "").lstrip()[:64].lower().startswith("<")


@dataclass
class BrowserResponse:
    """最小响应对象：与 httpx.Response / curl_cffi Response 同形（status_code/text/json）。"""

    status_code: int
    text: str
    headers: dict[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        return json.loads(self.text)


class BrowserTransport:
    """进程内共享的 Chromium 会话：在站内页面上下文里执行 fetch。"""

    def __init__(
        self,
        *,
        page_url: str = DEFAULT_PAGE,
        timeout: float = 35.0,
        navigation_timeout: float = 45.0,
        headless: bool = True,
        viewport: tuple[int, int] = (1440, 900),
        locale: str = "zh-CN",
        timezone_id: str = "Asia/Shanghai",
        user_agent: str | None = None,
        warm_wait_ms: int = 1500,
    ) -> None:
        self._page_url = page_url
        self._origin = "/".join(page_url.split("/")[:3])
        self._timeout = timeout
        self._nav_timeout = navigation_timeout
        self._headless = headless
        self._viewport = viewport
        self._locale = locale
        self._timezone_id = timezone_id
        self._user_agent = user_agent
        self._warm_wait_ms = warm_wait_ms
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hailuo-browser")
        self._lock = threading.Lock()
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._closed = False
        #: 被 WAF 拦（403 + HTML）后置位：下次请求前重载页面，让 sensor 脚本重新过一遍。
        self._needs_reload = False
        #: 观测用计数（/panel 系统页或排查时读）。
        self.stats: dict[str, int] = {"requests": 0, "blocked": 0, "reloads": 0, "starts": 0}

    # ------------------------------------------------------------------ 公开 API

    def request(
        self,
        method: str,
        url: str,
        data: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> BrowserResponse:
        """在页面上下文里执行一次 fetch。同步阻塞（调用方通常已串行）。"""
        if self._closed:
            raise httpx.ConnectError("浏览器传输层已关闭")
        eff_timeout = float(timeout or self._timeout)
        with self._lock:
            fut = self._executor.submit(
                self._request_sync, method.upper(), url, data, headers or {}, eff_timeout)
            try:
                return fut.result(timeout=eff_timeout + self._nav_timeout + 15.0)
            except TimeoutError as e:  # concurrent.futures.TimeoutError == TimeoutError
                raise httpx.ReadTimeout(f"浏览器执行超时（>{eff_timeout:.0f}s）") from e

    def recover(self) -> None:
        """被 WAF 拦后的恢复信号：下一次请求前重载页面（非阻塞）。"""
        self._needs_reload = True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._executor.submit(self._close_sync).result(timeout=25.0)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"浏览器关闭异常（已忽略）：{type(e).__name__}: {e}")
        self._executor.shutdown(wait=False)

    # ------------------------------------------------------------------ 浏览器线程内

    def _ensure_page(self) -> None:
        """在浏览器线程内调用：确保有存活的 page（必要时启动/重建 Chromium）。"""
        page = self._page
        if page is not None:
            try:
                if not page.is_closed():
                    return
            except Exception as e:  # noqa: BLE001
                logger.debug(f"页面状态检查失败（将重建）：{type(e).__name__}: {e}")
        self._teardown_quietly()
        from playwright.sync_api import sync_playwright  # noqa: PLC0415

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=self._headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        )
        version = str(getattr(self._browser, "version", "") or "131")
        major = version.split(".")[0]
        ua = self._user_agent or (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
        )
        self._context = self._browser.new_context(
            locale=self._locale,
            timezone_id=self._timezone_id,
            viewport={"width": self._viewport[0], "height": self._viewport[1]},
            user_agent=ua,
        )
        self._context.add_init_script(_STEALTH_JS)
        self._page = self._context.new_page()
        self.stats["starts"] += 1
        self._goto_page()
        logger.info(f"浏览器传输层已启动：Chromium {version}，页面 {self._page_url}")

    def _goto_page(self) -> None:
        """打开（或重载）页面，等 Akamai sensor 脚本上报。失败 ⇒ ConnectError。"""
        try:
            self._page.goto(self._page_url, wait_until="domcontentloaded",
                            timeout=int(self._nav_timeout * 1000))
            self._page.wait_for_timeout(self._warm_wait_ms)
            self._needs_reload = False
            self.stats["reloads"] += 1
        except Exception as e:  # noqa: BLE001
            raise httpx.ConnectError(
                f"浏览器打开上游页面失败：{type(e).__name__}: {e}") from e

    def _request_sync(
        self, method: str, url: str, data: bytes | str | None,
        headers: dict[str, str], timeout: float,
    ) -> BrowserResponse:
        self._ensure_page()
        if self._needs_reload:
            try:
                self._goto_page()
            except Exception as e:  # noqa: BLE001
                # 重载失败不阻断本次（页面还在），让请求照发、结果说话
                logger.debug(f"页面重载失败（已忽略）：{type(e).__name__}: {e}")
        if data is None:
            body = None
        elif isinstance(data, (bytes, bytearray)):
            body = bytes(data).decode("utf-8", "replace")
        else:
            body = str(data)
        clean_headers = {k: v for k, v in headers.items() if k.lower() not in _FORBIDDEN}
        arg = {
            "url": url, "method": method, "body": body,
            "headers": clean_headers, "timeoutMs": int(timeout * 1000),
        }
        try:
            out = self._page.evaluate(_FETCH_JS, arg)
        except Exception as e:  # noqa: BLE001
            # 页面崩溃/被关 ⇒ 丢弃 page，下一次调用重建
            self._page = None
            raise httpx.ConnectError(f"浏览器执行 fetch 失败：{type(e).__name__}: {e}") from e
        if not isinstance(out, dict):
            raise httpx.ConnectError(f"浏览器 fetch 返回异常：{type(out).__name__}")
        if "error" in out:
            err = str(out.get("error"))
            if "Abort" in err or "Timeout" in err:
                raise httpx.ReadTimeout(f"浏览器 fetch 超时：{err}")
            raise httpx.ConnectError(f"浏览器 fetch 失败：{err}")
        self.stats["requests"] += 1
        resp = BrowserResponse(int(out.get("status") or 0), str(out.get("text") or ""))
        if resp.status_code in (403, 405, 406) and _looks_like_markup(resp.text):
            self.stats["blocked"] += 1
            self._needs_reload = True
        return resp

    def _teardown_quietly(self) -> None:
        for obj, name in ((self._context, "close"), (self._browser, "close"), (self._pw, "stop")):
            if obj is None:
                continue
            try:
                getattr(obj, name)()
            except Exception as e:  # noqa: BLE001
                logger.debug(f"浏览器资源清理失败（已忽略）：{type(e).__name__}: {e}")
        self._page = self._context = self._browser = self._pw = None

    def _close_sync(self) -> None:
        self._teardown_quietly()
        logger.info("浏览器传输层已关闭")


__all__ = ["BrowserResponse", "BrowserTransport", "DEFAULT_PAGE"]

# -*- coding: utf-8 -*-
"""web_bundle.py —— 前端静态契约的读取帮手（纯标准库，2026-10-19 结构重构）。

背景：前端已从「app.js + style.css」拆成按域组织的模块树：
    admin/web/index.html  只留壳 + 按顺序的 <link>/<script>
    admin/web/js/**       经典 script（顺序 = index.html 里的顺序 = 浏览器执行顺序）
    admin/web/css/**      按 cascade 顺序拆分

所以静态契约测试**不要再写死读某个文件**：一律用这里的函数，
顺序从 index.html 解析；以后加模块/调整拆分只改 index.html，测试不用再动。

用法（tests_*.py）：
    from web_bundle import web_js_text, web_css_text, web_js_files, web_css_files
    js = web_js_text(BASE / "admin" / "web")
    for f in web_js_files(WEB): subprocess.run(["node", "--check", str(f)])
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

_WEB_JS_RE = re.compile(r'<script[^>]+src="(/js/[^"]+\.js)"', re.I)
_WEB_CSS_RE = re.compile(r'<link[^>]+href="(/css/[^"]+\.css)"', re.I)


def web_asset_paths(web_dir, kind: str = "js") -> list:
    """按 index.html 里的加载顺序返回 [(相对路径, 绝对 Path)]。kind = "js" / "css"。"""
    root = Path(web_dir)
    html = (root / "index.html").read_text(encoding="utf-8")
    rels = (_WEB_JS_RE if kind == "js" else _WEB_CSS_RE).findall(html)
    return [(rel, root / rel.lstrip("/")) for rel in rels]


def web_js_files(web_dir) -> list:
    """按加载顺序的 js 文件绝对路径列表。"""
    return [p for _rel, p in web_asset_paths(web_dir, "js")]


def web_css_files(web_dir) -> list:
    return [p for _rel, p in web_asset_paths(web_dir, "css")]


def _web_bundle_text(web_dir, kind: str) -> str:
    parts = []
    for rel, p in web_asset_paths(web_dir, kind):
        if not p.is_file():
            raise AssertionError("index.html 引用了不存在的文件：%s" % rel)
        parts.append(p.read_text(encoding="utf-8"))
    if not parts:
        raise AssertionError("index.html 里没有找到 %s 资源引用（拆分后应引用 /%s/…）"
                             % (kind, kind))
    return "\n".join(parts)


def web_js_text(web_dir) -> str:
    """所有前端 JS 按加载顺序拼起来的文本（静态契约做 substring 断言用它）。"""
    return _web_bundle_text(web_dir, "js")


def web_css_text(web_dir) -> str:
    return _web_bundle_text(web_dir, "css")


def node_check_all(web_dir, node: str | None = None) -> tuple:
    """对 index.html 引用的**每个** js 跑 node --check。

    返回 (status, failures)：status=True 全过 / False 有失败 / None 没装 node（调用方跳过）。
    failures = [(文件名, stderr 前 300 字)]，方便测试直接打印。
    """
    exe = node or shutil.which("node")
    if not exe:
        return (None, [])
    bad = []
    for p in web_js_files(web_dir):
        r = subprocess.run([exe, "--check", str(p)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.returncode != 0:
            bad.append((p.name, (r.stderr or "")[:300]))
    return (not bad, bad)

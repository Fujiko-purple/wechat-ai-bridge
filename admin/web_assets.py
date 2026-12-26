# -*- coding: utf-8 -*-
"""前端静态资源的版本号 / 禁缓存头（task-96；2026-10-04 抽出成模块）。

为什么要抽出来：`/api/asset_version` 这个只读接口要跟注入到 index.html 的 `?v=` **用同一个实现**
（两份算法一旦漂移，前端版本自检就会误报「有新版本」）。放这里让 webapp 和 routers 都能引。
"""
import hashlib
import re
from pathlib import Path
from legacy_paths import ADMIN_WEB_DIR

WEB_DIR = ADMIN_WEB_DIR
NO_CACHE = "no-cache, must-revalidate"

#: index.html 里的静态引用（拆分后是 /js/**、/css/**，数量可变）
_ASSET_REF_RE = re.compile(r'((?:src|href))="(/(?:js|css)/[^"?#]+)"')


def _asset_files() -> list:
    """前端全部静态资源（按固定顺序）—— index.html + js/**/*.js + css/**/*.css。

    2026-10-19 结构重构：前端从「app.js + style.css 两个文件」拆成按域组织的模块树，
    版本号必须覆盖**所有**文件（任何一个变了都要让 ?v= 变），不能只盯着两个固定名字。
    """
    files = [WEB_DIR / "index.html"]
    for sub in ("js", "css"):
        d = WEB_DIR / sub
        if d.is_dir():
            files.extend(sorted(p for p in d.rglob("*") if p.is_file()))
    return files


def versioned_html(html: str, v: str | None = None) -> str:
    """给 index.html 里所有 /js/** /css/** 引用加 ?v=，并注入 <meta name="asset-version">。

    为什么要有（2026-10-19 审计 LOW-2）：index.html 有两个直出方 ——
    ① bot 内置 webapp（8799）；② launcher（8789，**用户默认入口**）。
    以前只有 ① 注入 ?v=，从 8789 打开时实际没有版本戳（属口径不一致/死代码感）。
    现在两边都调这一个函数，算法只有一份。
    注入失败绝不抛（页面要能打开）：调用方可以 try/except 后回退原文。
    """
    v = str(v if v is not None else asset_version())
    if not v:
        return html
    out = _ASSET_REF_RE.sub(lambda m: '%s="%s?v=%s"' % (m.group(1), m.group(2), v), html)
    if 'name="asset-version"' not in out:
        out = out.replace("<head>",
                          '<head>\n<meta name="asset-version" content="%s">' % v, 1)
    return out


def asset_version() -> str:
    """前端版本号 = 所有静态资源的 (相对路径, mtime, size) 聚合指纹。

    任何一个文件变 -> 指纹变 -> 注入的 ?v= 变 -> 浏览器必然重新下载（普通 F5 就生效）。
    取不到（目录还没拆 / 读失败）就返回 '0'（退回「每次校验」，不影响正确性）。
    """
    try:
        out = []
        for p in _asset_files():
            st = p.stat()
            out.append("%s:%d:%d" % (p.relative_to(WEB_DIR).as_posix(),
                                     int(st.st_mtime), int(st.st_size)))
        return hashlib.sha1("|".join(out).encode("utf-8")).hexdigest()[:16]
    except Exception:                                          # noqa: BLE001
        return "0"

# -*- coding: utf-8 -*-
"""admin/tests/tests_banner_bindings.py —— 「渲染 + 监听叠层」这类 bug 的结构守卫

跑法：PYTHONUTF8=1 python -m admin.tests.tests_banner_bindings
背景（2026-12-06 用户）：「这个改为：关闭页面即停止好像有点问题、然后运行日志里面还有一堆内容」。
根因：renderBanner 每拍（心跳 3 秒）都会 patchHtml 一遍再给按钮 addEventListener，
      而 patchHtml 在 HTML 一模一样时**不碰 DOM** -> 旧节点与监听都留着 -> 监听越叠越多，
      点一下「改为：关闭页面即停止」= 几十次 POST，每次再写两条 WARN（日志里那 200 条）。
       那次点击还会弹出 N 条一模一样的 toast。

钉住四件事：
  ① 顶部横幅与群列表的点击**只委托一次**（渲染函数里不许 addEventListener）；
  ② 「关页面即停」这个已废功能的前端入口与后端接口都**不许回来**；
  ③ toast 同一句话不叠加（去重键）；
  ④ patchHtml 的「内容相同就不碰 DOM」这条语义还在（① 的前提）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

WEB = BASE / "admin" / "web"
OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


def rd(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def body_of(src: str, header: str) -> str:
    """粗略取一个函数体（到下一个行首 function 或文件尾）。够用来查「里面有没有 addEventListener」。"""
    i = src.find(header)
    if i < 0:
        return ""
    j = re.search(r"\nfunction ", src[i + len(header):])
    return src[i:i + len(header) + (j.start() if j else len(src))]


def main() -> int:
    html = rd(WEB / "index.html")
    dash = rd(WEB / "js" / "pages" / "10-dashboard.js")
    toolreg = rd(WEB / "js" / "pages" / "55-toolreg.js")
    events = rd(WEB / "js" / "core" / "70-events.js")
    utils = rd(WEB / "js" / "core" / "10-utils.js")
    store = rd(WEB / "js" / "core" / "05-store.js")
    control = rd(BASE / "admin" / "routers" / "control.py")
    webapp = rd(BASE / "admin" / "webapp.py")

    # ---------------- ① 委托绑定
    rb = body_of(dash, "function renderBanner(")
    check(bool(rb), "① renderBanner 还在")
    check("addEventListener" not in rb, "① renderBanner 里没有 addEventListener（渲染只换 HTML）")
    # 2026-12-06（用户：「为啥会有两个停止机器人 是不是多余了」）：横幅里那颗停止按钮已删，
    # 全页只留「机器人控制」里的 #stopBtn 一个入口；横幅纯状态说明，不需要任何绑定。
    check("<button" not in rb, "① 横幅里没有任何按钮（纯状态说明）")
    check("bindBannerOnce" not in dash, "① 横幅无按钮 -> 连委托绑定都不需要（不许加回来）")
    check('id="stopBtn"' in html, "① 全页唯一的停止入口 #stopBtn 在「机器人控制」里")
    check("$('#stopBtn').addEventListener('click', stopBot)" in events,
          "① 那颗唯一的停止按钮绑的是 stopBot（绑一次，在 70-events）")
    check("function bindGroupRowsOnce(" in dash and "_rowsBound" in dash,
          "① 群列表监听只有 bindGroupRowsOnce（_rowsBound 守卫）")
    check("$$('#groupRows [data-msgs]').forEach" not in dash,
          "① 不再每渲染一次就给每颗「看消息」绑监听")
    check("bindGroupRowsOnce();" in dash, "① 渲染后调用委托绑定（不是只定义不调用）")

    # ---------------- ② 已废功能不许回来
    for dead in ("autoStopToggle", "bnOn", "bnBg", "bnCancel"):
        check(dead not in html, "② index.html 里没有 %s" % dead)
    check("setAutoStop" not in toolreg and "setAutoStop" not in events,
          "② setAutoStop 已整体删除（前端不再发那个死请求）")
    check("/api/control/autostop" not in control, "② 后端 autostop 接口已删除")
    check("/api/control/stop" in control and "_do_shutdown" in control,
          "② 显式停止入口 /api/control/stop 仍在（立即停止照常可用）")
    check('log.info("web.stop_on_close=true 已弃用' in webapp,
          "② 弃用提示降成 INFO（不再每点一次刷 WARN）")
    check("关闭本页面：机器人继续跑" in html, "② 设置页改成一句人话（不再有死的开关）")

    # ---------------- ③ toast 去重
    check("_toastText" in utils and "return;" in utils, "③ toast 有去重键（同一句话不叠加）")
    tm = body_of(utils, "function toast(")
    check("_c._toastText === _k" in tm, "③ 命中同文案就直接重新计时返回")

    # ---------------- ④ patchHtml 语义（① 的前提）
    ph = body_of(store, "function patchHtml(")
    check("if (last === html) { return false; }" in ph,
          "④ patchHtml 内容相同就不碰 DOM（所以绝不能在渲染里绑监听）")

    print("")
    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("")
    print("[%s] 共 %d 项检查通过%s" % ("OK" if not BAD else "FAIL", len(OK),
                                   ("" if not BAD else "，%d 项失败" % len(BAD))))
    return 1 if BAD else 0


if __name__ == "__main__":
    raise SystemExit(main())

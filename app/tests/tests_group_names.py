# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from app.group_names import DEFAULT_REFRESH_SEC, GroupNameResolver  # noqa: E402

RESULTS = {"pass": 0, "fail": 0}

GID = "10003@chatroom"
OTHER = "10006@chatroom"


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class FakeReader:
    """最小读通道：只实现 sessions()（与 access.reader / legacy AlphaClient 同形）。"""

    def __init__(self, names=None, *, error=None, delay=0.0, kind=2):
        self.names = dict(names or {})
        self.error = error
        self.delay = delay
        self.kind = kind
        self.calls = 0

    async def sessions(self):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        items = []
        for gid, name in self.names.items():
            it = {"id": gid, "display_name": name}
            if self.kind is not None:
                it["kind"] = self.kind
            items.append(it)
        return items


# ---------------------------------------------------------------- 1) 基本解析
async def case_basic():
    print("\n1) 真实群名优先于配置 label")
    reader = FakeReader({GID: "专业杀猪屠宰场"})
    r = GroupNameResolver(reader, {GID: "正式群"})
    await r.refresh(reason="startup")
    ok(r.resolve(GID) == "专业杀猪屠宰场", "display_name 覆盖配置 label")
    ok(r.real_name(GID) == "专业杀猪屠宰场", "real_name 只返回真实群名")
    ok(r.refresh_ok == 1 and r.refresh_err == 0, "refresh 成功计数 +1")
    ok(reader.calls == 1, "只调用了一次 sessions()")
    ok(r.resolve(OTHER) == OTHER, "未知群 -> 回退 group_id")
    ok(r.resolve(OTHER, fallback="别名") == "别名", "未知群有 fallback -> 用 fallback")
    ok(r.resolve("") == "", "空 ID -> 空串（不炸）")


# ---------------------------------------------------------------- 2) 群改名跟随
async def case_rename():
    print("\n2) 群改名 -> 第二次 refresh 后 resolve 跟随")
    reader = FakeReader({GID: "旧群名"})
    r = GroupNameResolver(reader, {GID: "正式群"})
    await r.refresh()
    ok(r.resolve(GID) == "旧群名", "第一次 refresh -> 旧群名")
    reader.names[GID] = "新群名"
    await r.refresh()
    ok(r.resolve(GID) == "新群名", "第二次 refresh -> 新群名（自动跟随改名）")
    ok(r.resolve(OTHER) == OTHER, "改名不影响其它群")


# ---------------------------------------------------------------- 3) 读失败回退
async def case_error_fallback():
    print("\n3) reader 报错 -> 回退配置 label（不抛异常）")
    reader = FakeReader({GID: "真名"}, error=RuntimeError("alpha down"))
    r = GroupNameResolver(reader, {GID: "正式群"})
    await r.refresh()
    ok(r.resolve(GID) == "正式群", "没有真实群名 -> 回退配置 label")
    ok(r.refresh_err == 1 and "alpha down" in r.last_error, "错误被记录，不抛出")
    ok(r.real_name(GID) == "", "失败时缓存为空（不是脏名字）")

    print("   已有缓存时读失败 -> 保留上一次真实群名")
    reader2 = FakeReader({GID: "真名"})
    r2 = GroupNameResolver(reader2, {GID: "正式群"})
    await r2.refresh()
    reader2.error = RuntimeError("temporary")
    await r2.refresh()
    ok(r2.resolve(GID) == "真名", "读失败保留上一次成功缓存")
    ok(r2.resolve(OTHER) == OTHER, "其它未知群仍回退 ID")


# ---------------------------------------------------------------- 4) 脏数据/边界
async def case_dirty():
    print("\n4) 脏数据与边界")
    reader = FakeReader({
        GID: "",                       # 空名 -> 丢弃
        OTHER: OTHER,                  # 名字等于 ID -> 丢弃
    })
    r = GroupNameResolver(reader, {GID: "实验群"})
    await r.refresh()
    ok(r.resolve(GID) == "实验群", "display_name 为空 -> 回退 label")
    ok(r.resolve(OTHER) == OTHER, "名字等于 ID -> 回退 ID")

    # 非群会话（kind=1）不缓存
    r2 = GroupNameResolver(FakeReader({GID: "联系人昵称"}, kind=1), {GID: "正式群"})
    await r2.refresh()
    ok(r2.resolve(GID) == "正式群", "kind=1（非群）不参与群名解析")

    # 没有 kind，但 id 带 @chatroom -> 当群处理
    r3 = GroupNameResolver(FakeReader({GID: "真名"}, kind=None))
    await r3.refresh()
    ok(r3.resolve(GID) == "真名", "无 kind 时按 @chatroom 认群")

    # is_group 假 -> 跳过；is_group 真 -> 采用
    class FlagReader:
        def __init__(self, flag):
            self.flag = flag
        async def sessions(self):
            return [{"id": GID, "display_name": "真名", "is_group": self.flag}]
    r4 = GroupNameResolver(FlagReader(False), {GID: "正式群"})
    await r4.refresh()
    ok(r4.resolve(GID) == "正式群", "is_group=False 不参与解析")
    r5 = GroupNameResolver(FlagReader(True))
    await r5.refresh()
    ok(r5.resolve(GID) == "真名", "is_group=True 参与解析")

    # WeFlow 应急通道形状：username / displayName / sessionType=="group"
    class WeFlowReader:
        async def sessions(self):
            return [{"username": GID, "displayName": "WeFlow 真名", "sessionType": "group"}]
    r5b = GroupNameResolver(WeFlowReader())
    await r5b.refresh()
    ok(r5b.resolve(GID) == "WeFlow 真名", "WeFlow 形状（username/displayName/sessionType）也能解析")

    # sessions 偶发少一个群：不清掉已有缓存（合并语义）
    reader6 = FakeReader({GID: "真名", OTHER: "另一个群"})
    r6 = GroupNameResolver(reader6)
    await r6.refresh()
    del reader6.names[OTHER]
    await r6.refresh()
    ok(r6.resolve(OTHER) == "另一个群", "sessions 临时缺群 -> 保留缓存（不闪回 ID）")


# ---------------------------------------------------------------- 5) 刷新开关
async def case_refresh_zero():
    print("\n5) refresh_sec=0 -> 不启动定期任务")
    r = GroupNameResolver(FakeReader({GID: "真名"}), refresh_sec=0)
    ok(r.periodic is False, "periodic=False")
    started = await r.start()
    ok(started is False, "start() 返回 False")
    ok(r.task is None, "没有创建后台任务")
    await r.refresh()
    ok(r.resolve(GID) == "真名", "关闭定期后仍可手动 refresh（启动时那一次）")

    print("   负数按关闭处理 / 默认值 300 秒")
    ok(GroupNameResolver(refresh_sec=-5).periodic is False, "负数 -> 关闭定期")
    ok(GroupNameResolver().refresh_sec == DEFAULT_REFRESH_SEC, "默认 300 秒")
    ok(DEFAULT_REFRESH_SEC == 300.0, "DEFAULT_REFRESH_SEC=300")


async def case_periodic_start():
    print("\n6) refresh_sec>0 -> 起后台任务，stop 能收掉")
    reader = FakeReader({GID: "真名"})
    r = GroupNameResolver(reader, refresh_sec=30)
    ok(r.periodic is True, "periodic=True")
    await r.refresh()
    started = await r.start(refresh_first=False)
    ok(started is True and r.task is not None, "start() 创建任务")
    ok(await r.start(refresh_first=False) is False, "重复 start() 不会起第二个任务")
    await asyncio.sleep(0)                     # 让任务真正跑起来
    await r.stop()
    ok(r.task is None, "stop() 清掉任务句柄")
    ok(reader.calls == 1, "任务还在 sleep，没有多余的 sessions() 调用")


# ---------------------------------------------------------------- 7) 消息顺带更新
async def case_note_message():
    print("\n7) 消息里带群名 -> 顺手更新（轮询/SSE 路径）")
    changes = []
    r = GroupNameResolver(FakeReader(), {GID: "正式群"}, refresh_sec=0)
    r.set_on_change(lambda gid, name: changes.append((gid, name)))
    got = r.note_message({"sessionId": GID, "session_name": "消息里的群名"}, GID)
    ok(got == "消息里的群名", "session_name 被识别")
    ok(r.resolve(GID) == "消息里的群名", "resolve 立刻跟随")
    ok(changes == [(GID, "消息里的群名")], "on_change 回调收到变化")

    got2 = r.note_message({"sessionId": GID, "room": {"id": GID, "display_name": "嵌套群名"}})
    ok(got2 == "嵌套群名", "嵌套 room.display_name 也被识别")
    ok(r.resolve(GID) == "嵌套群名", "嵌套更新生效")

    before = r.resolve(GID)
    got3 = r.note_message({"sessionId": GID, "sender_name": "张三", "content": "hi"})
    ok(got3 == "" and r.resolve(GID) == before, "sender_name 不会被当成群名")

    ok(r.note_name(GID, "同名") is True, "note_name 首次 -> True")
    ok(r.note_name(GID, "同名") is False, "note_name 重复 -> False（不重复触发回调）")

    def boom(gid, name):
        raise RuntimeError("callback boom")
    r.set_on_change(boom)
    try:
        changed = r.note_name(GID, "回调炸了也不影响")
        ok(changed is True, "on_change 抛异常被吞掉，更新照常完成")
        ok(r.resolve(GID) == "回调炸了也不影响", "回调异常不影响缓存")
    except Exception:
        ok(False, "on_change 异常不应该冒出来")


# ---------------------------------------------------------------- 8) no reader / 并发 / 超时
async def case_edge():
    print("\n8) 没有 reader / 并发 refresh / 超时")
    r = GroupNameResolver(None, {GID: "正式群"})
    snap = await r.refresh()
    ok(snap == {} and r.resolve(GID) == "正式群", "没有 reader -> 不报错，回退 label")

    class SlowReader:
        def __init__(self):
            self.calls = 0
        async def sessions(self):
            self.calls += 1
            await asyncio.sleep(0.02)
            return [{"id": GID, "display_name": "真名", "kind": 2}]
    slow = SlowReader()
    r2 = GroupNameResolver(slow, timeout=1.0)
    await asyncio.gather(r2.refresh(), r2.refresh())
    ok(slow.calls == 2, "并发 refresh 各调用一次 sessions()")
    ok(r2.resolve(GID) == "真名", "并发后缓存正确")

    class HangReader:
        async def sessions(self):
            await asyncio.sleep(5)
            return []
    r3 = GroupNameResolver(HangReader(), {GID: "正式群"}, timeout=0.05)
    await r3.refresh()
    ok(r3.resolve(GID) == "正式群", "sessions 超时 -> 回退 label（不挂死）")
    ok("TimeoutError" in r3.last_error or "timeout" in r3.last_error.lower(),
       "超时被记录到 last_error")

    # 返回非 dict 的脏条目也不炸
    class DirtyReader:
        async def sessions(self):
            return [None, 1, "x", {"id": GID, "display_name": "真名", "kind": 2}]
    r4 = GroupNameResolver(DirtyReader())
    await r4.refresh()
    ok(r4.resolve(GID) == "真名", "脏条目被跳过，正常条目仍生效")

    # 模块级单例的兜底（测试不配置 reader，就是 label -> id）
    from app import group_names as mod
    ok(mod.resolve(OTHER, fallback="别名") in ("别名", OTHER),
       "模块级 resolve 未注入 reader 时不抛异常")


async def main_async():
    await case_basic()
    await case_rename()
    await case_error_fallback()
    await case_dirty()
    await case_refresh_zero()
    await case_periodic_start()
    await case_note_message()
    await case_edge()


def main():
    logging.basicConfig(level=logging.CRITICAL)   # 测试输出干净；失败由断言检查
    asyncio.run(main_async())
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""工具规划 / 记忆收尾的辅助模型配置（全 fake，不发网络）。"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ.setdefault("WXBOT_DATA_ROOT", tempfile.mkdtemp(prefix="wxb-aux-models-"))

from llm.aux_chain import AUX_META, aux_eff_defaults       # noqa: E402
from llm.brain import Brain                                # noqa: E402

OK, BAD = [], []


def ok(cond, name):
    (OK if cond else BAD).append(name)


SETTINGS = {
    "providers": [{"id": "p1", "name": "P1", "base_url": "http://p1/v1",
                   "api_key": "k1", "models": [{"id": "m1"}]},
                  {"id": "p2", "name": "P2", "base_url": "http://p2/v1",
                   "api_key": "k2", "models": [{"id": "m2"}]}],
    "aux": {
        "toolplan": {"provider": "p1", "model": "m1"},
        "memory": {"provider": "p2", "model": "m2", "default_timeout": 9},
    },
}


class FakeBrain:
    pass


def make_brain(settings):
    b = object.__new__(Brain)
    b._cfg = {"base_url": "http://main/v1", "api_key": "main-key"}
    b.model = "main-model"
    b.ttfb_timeout = 15
    b._read_ai_settings = lambda: settings
    b.calls = []

    async def fake_chat(msgs, **kw):
        b.calls.append(("chat", kw))
        return "resp", {"name": "main", "model": "main-model"}

    async def fake_chain(msgs, *, chain, aux_key="", **kw):
        b.calls.append(("chain", aux_key, list(chain)))
        return "resp", {"name": "aux", "model": chain[0].get("model", "")}

    b._chat = fake_chat
    b._chat_chain = fake_chain
    return b


async def main():
    b = make_brain(SETTINGS)
    await b._aux_chat("toolplan", [{"role": "user", "content": "hi"}])
    ok(b.calls and b.calls[0][0] == "chat",
       "toolplan 单家配置走 only_provider")
    ok(b.calls[0][1].get("only_provider", (None, None, None))[2] == "m1",
       "toolplan 选中配置模型 m1")
    ok(b._aux_model("memory") == "m2", "memory 选中配置模型 m2")

    b2 = make_brain({"providers": [], "aux": {}})
    await b2._aux_chat("memory", [])
    ok(b2.calls and b2.calls[0][0] == "chat", "未配置时走主链，行为不变")
    ok(b2._aux_model("toolplan") == "main-model", "未配置时记录主模型")

    ok("toolplan" in AUX_META and "memory" in AUX_META, "辅助任务元数据含两个新角色")
    d = aux_eff_defaults({}, {})
    ok(d.get("toolplan") == 6.0 and d.get("memory") == 8.0, "新角色有默认时长")

    print()
    if BAD:
        for name in BAD: print("[FAIL]", name)
        raise SystemExit(1)
    print("[OK] 共 %d 项检查通过" % len(OK))


if __name__ == "__main__":
    asyncio.run(main())

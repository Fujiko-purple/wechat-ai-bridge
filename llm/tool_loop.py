# -*- coding: utf-8 -*-
"""执行模型发起的原生 tool_calls，并把结果喂回模型（llm/tool_loop.py）。

从 Brain._run_memory_tools 搬出；Brain 只保留门面。模型调用/用量记账通过
ToolLoopRuntime 注入，避免模块反向依赖 Brain。
"""
from __future__ import annotations

import json
import logging
import time

from llm.support.caps import _prov_name
from prompts import prompt_log

log = logging.getLogger("bot")
_REGISTRY_TOOL_NAMES = ("search", "summary", "kb")


class ToolLoopRuntime:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


async def run_memory_tools(rt,
    msgs :list [dict ],assistant_msg ,calls ,temperature :float ,
    max_tokens :int ,group_id :str ="",speaker :str ="",extra :dict |None =None ,
    pics :list |None =None ,vision_note :str ="",
    )->str :
        """执行模型发起的工具调用，把结果喂回去，再拿最终回复。

        按工具名走不同分支：
          · save_memory -> learn.execute（写知识库）
          · web_search  -> web_tools.execute（联网搜）
          · search / summary / kb -> DEFAULT_REGISTRY.call_tool（公共工具注册表，阶段 7）
          · get_weather / get_hot_topics —— 🔴 2026-10-06（用户要求：只留 web_search）**已摘掉工具定义**
            （模型看不到）；web_tools.execute 里的分发**照旧保留**，旧名字发来也能跑，恢复只需加回定义。
        """
        import json as _json

        target =rt ._memory_target (group_id )

        # 1) 把模型这次的 assistant 消息（含 tool_calls）放回对话
        msgs .append ({
        "role":"assistant",
        "content":assistant_msg .content or "",
        "tool_calls":[
        {
        "id":tc .id ,
        "type":"function",
        "function":{"name":tc .function .name ,"arguments":tc .function .arguments },
        }
        for tc in calls [:rt .learn_max_calls ]
        ],
        })

        # 2) 逐个执行，把结果作为 tool 消息喂回去
        tool_events :list [dict ]=[]
        for tc in calls [:rt .learn_max_calls ]:
            name =getattr (tc .function ,"name","")or ""
            _t_tool =time .perf_counter ()
            try :
                if name =="save_memory":
                    from memory import learn
                    result =await learn .execute (rt .store ,target ,speaker ,tc .function .arguments ,
                    request_id =prompt_log .current_request_id (),
                    model =rt .model )
                    # 2026-10-29：本轮主回复已经写过记忆 -> 发送后的 Memory Worker 必须跳过（防双写）
                    try :
                        from memory import worker as _memory_worker
                        _memory_worker.mark_main_reply_wrote(prompt_log.current_request_id())
                    except Exception:  # noqa: BLE001
                        pass
                    log .info (
                    f"📝 自动记忆 [{result .get ('action')}] "
                    f"{result .get ('title')or tc .function .arguments } — {result .get ('message')}"
                    )
                elif name in _REGISTRY_TOOL_NAMES :
                # 阶段 7：公共工具注册表（search/summary/kb）。
                # 参数是模型给的 JSON 字符串 -> 解析成 dict；坏 JSON 不调工具，直接回错误结果。
                    from app import tool_registry as _tools
                    raw =getattr (tc .function ,"arguments","")or "{}"
                    try :
                        args =_json .loads (raw )if isinstance (raw ,str )else dict (raw )
                    except Exception :
                        args =None
                    if not isinstance (args ,dict ):
                        result ={"ok":False ,"success":False ,
                        "message":"工具参数不是合法 JSON 对象",
                        "text":"工具参数解析失败，别编，按没查到回答"}
                    else :
                        out =await _tools .DEFAULT_REGISTRY .call_tool (
                        name ,args ,rt .account_id ,group_id =group_id )
                        if isinstance (out ,dict ):
                            result =dict (out )
                            result .setdefault ("ok",True )
                        else :
                            result ={"ok":True ,"result":out }
                        log .info (f"🧰 公共工具 {name } -> ok={result .get ('ok')} "
                        f"count={result .get ('count','-')}")
                else :
                    import llm .web_tools as web_tools
                    # ⚠️ 这行不能少：让 web_tools 知道"现在在哪个群" ——
                    #    搜索的 token 记账、每日上限都是**按群分桶**的。
                    #    不加的话会退化成"全局一个桶"（仍然生效，但按群分不开）。
                    if hasattr (web_tools ,"set_context"):
                        web_tools .set_context (group_id )
                    result =await web_tools .execute (name ,tc .function .arguments )
                    log .info (f"🌐 工具 {name } -> ok={result .get ('ok')} "
                    f"{(result .get ('text')or result .get ('error')or '')[:60 ]}")
            except Exception as e :
                log .warning (f"工具 {name } 执行失败：{e }")
                # code 来自 ToolError（如 backend_not_bound / invalid_args），前端/日志可消费；
                # 普通异常没有 code -> 空串（保持与 web_tools 失败同形）。
                result ={"ok":False ,"success":False ,
                "code":str (getattr (e ,"code","")or ""),
                "message":f"执行失败：{e }",
                "text":f"工具执行失败（{e }），别编，直接说查不到"}
                # 2026-10-18（用户要求省 token）：有 text 的工具结果**只发 {ok, text}** ——
                # data 是 text 的结构化重复（Tavily 5 条结果两边各一份），模型读 text 就够；
                # 前端记录仍保留完整 data（不影响页面查看）。

            try :
                _tool_ms =round ((time .perf_counter ()-_t_tool )*1000.0 ,1 )
            except Exception :# noqa: BLE001
                _tool_ms =0.0
            _res_text =""
            if isinstance (result ,dict ):
                _res_text =str (result .get ("text")or result .get ("error")or "")
            _ev ={
            "name":name ,
            "ms":_tool_ms ,
            "ok":bool (result .get ("ok"))if isinstance (result ,dict )else True ,
            "error":(""if not isinstance (result ,dict )else
            str (result .get ("error")or result .get ("code")or "")[:200 ]),
            "args_chars":len (str (getattr (tc .function ,"arguments","")or "")),
            "result_chars":len (_res_text ),
            }
            # 2026-10-24（用户）：网页上要能看出 web_search 实际由哪家搜索服务商完成。
            # Tavily/Exa/Parallel 在 data.provider；模型链在 data.via / data.model。
            _data =result .get ("data")if isinstance (result ,dict )else None
            if isinstance (_data ,dict ):
                _via =str (_data .get ("provider")or _data .get ("via")or "")
                _sm =str (_data .get ("model")or "")
                if _via :
                    _ev ["provider"]=_via [:80 ]
                if _sm :
                    _ev ["search_model"]=_sm [:120 ]
                if _data .get ("strategy"):
                    _ev ["strategy"]=str (_data .get ("strategy"))[:40 ]
            tool_events .append (_ev )
            prompt_log .set_tool_events (list (tool_events ))
            _model_result =result
            if isinstance (result ,dict )and result .get ("text")and "data"in result :
                _model_result ={k :v for k ,v in result .items ()if k !="data"}
            msgs .append ({
            "role":"tool",
            "tool_call_id":tc .id ,
            # 🔴 2026-10-11（实证：三次调用都在重复要同一个 web_search、从不写正文）：模型拿到
            #    「没查到」后想再搜，而本函数只给一轮工具 -> 一直要、不产出正文。明确说「就这一次」。
            "content":_json .dumps (_model_result ,ensure_ascii =False )
            +"\n（本轮只提供这一次工具结果：请**直接**用已有信息回答，"
            "不要再请求工具；确实没查到就照实说没查到。）",
            })

            # 3) 让模型基于工具结果组织最终回复
        try :
        # 这里只重试"第二次模型调用"：工具**已经执行完**（就在上面，只跑一次），
        # 所以换家重发不会重复写库 —— 这正是不能学类脑娘"把工具循环包进重试"的原因。
        # ⚠️ task-93：沿用**第一次那套** extra（带图请求的挡位），别在这里退回全局挡位
            resp2 ,_prov2 =await rt ._chat (
            msgs ,temperature =temperature ,max_tokens =max_tokens ,
            kind ="reply",group_id =group_id ,speaker =speaker ,
            # 🔴 task-130①：工具轮也带同样的图素材（让每一家再判一次能力）
            pics =pics or [],vision_note =vision_note ,
            **(lambda _e :{k :v for k ,v in _e .items ()if k not in ("tools","tool_choice")})(extra if extra is not None else rt ._request_extra ()),
            )
            rt ._record_usage (resp2 ,"reply",group_id =group_id ,speaker =speaker ,
            model =_prov2 ["model"],provider =_prov_name (_prov2 ))
            _t2 =(resp2 .choices [0 ].message .content or "").strip ()

            #    有时 391 字、有时 0 字（只出 50 tok，多是思考）。工具已经执行完了，
            #    再问一次**不会重复搜索**，所以这里补一次；模型偶尔抽风不至于让群里收不到字。
            if not _t2 :
                log .warning ("⚠️ 工具后二跳空正文（出 %s tok）-> 再问一次",
                getattr (getattr (resp2 ,"usage",None ),"completion_tokens","?"))
                resp3 ,_p3 =await rt ._chat (
                msgs ,temperature =temperature ,max_tokens =max_tokens ,
                kind ="reply",group_id =group_id ,speaker =speaker ,
                pics =pics or [],vision_note =vision_note ,
                **(lambda _e :{k :v for k ,v in _e .items ()if k not in ("tools","tool_choice")})(extra if extra is not None else rt ._request_extra ()),
                )
                rt ._record_usage (resp3 ,"reply",group_id =group_id ,speaker =speaker ,
                model =_p3 ["model"],provider =_prov_name (_p3 ))
                _t2 =(resp3 .choices [0 ].message .content or "").strip ()
            if not _t2 :

            #    否则 bot.py 只能发表情兜底，群里看着就是「问了不理」。
            #    ⚠️ 这是最后的保险丝，不是常用路径：正常应该由模型自己说话。
                log .warning ("⚠️ 三跳全空 -> 用保险丝文案回复（提示词 %d 字、输入可能已超上下文）",
                sum (len (str (m .get ("content")or ""))for m in msgs ))
                _t2 ="（我搜了一圈没找到能站得住的说法，先不瞎编 —— 你换个问法我再试）"
            return _t2
        except Exception as e :
            log .warning (f"记忆后的二次生成失败，退回工具调用前的文本：{e }")
            # ⚠️ 只发工具调用的那一轮，assistant_msg.content 是空的 -> 这里**也要有保险丝**，
            #    否则异常路径又变成「问了不理」（这就是 A 审计要找的反例）。
            return ((assistant_msg .content or "").strip ()
            or "（我这轮卡住了 —— 你换个问法我再试）")

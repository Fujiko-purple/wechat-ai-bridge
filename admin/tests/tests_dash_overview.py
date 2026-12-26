# -*- coding: utf-8 -*-

import json
import logging
import os
import shutil
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))


_TMP = Path(tempfile.mkdtemp(prefix='dash-overview-')).resolve()
os.environ['WXBOT_DATA_ROOT'] = str(_TMP / 'data')
os.environ['WXBOT_TEST'] = '1'
for _k in ('BOT_USE_SELECTED', 'BOT_ACCOUNT'):
    os.environ.pop(_k, None)

import admin.webapp as _webapp                                    # noqa: E402
from accounts.group_authority import LoadedConfig                  # noqa: E402
from admin.routers import _shared, dash as _router_dash            # noqa: E402
from storage.store import Store                                    # noqa: E402

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:                                                  # noqa: BLE001
    pass

RESULTS = {'pass': 0, 'fail': 0}
G_MAIN = 'g_main@chatroom'
G_EXTRA = 'g_extra@chatroom'
LABEL_MAIN = '正式群'
#: 一条**超长**消息：用来钉「last_text 不许截断」（取数层砍了，首页就只看到前半句）
LONG_TEXT = '早' + '呀' * 300

LAT = (1000, 5000, 19000, 20000, 39999, 40000, 59999, 60000, 89999, 90000)


def ok(cond, msg):
    if cond:
        RESULTS['pass'] += 1
        print('  [OK] ' + msg)
    else:
        RESULTS['fail'] += 1
        print('  [FAIL] ' + msg)


def _today_start():
    """本地自然日 00:00（口径必须和 webapp._today_start_ts 一致，否则今天的断言会飘）。"""
    t = time.localtime()
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))


def _hour_start():
    """本地整点（口径同 store.usage_hourly）。"""
    t = time.localtime()
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, 0, 0, 0, 0, -1)))


def _usage_row(st, ts, kind='reply', p=10, c=20, ok=1, tokens_known=1, ms=0,
               model='m1', gid='', speaker='', rid=''):
    """直接插一行 usage：usage_add 只能记「现在」，造不出「昨天此刻」这种历史。"""
    st._conn.execute(
        'INSERT INTO usage (ts, model, kind, prompt_tokens, completion_tokens, total_tokens, '
        'group_id, speaker, provider, ok, error, tokens_known, request_id, elapsed_ms) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (int(ts), model, kind, int(p), int(c), int(p) + int(c), gid, speaker, 'prov',
         int(ok), '', int(tokens_known), rid, int(ms)))
    st._conn.commit()


def _seed(st, now):
    """造一屏能验满所有口径的数据。

    时间点的挑法（防止半夜/整点跑的时候断言飘）：
      · 今天的 usage 行放在**当前整点的第 30 秒** —— 一定落在「当前小时」那个桶里；
      · 昨天那行放在「昨天 00:00 ~ 昨天此刻」窗口的**中点** —— 窗口多短都在里面；
      · 今天的消息行放在**今天 00:00 之后** —— 哪怕刚过零点也只算「今天」。
    """
    day = _today_start()
    ts_use = _hour_start() + 30
    prev_ts = (day - 86400) + max(1, (now - day) // 2)
    msg1, msg2, msg3 = day + 60, day + 120, day + 180
    for ms in LAT:
        _usage_row(st, ts_use, ms=ms, gid=G_MAIN, speaker='助手乙', rid='req-%d' % ms)
    _usage_row(st, ts_use, p=1, c=2, ok=0, ms=80000, gid=G_MAIN)        # 失败：不算响应速度
    _usage_row(st, ts_use, p=1, c=2, ms=0, gid=G_MAIN)                  # 老记录没记耗时
    _usage_row(st, ts_use, kind='toolplan', p=3, c=4, ms=70000)         # 别的 kind
    _usage_row(st, ts_use, kind='kbplan', p=0, c=0, tokens_known=0)     # 花了多少 token 不知道
    _usage_row(st, prev_ts, p=5, c=6, ms=5000)                          # 昨天同一段（同比）
    st.add_message(G_MAIN, {'uid': 'a1', 'ts': msg1, 'sender': 'u1', 'speaker': '助手乙',
                            'content': '早安', 'is_own': False})
    st.add_message(G_MAIN, {'uid': 'a2', 'ts': msg2, 'sender': 'bot', 'speaker': '机器人',
                            'content': LONG_TEXT, 'is_own': True})
    st.add_message(G_EXTRA, {'uid': 'b1', 'ts': msg3, 'sender': 'u2', 'speaker': '小助手',
                             'content': '晚安', 'is_own': False})
    st.add_message(G_MAIN, {'uid': 'old1', 'ts': ts_use - 86400 - 400, 'sender': 'u1',
                            'speaker': '助手乙', 'content': '老消息', 'is_own': False})
    return {'day': day, 'ts_use': ts_use, 'prev_ts': prev_ts,
            'msg2': msg2, 'msg3': msg3}


def _cfg(stickers):
    """假配置：一个群（G_MAIN）在配置里，G_EXTRA 只在库里 —— 正好验 label 的两条路。"""
    return LoadedConfig({
        'web': {'host': '127.0.0.1', 'port': 8787, 'stickers_dir': str(stickers)},
        'bot': {'name': '总览测试',
                'groups': [{'id': G_MAIN, 'label': LABEL_MAIN, 'sandbox': False}]},
        'ai': {},
    })


def _make_app(store):

    old = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None
    try:
        app = _webapp.create_app(store, None, _cfg(_TMP / 'stickers'))
    finally:
        _webapp._seed_persona = old
    return app, TestClient(app, base_url='http://127.0.0.1')


def check_latency(st, now):
    print('\n1) usage_latency：最近秩 p50/p90 + 5 档分桶 + 排除口径')
    lat = st.usage_latency(now - 86400)
    ok(lat['n'] == len(LAT),
       'n=%d（只算 kind=reply 且 ok=1 且 elapsed_ms>0：失败/老记录/别的 kind 都不算）' % lat['n'])
    ok(lat['p50_ms'] == 39999, 'p50 = 第 ceil(0.5n)=5 个 = 39999（实际 %s）' % lat['p50_ms'])
    ok(lat['p90_ms'] == 89999, 'p90 = 第 ceil(0.9n)=9 个 = 89999（实际 %s）' % lat['p90_ms'])
    ok(lat['avg_ms'] == 42500, 'avg 四舍五入成整数毫秒 = 42500（实际 %s）' % lat['avg_ms'])
    ok(lat['max_ms'] == 90000, 'max = 90000')
    keys = [b['key'] for b in lat['buckets']]
    ok(keys == ['lt20', '20_40', '40_60', '60_90', 'gt90'], '5 个固定桶顺序没变：%s' % keys)
    ns = [b['n'] for b in lat['buckets']]
    ok(ns == [3, 2, 2, 2, 1], '桶计数 <20/20-40/40-60/60-90/>90 = 3/2/2/2/1（实际 %s）' % ns)
    pcts = [b['pct'] for b in lat['buckets']]
    ok(abs(sum(pcts) - 100.0) < 1e-6,
       '分桶 pct 合计正好 100.0（最大余数法；实际 %s）' % sum(pcts))
    ok(all(abs(p - round(p, 1)) < 1e-9 for p in pcts), 'pct 都是 1 位小数：%s' % pcts)
    ok([x['ms'] for x in lat['slowest']] == [90000, 89999, 60000],
       'slowest 取最慢 3 条且降序（实际 %s）' % [x['ms'] for x in lat['slowest']])
    ok(all(k in lat['slowest'][0]
           for k in ('ts', 'ms', 'model', 'request_id', 'speaker', 'group_id')),
       'slowest 每条字段齐（ts/ms/model/request_id/speaker/group_id）')
    ok(st.usage_latency(now - 86400, slowest=2)['slowest'][1]['ms'] == 89999,
       'slowest 条数可配（slowest=2）')
    ok(st.usage_latency(now - 86400, slowest=0)['slowest'] == [],
       'slowest=0 -> 不去查最慢清单')


def check_hourly(st, now, seed):
    print('\n2) usage_hourly：滚动 24 个小时桶，末项 = 当前小时')
    hourly = st.usage_hourly(now)
    ok(len(hourly) == 24, '24 个桶（实际 %d）' % len(hourly))
    ok(all(set(('hour', 'hh', 'calls', 'replies', 'tokens')) <= set(b) for b in hourly),
       '每个桶都有 hour/hh/calls/replies/tokens')
    now_hour = time.localtime(int(time.time())).tm_hour
    ok(hourly[-1]['hour'] == now_hour and hourly[-1]['hh'] == '%02d:00' % now_hour,
       '末项 = 当前这个小时（%s）' % hourly[-1]['hh'])
    ok(sum(b['calls'] for b in hourly) == 14,
       '桶内调用合计 = 今天 14 次（24 小时以前那条被排除）')
    cur = [b for b in hourly if b['calls'] == 14]
    ok(len(cur) == 1 and cur[0]['hour'] == time.localtime(seed['ts_use']).tm_hour,
       '今天的 14 次都在「当前小时」这一个桶里（没有跨桶）')
    ok(len(cur) == 1 and cur[0]['replies'] == 12 and cur[0]['tokens'] == 313,
       '该桶 replies=12 / tokens=313（kind 与 token 分开算）')
    ok(len([b for b in hourly if b['calls'] == 0]) == 23,
       '其余 23 个小时是空桶（补 0，不缺口）')


def check_span(st, now, seed):
    print('\n3) usage_stats_span：与 usage_stats 同形状 + until 上界')
    span = st.usage_stats_span(0, now + 1)
    same = st.usage_stats(0)
    ok(set(span) == set(same), '键与 usage_stats 完全一致：%s' % sorted(span))
    ok(span == same, '同样的范围给同样的数（%s）' % span)
    half = st.usage_stats_span(seed['prev_ts'] - 5, seed['prev_ts'] + 5)
    ok(half['requests'] == 1 and half['total_tokens'] == 11,
       'until 上界真的生效：只圈昨天那 1 次 / 11 token（实际 %s）' % half)


def check_daily(st, seed):
    print('\n4) usage_daily_cost：按天 + 每次回复成本')
    rows = st.usage_daily_cost(7)
    ok(len(rows) == 7, 'days=7 -> 7 天（升序）')
    ok(rows[-1]['date'] == date.today().isoformat(), '末项 = 今天（%s）' % rows[-1]['date'])
    ok(rows[-1]['requests'] == 14 and rows[-1]['total_tokens'] == 313,
       '今天 requests=14 / total_tokens=313')
    ok(rows[-1]['reply_calls'] == 12 and rows[-1]['cost_per_reply'] == 26.1,
       '今天 reply_calls=12，cost_per_reply = 313/12 = 26.1（保留 1 位）')
    pl = time.localtime(seed['prev_ts'])
    pdate = '%04d-%02d-%02d' % (pl.tm_year, pl.tm_mon, pl.tm_mday)
    y = [x for x in rows if x['date'] == pdate][0]
    ok(y['reply_calls'] == 1 and y['total_tokens'] == 11 and y['cost_per_reply'] == 11.0,
       '昨天 cost_per_reply = 11/1 = 11.0')
    ok(rows[0]['reply_calls'] == 0 and rows[0]['cost_per_reply'] is None,
       '没回复过的那天 cost_per_reply = None（不是 0）')
    ok(st.usage_daily_cost(0) == [], 'days<=0 -> []')


def check_activity(st, seed):
    print('\n5) messages_activity：own/other 拆分 + last_text 不截断')
    act = st.messages_activity(seed['day'])          # 与路由同口径：今天 00:00 起
    ok(act['messages'] == 3, 'messages=3（24 小时以前的老消息不算）')
    ok(act['own'] == 1 and act['other'] == 2, 'own=1 / other=2（机器人自己的单独算）')
    ok(act['last_msg_ts'] == seed['msg3'], 'last_msg_ts = 最新那条的时间')
    ok(act['last_own_ts'] == seed['msg2'], 'last_own_ts = 机器人最后一句话的时间')
    gs = act['groups']
    ok([g['group_id'] for g in gs] == [G_MAIN, G_EXTRA], '按消息量降序：最活跃的群在前')
    main = gs[0]
    ok(main['messages'] == 2 and main['own'] == 1 and main['last_own'] is True,
       'G_MAIN 2 条（1 条自己发的），最后一条是机器人')
    ok(main['last_text'] == LONG_TEXT,
       'last_text 原样返回、**不截断**（%d 字）' % len(main['last_text']))
    ok(main['last_speaker'] == '机器人', 'last_speaker 是发言人显示名')
    ok(gs[1]['messages'] == 1 and gs[1]['own'] == 0 and gs[1]['last_own'] is False,
       'G_EXTRA 1 条、不是自己发的')


def check_endpoint(client, now, seed):
    print('\n6) 路由 /api/dash/overview：注册 + 契约齐全')
    oa = client.get('/openapi.json')
    ok(oa.status_code == 200 and '/api/dash/overview' in oa.json().get('paths', {}),
       '/openapi.json 里出现 /api/dash/overview（webapp.py 的 include 真接上了）')
    r = client.get('/api/dash/overview?days=7')
    ok(r.status_code == 200, 'GET ?days=7 -> 200（实际 %d）' % r.status_code)
    d = r.json()
    top = ('available', 'now_ts', 'days', 'today', 'prev', 'latency', 'hourly', 'daily',
           'by_kind', 'by_model', 'activity')
    miss = [k for k in top if k not in d]
    ok(not miss, '顶层键齐（缺：%s）' % (miss or '无'))
    ok(d['available'] is True and d['days'] == 7 and d['now_ts'] > 0,
       'available=true / days=7 / now_ts 正常')

    today = d['today']
    tk = ('requests', 'prompt_tokens', 'completion_tokens', 'total_tokens', 'ok_requests',
          'fail_requests', 'fail_total_tokens', 'unknown_requests', 'since_ts',
          'reply_calls', 'toolplan_calls', 'kbplan_calls', 'summary_calls', 'digest_calls',
          'reply_prompt_tokens', 'reply_completion_tokens', 'cost_per_reply')
    tmiss = [k for k in tk if k not in today]
    ok(not tmiss, 'today 字段齐（缺：%s）' % (tmiss or '无'))
    ok(today['requests'] == 14 and today['ok_requests'] == 13 and today['fail_requests'] == 1,
       'today 14 次：13 成功 / 1 失败')
    ok(today['fail_total_tokens'] == 3, '失败调用花掉的 token 单独给（3）')
    ok(today['unknown_requests'] == 1,
       '「花了多少 token 不知道」单独计数（1），没被混成 0')
    ok(today['reply_calls'] == 12 and today['toolplan_calls'] == 1,
       'reply / toolplan 次数分开给')
    ok(today['summary_calls'] == 0 and today['digest_calls'] == 0,
       '当天没有的 kind 给 0（这是真的 0，不是读不到）')
    ok(today['reply_prompt_tokens'] == 102 and today['reply_completion_tokens'] == 204,
       'kind=reply 的输入/输出 token 分开给')
    ok(today['cost_per_reply'] == 26.1, 'today.cost_per_reply = 313/12 = 26.1')

    pv = d['prev']
    ok(set(pv) == {'requests', 'total_tokens', 'reply_calls', 'fail_requests', 'cost_per_reply'},
       'prev 只有契约里的 5 个字段')
    ok(pv['requests'] == 1 and pv['total_tokens'] == 11 and pv['reply_calls'] == 1
       and pv['cost_per_reply'] == 11.0, 'prev = 昨天 00:00 ~ 昨天此刻（同一时长口径）')

    ok(d['latency']['n'] == 10 and d['latency']['p50_ms'] == 39999
       and d['latency']['p90_ms'] == 89999,
       '接口里的 latency 与 store 一致（n=10 / p50=39999 / p90=89999）')
    ok(len(d['hourly']) == 24
       and d['hourly'][-1]['hour'] == time.localtime(int(time.time())).tm_hour,
       'hourly 24 个且末项是当前小时')
    ok(len(d['daily']) == 7 and d['daily'][-1]['date'] == date.today().isoformat(),
       'daily 7 天且末项是今天')

    ok([x['kind'] for x in d['by_kind']][:2] == ['reply', 'toolplan'],
       'by_kind 按 total_tokens 降序（reply 在最前）')
    ksum = sum(x['pct'] for x in d['by_kind'])
    ok(abs(ksum - 100.0) < 1e-6, 'by_kind pct 合计 100.0（实际 %s）' % ksum)
    ok(d['by_model'] == [{'model': 'm1', 'requests': 14, 'total_tokens': 313,
                          'fail_requests': 1, 'pct': 100.0}],
       'by_model 就一条：m1 / 14 次 / 313 token / 1 失败 / 100.0')

    act = d['activity']
    gl = {g['group_id']: g for g in act['groups']}
    ok(gl[G_MAIN]['label'] == LABEL_MAIN,
       '配置里有的群用实时群名（%s）' % gl[G_MAIN]['label'])
    ok(gl[G_EXTRA]['label'] == G_EXTRA,
       '库里存在、配置里没有的群 label 用 group_id（不留空白）')
    ok(gl[G_MAIN]['last_text'] == LONG_TEXT,
       '接口里的 last_text 也不截断（%d 字）' % len(gl[G_MAIN]['last_text']))
    ok(set(gl[G_MAIN]) == {'group_id', 'label', 'messages', 'own', 'last_ts',
                           'last_text', 'last_speaker', 'last_own'},
       '群条目字段齐：%s' % sorted(gl[G_MAIN]))

    ok(client.get('/api/dash/overview?days=0').json()['days'] == 1, 'days=0 夹到 1')
    ok(client.get('/api/dash/overview?days=99').json()['days'] == 30, 'days=99 夹到 30')
    ok(len(client.get('/api/dash/overview?days=99').json()['daily']) == 30,
       'daily 条数跟着 days 走（30 条）')


def check_empty(tmp):
    print('\n7) 读不到给 null（空库不许假装 0）')
    st = Store(str(tmp / 'empty.db'))
    lat = st.usage_latency(int(time.time()) - 86400)
    ok(lat['n'] == 0 and lat['avg_ms'] is None and lat['p50_ms'] is None
       and lat['p90_ms'] is None and lat['max_ms'] is None,
       '没有数据 -> n=0，avg/p50/p90/max 全 None')
    ok(len(lat['buckets']) == 5 and all(b['n'] == 0 and b['pct'] is None
                                        for b in lat['buckets']),
       '空桶 pct 也是 None（分母不存在），不是 0.0')
    ok(st.usage_daily_cost(3)[-1]['cost_per_reply'] is None,
       '空库 cost_per_reply = None（不是 0）')
    act = st.messages_activity(0)
    ok(act['last_msg_ts'] is None and act['last_own_ts'] is None,
       '没有消息 -> last_msg_ts / last_own_ts = None（不是 1970 时间戳）')
    ok(act['messages'] == 0 and act['groups'] == [], 'messages=0 / groups=[] 是真的 0 条')
    _, client = _make_app(st)
    d = client.get('/api/dash/overview?days=7').json()
    ok(d['available'] is True and d['today']['cost_per_reply'] is None,
       '空库接口照常 available，today.cost_per_reply = None')
    ok(d['today']['requests'] == 0 and d['today']['reply_calls'] == 0,
       '空库 requests=0 / reply_calls=0（读到了，确实是 0 次）')
    ok(d['latency']['avg_ms'] is None and d['activity']['last_msg_ts'] is None,
       '接口里的 latency.avg_ms / activity.last_msg_ts 也是 null')


def check_fallback():
    print('\n8) store 缺方法 -> available=false；router 里没有 SQL')
    app = FastAPI()
    app.include_router(_router_dash.router)
    app.state.router_deps = _shared.make_deps(
        store=object(), cfg={}, log=logging.getLogger('dash-test'), app=app)
    c = TestClient(app, base_url='http://127.0.0.1')
    d = c.get('/api/dash/overview').json()
    ok(d['available'] is False and 'usage_latency' in d.get('hint', ''),
       '缺方法 -> available=false + hint 点名缺哪几个（镜像 /api/usage）')
    ok(d['latency'] is None and d['today'] is None and d['activity'] is None
       and d['hourly'] == [] and d['daily'] == [],
       '不可用时各块给 None/[]（不假装是 0）')

    src = (BASE / 'admin' / 'routers' / 'dash.py').read_text(encoding='utf-8')
    low = src.lower()
    sql_hits = [kw for kw in ('select ', 'insert ', 'delete ', 'update ', ' from ')
                if kw in low]
    ok(not sql_hits, 'routers/dash.py 里没有 SQL（全部走 store）：%s' % (sql_hits or '干净'))
    ok('import sqlite3' not in low, 'router 不 import sqlite3')
    web_src = (BASE / 'admin' / 'webapp.py').read_text(encoding='utf-8')
    ok('app.include_router(_router_dash.router)' in web_src
       and 'from admin.routers import dash as _router_dash' in web_src,
       'webapp.py 真的 import + include 了 dash 路由')


def main():
    print('=' * 72)
    print('admin/tests_dash_overview.py —— /api/dash/overview 回归（临时库，不启动真实 bot）')
    print('=' * 72)
    now = int(time.time())
    try:
        st = Store(str(_TMP / 'dash.db'))
        seed = _seed(st, now)
        check_latency(st, now)
        check_hourly(st, now, seed)
        check_span(st, now, seed)
        check_daily(st, seed)
        check_activity(st, seed)
        _, client = _make_app(st)
        check_endpoint(client, now, seed)
        check_empty(_TMP)
        check_fallback()
    finally:
        shutil.rmtree(str(_TMP), ignore_errors=True)
    print('')
    print('[%s] 共 %d 项检查通过，%d 项失败'
          % ('OK' if RESULTS['fail'] == 0 else 'FAIL', RESULTS['pass'], RESULTS['fail']))
    return 0 if RESULTS['fail'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main())

"""跳高叫号台核心规则引擎（纯函数，不依赖 Flask/SQLite）。

规则要点：
- 横杆高度按录入顺序递增；每个高度从名单开头轮流叫仍需试跳的人。
- 一笔试跳结果为：clear（过杆）/ fail（失败）/ pass（免跳）。
- 过杆与免跳都结束该选手在当前高度的试跳；失败后该选手在本高度仍待跳，
  轮到下一位，名单循环到开头时再次叫到他。
- 只有过杆清零连续失败；免跳保留连续失败；三连败立即淘汰（不再被叫号）。
- 当前高度无人待跳才升杆；全部淘汰则比赛结束。

叫号顺序完全由历史试跳记录“重放”决定，因此两页同时操作时，
以事务生效瞬间的赛况为准核对，每次叫号只收一笔。
"""

from __future__ import annotations

from dataclasses import dataclass

CLEAR = "clear"
FAIL = "fail"
PASS = "pass"
RESULTS = (CLEAR, FAIL, PASS)
RESULT_LABELS = {CLEAR: "过杆", FAIL: "失败", PASS: "免跳"}


@dataclass(frozen=True)
class Call:
    """一次叫号：第 seq 笔（1 起），应叫 athlete_id，高度 height_id。"""

    seq: int
    athlete_id: int
    height_id: int


class EngineError(Exception):
    """规则层错误（数据与重放不一致等）。"""


def replay(athletes, heights, attempts):
    """按名单、高度、历史试跳记录重放比赛。

    参数:
        athletes: [{id, name, ord}]，按 ord 升序
        heights:  [{id, value, ord}]，按 ord 升序
        attempts: [{seq, athlete_id, height_id, result}]，按 seq 升序

    返回 dict:
        seq:        下一笔的序号（已有 N 笔则为 N+1）
        current:    Call 或 None（比赛结束）
        alive:      未淘汰选手 id 集合
        strike:     {athlete_id: 连续失败数}
        done_height: {athlete_id: set(height_id)} 已结束本高度试跳的人
        finished:   比赛是否结束
    """
    athletes = sorted(athletes, key=lambda a: a["ord"])
    heights = sorted(heights, key=lambda h: h["ord"])
    attempts = sorted(attempts, key=lambda a: a["seq"])

    strike = {a["id"]: 0 for a in athletes}
    alive = {a["id"] for a in athletes}
    done_height = {a["id"]: set() for a in athletes}
    seq = 1

    for att in attempts:
        if not athletes or not heights:
            raise EngineError("名单或高度尚未录入，无法重放试跳记录")
        call = _next_call(athletes, heights, alive, done_height)
        if call is None:
            raise EngineError("比赛已结束，不应再有试跳记录")
        if att["athlete_id"] != call.athlete_id or att["height_id"] != call.height_id:
            raise EngineError("历史记录与重放叫号不一致")
        if att["result"] not in RESULTS:
            raise EngineError("未知试跳结果: %r" % att["result"])
        _apply(call, att["result"], strike, alive, done_height)
        seq += 1

    current = None
    if athletes and heights:
        current = _next_call(athletes, heights, alive, done_height)
    return {
        "seq": seq,
        "current": current,
        "alive": alive,
        "strike": strike,
        "done_height": done_height,
        "finished": current is None,
    }


def _next_call(athletes, heights, alive, done_height):
    """按规则推算下一次叫号，无则 None。"""
    for h in heights:
        waiting = [
            a
            for a in athletes
            if a["id"] in alive and h["id"] not in done_height[a["id"]]
        ]
        if waiting:
            return Call(seq=0, athlete_id=waiting[0]["id"], height_id=h["id"])
    return None


def _apply(call, result, strike, alive, done_height):
    aid, hid = call.athlete_id, call.height_id
    if result == FAIL:
        strike[aid] += 1
        if strike[aid] >= 3:
            alive.discard(aid)
            # 淘汰同时结束他在当前高度的待跳身份
            done_height[aid].add(hid)
    elif result == CLEAR:
        strike[aid] = 0
        done_height[aid].add(hid)
    elif result == PASS:
        # 免跳保留连续失败计数，仅结束本高度试跳
        done_height[aid].add(hid)

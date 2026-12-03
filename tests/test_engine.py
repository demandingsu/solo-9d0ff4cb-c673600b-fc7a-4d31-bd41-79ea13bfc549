"""引擎纯函数测试：轮转叫号、过杆/失败/免跳、跨高度三连败淘汰、改判冲突。

所有叫号序列均先经引擎重放验证为合法历史，再断言规则结果。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import CLEAR, FAIL, PASS, EngineError, replay  # noqa: E402

A = [{"id": 1, "name": "甲", "ord": 0}, {"id": 2, "name": "乙", "ord": 1}]
H = [{"id": 10, "value": 120.0, "ord": 0}, {"id": 20, "value": 125.0, "ord": 1}]


def att(seq, aid, hid, r):
    return {"seq": seq, "athlete_id": aid, "height_id": hid, "result": r}


def current_of(rep):
    return None if rep["current"] is None else (rep["current"].athlete_id, rep["current"].height_id)


def test_initial_call_is_first_athlete_first_height():
    rep = replay(A, H, [])
    assert current_of(rep) == (1, 10)
    assert rep["seq"] == 1
    assert rep["finished"] is False


def test_failure_keeps_athlete_waiting_at_same_height():
    # 甲失败后仍待跳；当时只有甲一人待跳（乙未结束高度但顺序在后），继续叫甲
    rep = replay(A, H, [att(1, 1, 10, FAIL)])
    assert current_of(rep) == (1, 10)
    assert rep["strike"][1] == 1


def test_round_robin_after_first_athlete_ends_height():
    # 甲失败后免跳结束 h10，轮到乙 h10
    rep = replay(A, H, [att(1, 1, 10, FAIL), att(2, 1, 10, PASS)])
    assert current_of(rep) == (2, 10)
    assert rep["strike"][1] == 1  # 免跳不清零


def test_raise_bar_only_when_nobody_waiting():
    # 甲免跳、乙过杆，h10 无人待跳 -> 升杆 h20，名单开头叫甲
    rep = replay(A, H, [
        att(1, 1, 10, FAIL), att(2, 1, 10, PASS), att(3, 2, 10, CLEAR),
    ])
    assert current_of(rep) == (1, 20)
    assert rep["strike"] == {1: 1, 2: 0}  # 过杆清零，免跳保留


def test_three_consecutive_fails_eliminates_across_heights():
    """跨高度三连败：h10 失败+免跳（保留1次），h20 再失败两次即淘汰。"""
    attempts = [
        att(1, 1, 10, FAIL), att(2, 1, 10, PASS), att(3, 2, 10, CLEAR),
        att(4, 1, 20, FAIL), att(5, 1, 20, FAIL),  # 累计第 3 次失败
    ]
    rep = replay(A, H, attempts)
    assert 1 not in rep["alive"]
    assert 2 in rep["alive"]
    # 甲淘汰后 h20 只剩乙待跳
    assert current_of(rep) == (2, 20)


def test_clear_between_fails_resets_streak():
    rep = replay(
        [A[0]], H,
        [att(1, 1, 10, FAIL), att(2, 1, 10, FAIL), att(3, 1, 10, CLEAR)],
    )
    assert rep["strike"][1] == 0
    assert 1 in rep["alive"]
    assert current_of(rep) == (1, 20)  # 过杆结束 h10，升杆


def test_competition_ends_when_all_eliminated():
    rep = replay(
        [A[0]], [H[0]],
        [att(1, 1, 10, FAIL), att(2, 1, 10, FAIL), att(3, 1, 10, FAIL)],
    )
    assert rep["finished"] is True and rep["current"] is None


def test_replay_rejects_wrong_athlete_record():
    # seq1 应叫(甲,h10)，记成乙 -> 引擎报错
    try:
        replay(A, H, [att(1, 2, 10, FAIL)])
    except EngineError:
        return
    raise AssertionError("应抛出 EngineError")


def test_replay_rejects_wrong_height_record():
    # seq1 应在 h10，记成 h20 -> 引擎报错
    try:
        replay(A, H, [att(1, 1, 20, FAIL)])
    except EngineError:
        return
    raise AssertionError("应抛出 EngineError")


def test_correction_pass_to_fail_first_conflict():
    """改判冲突（对应路由 _first_conflict 逻辑）：
    合法历史 s1 甲h10失败、s2 甲h10免跳、s3 乙h10过杆、s4 甲h20失败 …
    把 s2 免跳改判为失败：甲不结束 h10，重放 s3 应叫(甲,h10)，
    而原 s3 记录是(乙,h10) —— 第一条冲突即第 3 笔。"""
    attempts = [
        att(1, 1, 10, FAIL), att(2, 1, 10, PASS), att(3, 2, 10, CLEAR),
        att(4, 1, 20, FAIL),
    ]
    assert replay(A, H, attempts)  # 原历史合法

    trial = [att(1, 1, 10, FAIL), att(2, 1, 10, FAIL)]  # s2 改判为失败
    rep = replay(A, H, trial)
    # 原 s3 = (乙, h10)，重放叫号 = (甲, h10) -> 首条冲突
    assert current_of(rep) == (1, 10)


def test_correction_fail_to_pass_eliminates_then_later_conflicts():
    """单选手：失败、失败、免跳（合法，升 h20）。
    把免跳改判失败 -> 当场三连败、比赛结束；原记录若还有后续笔，
    路由层应报“改判后比赛已结束”冲突。"""
    attempts = [att(1, 1, 10, FAIL), att(2, 1, 10, FAIL), att(3, 1, 10, PASS)]
    rep = replay([A[0]], H, attempts)
    assert rep["strike"][1] == 2 and current_of(rep) == (1, 20)

    trial = [att(1, 1, 10, FAIL), att(2, 1, 10, FAIL), att(3, 1, 10, FAIL)]
    assert replay([A[0]], H, trial)["finished"] is True


def test_correction_without_conflict_is_accepted_by_replay():
    """无冲突改判：s1 甲h10失败，把它改成过杆；甲直接结束 h10，
    前缀重放自洽（下一叫号变为乙 h10）。路由层在无后续笔时应放行。"""
    rep = replay(A, H, [att(1, 1, 10, CLEAR)])
    assert current_of(rep) == (2, 10)
    assert rep["strike"][1] == 0


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} 个引擎测试全部通过")


if __name__ == "__main__":
    _run_all()

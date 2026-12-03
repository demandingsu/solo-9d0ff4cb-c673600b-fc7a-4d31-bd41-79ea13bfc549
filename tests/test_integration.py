"""Flask 集成测试：网页流程、跨高度淘汰、改判冲突、并发只收一笔。

直接用 WSGI test client（单进程）+ 线程池打并发，
另由 test_http_concurrency.py 用真实 gunicorn 双 worker 复测。
"""

import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402


def make_app():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app = create_app(database=path)
    app.config["TESTING"] = True
    return app, path


def setup_meet(client, names=("甲", "乙"), heights="120 125"):
    r = client.post(
        "/setup",
        data={"names": "\n".join(names), "heights": heights},
        follow_redirects=True,
    )
    assert r.status_code == 200
    return r


def state_json(client):
    r = client.get("/api/state")
    assert r.status_code == 200
    return r.get_json()


def score(client, seq, aid, hid, result):
    return client.post(
        "/score",
        data={"seq": seq, "athlete_id": aid, "height_id": hid, "result": result},
        follow_redirects=False,
    )


def test_setup_and_first_call():
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        assert s["ready"] and not s["finished"]
        assert s["seq"] == 1
        assert s["current"]["athlete"] == "甲"
        assert s["current"]["height"] == 120.0
    os.unlink(path)


def test_setup_rejects_non_increasing_heights():
    app, path = make_app()
    with app.test_client() as c:
        r = c.post("/setup", data={"names": "甲", "heights": "130 120"},
                   follow_redirects=True)
        assert "严格递增" in r.get_data(as_text=True)
        assert state_json(c)["ready"] is False
    os.unlink(path)


def test_full_meet_cross_height_elimination():
    """跨高度三连败淘汰的完整 HTTP 链路，叫号全部以 /api/state 为准。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        plan = ["fail", "pass", "clear", "fail", "fail"]  # 引擎验证过的合法序列
        for result in plan:
            s = state_json(c)
            r = score(c, s["seq"], s["current"]["athlete_id"],
                      s["current"]["height_id"], result)
            assert r.status_code == 302
        s = state_json(c)
        # 甲：h120 失败1次(免跳保留) + h125 失败2次 = 3 连败，淘汰；剩乙
        assert s["alive"] == [2]
        assert s["current"]["athlete"] == "乙"
        assert s["current"]["height"] == 125.0
        # 乙再失败、免跳 -> 乙保留1败且无人在赛，比赛结束
        s = state_json(c)
        score(c, s["seq"], s["current"]["athlete_id"], s["current"]["height_id"], "fail")
        s = state_json(c)
        score(c, s["seq"], s["current"]["athlete_id"], s["current"]["height_id"], "pass")
        s = state_json(c)
        assert s["finished"] is True and s["current"] is None
    os.unlink(path)


def test_stale_page_score_is_rejected():
    """两页场景：页面拿着旧 seq 记分，按生效时赛况核对应被拒，记录不增加。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s1 = state_json(c)  # 页面A 停在 seq=1
        # 页面B 先记一笔
        score(c, s1["seq"], s1["current"]["athlete_id"], s1["current"]["height_id"], "fail")
        # 页面A 用过期 seq=1 再记
        r = score(c, 1, s1["current"]["athlete_id"], s1["current"]["height_id"], "fail")
        body = c.get("/").get_data(as_text=True)
        assert r.status_code == 302
        assert state_json(c)["seq"] == 2  # 只有一笔入账
    os.unlink(path)


def test_correction_conflict_is_flagged_and_data_untouched():
    """改判 s2 免跳->失败：重放 s3 应叫甲 h120，原 s3 是乙 h120，
    应指出第 3 笔冲突且赛况照旧。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        for result in ["fail", "pass", "clear"]:
            s = state_json(c)
            score(c, s["seq"], s["current"]["athlete_id"],
                  s["current"]["height_id"], result)
        before = state_json(c)
        # s2 = 甲 h120 免跳，改成失败
        r = c.post("/correct", data={"seq": 2, "result": "fail"},
                   follow_redirects=True)
        body = r.get_data(as_text=True)
        assert "第 3 笔冲突" in body
        after = state_json(c)
        assert after["seq"] == before["seq"]  # 赛况照旧
        # 数据库里 s2 仍是免跳
        db_rows = _raw_attempts(path)
        assert dict(db_rows[1])["result"] == "pass"
    os.unlink(path)


def test_correction_accepted_when_no_conflict():
    """首笔改判（无后续记录）：甲 h120 失败 -> 过杆，应放行且叫号变为乙。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        score(c, s["seq"], s["current"]["athlete_id"], s["current"]["height_id"], "fail")
        r = c.post("/correct", data={"seq": 1, "result": "clear"},
                   follow_redirects=True)
        assert "已改判" in r.get_data(as_text=True)
        s2 = state_json(c)
        assert s2["current"]["athlete"] == "乙"
        assert s2["strike"]["1"] == 0  # 过杆清零
    os.unlink(path)


def test_setup_locked_after_attempts():
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        score(c, s["seq"], s["current"]["athlete_id"], s["current"]["height_id"], "fail")
        r = c.post("/setup", data={"names": "丙", "heights": "200"},
                   follow_redirects=True)
        assert "请先清空" in r.get_data(as_text=True)
        assert state_json(c)["current"]["athlete"] == "甲"
    os.unlink(path)


def test_concurrent_score_only_one_accepted():
    """同进程多线程同时打同一叫号：BEGIN IMMEDIATE 串行化，只收一笔。"""
    app, path = make_app()
    results = []
    with app.test_client() as setup_client:
        setup_meet(setup_client)
        snapshot = state_json(setup_client)  # 主线程先拿到第 1 笔叫号
    seq, aid, hid = (
        snapshot["seq"],
        snapshot["current"]["athlete_id"],
        snapshot["current"]["height_id"],
    )
    barrier = threading.Barrier(4)

    def worker():
        with app.test_client() as c:
            barrier.wait()
            r = score(c, seq, aid, hid, "fail")
            results.append(r.status_code)

    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    with app.test_client() as c:
        assert state_json(c)["seq"] == 2  # 4 个并发请求，仅 1 笔入账
    os.unlink(path)


def _raw_attempts(path):
    import sqlite3
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM attempt ORDER BY seq")]
    conn.close()
    return rows


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} 个集成测试全部通过")


if __name__ == "__main__":
    _run_all()

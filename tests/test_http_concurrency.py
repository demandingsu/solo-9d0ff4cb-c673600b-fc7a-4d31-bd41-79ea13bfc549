"""真实 HTTP 并发测试：对运行中的 gunicorn（2 worker）同时记分/改判。

用法：先启动服务，再执行本脚本并传入 base URL。
  BASE_URL=http://127.0.0.1:8000 python tests/test_http_concurrency.py
"""

import os
import sys
import threading
import urllib.request
import urllib.parse
import json

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def http(path, data=None):
    url = BASE + path
    if data is None:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.status, r.read().decode()
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def get_state():
    _, body = http("/api/state")
    return json.loads(body)


def post_form(path, data):
    # 不自动跟随重定向；302 即事务已受理
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(BASE + path, data=body, method="POST")
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPHandler())
    try:
        with opener.open(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def main():
    # 1. 重置并录入
    post_form("/reset", {})
    post_form("/setup", {"names": "甲\n乙\n丙", "heights": "120 125 130"})
    s = get_state()
    assert s["ready"] and s["seq"] == 1 and s["current"]["athlete"] == "甲", s

    # 2. 8 个线程同时对同一叫号记“失败”
    payload = {
        "seq": s["seq"],
        "athlete_id": s["current"]["athlete_id"],
        "height_id": s["current"]["height_id"],
        "result": "fail",
    }
    codes = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        codes.append(post_form("/score", payload))

    ts = [threading.Thread(target=worker) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    s2 = get_state()
    print("并发记分返回码:", sorted(codes), "（被拒请求同样 302 回主页闪提示）")
    assert all(code == 302 for code in codes)
    assert s2["seq"] == 2, f"8 个并发应只入 1 笔，实际 seq={s2['seq']}"
    print(f"[OK] 8 并发同一叫号：仅 1 笔入账，当前 seq={s2['seq']}，叫号={s2['current']}")

    # 3. 过期 seq 记分应被拒（模拟另一页面未刷新）
    post_form("/score", payload)
    s3 = get_state()
    assert s3["seq"] == 2, "过期叫号不得入账"
    print(f"[OK] 过期页面记分被拒，seq 仍为 {s3['seq']}")

    # 4. 跨高度淘汰链路：按当前叫号依次记分
    plan = ["pass", "clear", "clear", "fail", "fail", "fail"]
    for result in plan:
        st = get_state()
        if st["finished"]:
            break
        code = post_form("/score", {
            "seq": st["seq"],
            "athlete_id": st["current"]["athlete_id"],
            "height_id": st["current"]["height_id"],
            "result": result,
        })
        assert code == 302, (result, code)
    final = get_state()
    print(f"[OK] 完整赛程后：alive={final['alive']} finished={final['finished']} "
          f"strike={final['strike']}")

    # 5. 改判冲突（针对当前库里第一条免跳/过杆记录尝试制造冲突）
    # 先制造已知结构：重置后重走 甲失败、甲免跳、乙过杆
    post_form("/reset", {})
    post_form("/setup", {"names": "甲\n乙", "heights": "120 125"})
    for result in ["fail", "pass", "clear"]:
        st = get_state()
        post_form("/score", {
            "seq": st["seq"],
            "athlete_id": st["current"]["athlete_id"],
            "height_id": st["current"]["height_id"],
            "result": result,
        })
    before = get_state()
    before_rows = _attempt_rows()
    # 第 2 笔（甲免跳）改失败 -> 第 3 笔应冲突，事务回滚、赛况照旧
    body = urllib.parse.urlencode({"seq": 2, "result": "fail"}).encode()
    req = urllib.request.Request(BASE + "/correct", data=body, method="POST")
    with urllib.request.build_opener(urllib.request.HTTPRedirectHandler()).open(req) as r:
        text = r.read().decode()
    print("改判被拒后页面提示片段:",
          [line.strip() for line in text.splitlines() if "冲突" in line][:1])
    after = get_state()
    after_rows = _attempt_rows()
    assert after["seq"] == before["seq"], "冲突后笔数不得变化"
    assert after_rows == before_rows, "冲突后试跳记录必须照旧"
    assert dict(after_rows[1])["result"] == "pass", "第 2 笔必须仍是免跳"
    print(f"[OK] 改判冲突被拒并回滚，赛况照旧 seq={after['seq']}，第2笔仍为免跳")

    print("\n全部 HTTP 并发/冲突断言通过")


def _attempt_rows():
    import sqlite3
    db = os.environ.get("DATABASE", "/tmp/meet_http.db")
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT seq,athlete_id,height_id,result FROM attempt ORDER BY seq")]
    conn.close()
    return rows


if __name__ == "__main__":
    main()

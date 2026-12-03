"""试跳录像功能的 Flask WSGI 集成测试。

覆盖：
- 每笔试跳的上传入口、MP4 校验、播放与 Range 分段；
- 伪装/截断 MP4 被拒且原片照旧；
- 换片原子生效、旧文件清理、重启后仍可播放；
- 清空重开后旧场次令牌的迟到上传被 409 退回（新场已有相同笔号）；
- 改判后同一笔录像仍可回看；
- 不存在的笔号、超大文件、令牌缺失等边界。

真实 gunicorn 双 worker + 真实 H.264 文件的端到端演示见
tests/demo_video_http.py。
"""

import io
import os
import shutil
import sqlite3
import struct
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402


# ---------- 夹具与辅助 ----------

def make_env():
    tmp = tempfile.mkdtemp(prefix="video-test-")
    db_path = os.path.join(tmp, "meet.db")
    media = os.path.join(tmp, "videos")
    app = create_app(database=db_path)
    app.config["TESTING"] = True
    # create_app 的默认 MEDIA_DIR 已在 db 同目录下，这里显式固定
    app.config["MEDIA_DIR"] = media
    os.makedirs(media, exist_ok=True)
    return app, tmp, db_path, media


def make_mp4(seed=b"0", mdat_payload=None):
    """构造一个盒结构完整、能通过 app.video.validate_mp4 的最小 MP4。"""
    def box(kind, payload):
        return struct.pack(">I4s", 8 + len(payload), kind.encode("ascii")) + payload

    ftyp = box("ftyp", b"isom" + struct.pack(">I", 0x200) + b"isomiso2avc1mp41")
    moov = box("moov", b"\x00" * 96)  # 仅有顶层盒即可通过容器校验
    if mdat_payload is None:
        mdat_payload = (seed * 4000)[:8000]
    mdat = box("mdat", mdat_payload)
    return ftyp + moov + mdat


def setup_meet(c, names=("甲", "乙"), heights="120 125"):
    r = c.post("/setup",
               data={"names": "\n".join(names), "heights": heights},
               follow_redirects=True)
    assert r.status_code == 200


def state_json(c):
    r = c.get("/api/state")
    assert r.status_code == 200
    return r.get_json()


def score(c, result="fail"):
    s = state_json(c)
    r = c.post("/score", data={
        "seq": s["seq"],
        "athlete_id": s["current"]["athlete_id"],
        "height_id": s["current"]["height_id"],
        "result": result,
    })
    assert r.status_code == 302
    return s


def upload(c, seq, token, data, filename="clip.mp4", ajax=True):
    data_fields = {"meet_uuid": token}
    if ajax:
        data_fields["ajax"] = "1"
    data_fields["video"] = (io.BytesIO(data), filename)
    url = "/attempt/%d/video" % seq
    if ajax:
        url += "?ajax=1"
    return c.post(
        url,
        data=data_fields,
        content_type="multipart/form-data",
    )


def raw_video_rows(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT meet_uuid, seq, file_name, size FROM attempt_video ORDER BY seq"
    )]
    conn.close()
    return rows


def staging_files(media):
    d = os.path.join(media, ".staging")
    return os.listdir(d) if os.path.isdir(d) else []


# ---------- 测试 ----------

def test_upload_play_and_range():
    app, tmp, db, media = make_env()
    clip = make_mp4(seed=b"A")
    try:
        with app.test_client() as c:
            setup_meet(c)
            score(c, "fail")  # 第 1 笔
            token = state_json(c)["meet_uuid"]

            r = upload(c, 1, token, clip)
            assert r.status_code == 200, r.get_data(as_text=True)
            j = r.get_json()
            assert j["ok"] is True and j["seq"] == 1 and j["url"]
            assert j["size"] == len(clip)

            # 整段播放
            r = c.get(j["url"])
            assert r.status_code == 200
            assert r.mimetype == "video/mp4"
            assert r.data == clip

            # Range 中段
            r = c.get("/video/1", headers={"Range": "bytes=10-39"})
            assert r.status_code == 206
            assert r.headers["Content-Range"] == "bytes 10-39/%d" % len(clip)
            assert r.headers["Accept-Ranges"] == "bytes"
            assert r.data == clip[10:40]

            # Range 后缀到结尾
            r = c.get("/video/1", headers={"Range": "bytes=100-"})
            assert r.status_code == 206
            assert r.data == clip[100:]

            # 流水页出现回看按钮与上传入口
            page = c.get("/").get_data(as_text=True)
            assert "js-video-open" in page
            assert "/video/1" in page
            assert 'value="%s"' % token in page
            assert page.count("video-form") >= 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_bad_and_truncated_upload_keep_original():
    app, tmp, db, media = make_env()
    original = make_mp4(seed=b"O")
    replacement = make_mp4(seed=b"N")
    try:
        with app.test_client() as c:
            setup_meet(c)
            score(c)
            token = state_json(c)["meet_uuid"]
            r = upload(c, 1, token, original)
            assert r.status_code == 200

            # 伪装成 mp4 的纯文本
            r = upload(c, 1, token, b"this is definitely not an mp4 file\n",
                       filename="fake.mp4")
            assert r.status_code == 400
            assert r.get_json()["ok"] is False
            assert "MP4" in r.get_json()["error"]

            # 结构被截断的 MP4（只有前 60 字节，盒长度越界/缺 moov）
            r = upload(c, 1, token, replacement[:60], filename="trunc.mp4")
            assert r.status_code == 400
            assert r.get_json()["ok"] is False

            # 非 AJAX 普通表单：302 回主页带错误 flash
            # 结构完整但首个盒不是 ftyp 的 ≥1KB 文件
            weird = struct.pack(">I4s", 16, b"xxxx") + b"\x00" * 8 + b"\x00" * 2000
            r = upload(c, 1, token, weird, filename="x.mp4", ajax=False)
            assert r.status_code == 302
            page = c.get("/").get_data(as_text=True)
            assert "不是有效的 MP4" in page

            # 原片逐字节不变，指针仍指向第一次的文件
            r = c.get("/video/1")
            assert r.status_code == 200 and r.data == original
            rows = raw_video_rows(db)
            assert len(rows) == 1 and rows[0]["seq"] == 1
            assert os.path.isfile(os.path.join(media, rows[0]["file_name"]))
            # 没有残留暂存分片
            assert staging_files(media) == []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_replace_switches_pointer_and_survives_restart():
    app, tmp, db, media = make_env()
    first = make_mp4(seed=b"F", mdat_payload=b"F" * 5000)
    second = make_mp4(seed=b"S", mdat_payload=b"S" * 9000)
    try:
        with app.test_client() as c:
            setup_meet(c)
            score(c)
            token = state_json(c)["meet_uuid"]
            r1 = upload(c, 1, token, first)
            assert r1.status_code == 200
            old_name = raw_video_rows(db)[0]["file_name"]
            old_path = os.path.join(media, old_name)
            assert os.path.isfile(old_path)

            r2 = upload(c, 1, token, second)
            assert r2.status_code == 200, r2.get_data(as_text=True)
            new_name = raw_video_rows(db)[0]["file_name"]
            assert new_name != old_name
            assert os.path.isfile(os.path.join(media, new_name))
            # 旧片在提交后被清理
            assert not os.path.exists(old_path)

            r = c.get("/video/1")
            assert r.data == second

        # 模拟重启：用同一数据库与录像目录新建 app
        app2 = create_app(database=db)
        app2.config["MEDIA_DIR"] = media
        with app2.test_client() as c2:
            s = state_json(c2)
            assert s["meet_uuid"] == token  # 场次令牌持久化
            r = c2.get("/video/1")
            assert r.status_code == 200
            assert r.data == second  # 最后一次保存成功的录像仍可播放
            page = c2.get("/").get_data(as_text=True)
            assert "▶ 回看录像" in page
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_stale_upload_after_reset_rejected_even_same_seq():
    app, tmp, db, media = make_env()
    old_clip = make_mp4(seed=b"OLD")
    new_clip = make_mp4(seed=b"NEW")
    try:
        with app.test_client() as c:
            setup_meet(c, names=("甲", "乙"), heights="120")
            score(c, "fail")  # 旧场第 1 笔
            old_token = state_json(c)["meet_uuid"]
            r = upload(c, 1, old_token, old_clip)
            assert r.status_code == 200
            old_meet_dir = os.path.join(media, old_token)
            assert os.path.isdir(old_meet_dir)

            # 清空重开 -> 录入新场（不同名单/高度）-> 新场也产生第 1 笔
            r = c.post("/reset")
            assert r.status_code == 302
            setup_meet(c, names=("丙", "丁"), heights="120")
            pre = score(c, "fail")  # 对新场第 1 笔叫号记分
            new_token = state_json(c)["meet_uuid"]
            assert new_token != old_token
            assert pre["seq"] == 1          # 记分前是第 1 笔叫号
            assert state_json(c)["seq"] == 2  # 第 1 笔已入账：新场已有相同笔号

            # 旧页面迟到的上传：仍带着旧令牌、打新场的第 1 笔
            r = upload(c, 1, old_token, new_clip)
            assert r.status_code == 409
            j = r.get_json()
            assert j["ok"] is False and j["code"] == "stale_meet"
            assert "上一场" in j["error"] and "退回" in j["error"]

            # 新场第 1 笔没有被挂上旧录像
            r = c.get("/video/1")
            assert r.status_code == 404
            rows = raw_video_rows(db)
            assert rows == []  # 旧索引随 reset 清空，旧令牌上传未写入
            # 旧场目录已随清空删除，暂存区无残留
            assert not os.path.exists(old_meet_dir)
            assert staging_files(media) == []

            # 新令牌上传正常生效
            r = upload(c, 1, new_token, new_clip)
            assert r.status_code == 200, r.get_data(as_text=True)
            r = c.get("/video/1")
            assert r.status_code == 200 and r.data == new_clip

            # 页面上第 1 笔是新场的上传入口/回看，且令牌为新场
            page = c.get("/").get_data(as_text=True)
            assert 'value="%s"' % new_token in page
            assert 'value="%s"' % old_token not in page
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_correction_keeps_video_on_same_attempt():
    app, tmp, db, media = make_env()
    clip = make_mp4(seed=b"C")
    try:
        with app.test_client() as c:
            setup_meet(c)
            score(c, "fail")  # 第 1 笔：甲 120 失败
            token = state_json(c)["meet_uuid"]
            assert upload(c, 1, token, clip).status_code == 200

            # 改判第 1 笔 失败 -> 过杆（无后续记录，无冲突，应放行）
            r = c.post("/correct", data={"seq": 1, "result": "clear"},
                       follow_redirects=True)
            assert "已改判" in r.get_data(as_text=True)

            # 同一笔（seq=1）的录像仍在、仍可播放
            page = c.get("/").get_data(as_text=True)
            assert "/video/1" in page and "▶ 回看录像" in page
            r = c.get("/video/1")
            assert r.status_code == 200 and r.data == clip
            rows = raw_video_rows(db)
            assert len(rows) == 1 and rows[0]["seq"] == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_upload_unknown_seq_and_missing_token():
    app, tmp, db, media = make_env()
    clip = make_mp4()
    try:
        with app.test_client() as c:
            setup_meet(c)
            token = state_json(c)["meet_uuid"]
            score(c)
            r = upload(c, 999, token, clip)
            assert r.status_code == 404

            r = upload(c, 1, "", clip)
            assert r.status_code == 409

            r = c.post("/attempt/1/video",
                       data={"ajax": "1"},
                       content_type="multipart/form-data")
            assert r.status_code == 400
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_oversize_upload_returns_413_json():
    app, tmp, db, media = make_env()
    app.config["MAX_CONTENT_LENGTH"] = 2048  # 只允许约 2KB 请求体
    clip = make_mp4(seed=b"X", mdat_payload=b"x" * 20000)
    try:
        with app.test_client() as c:
            setup_meet(c)
            score(c)
            token = state_json(c)["meet_uuid"]
            r = upload(c, 1, token, clip)
            assert r.status_code == 413
            j = r.get_json()
            assert j["ok"] is False and "上限" in j["error"]
            assert c.get("/video/1").status_code == 404
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _run_all():
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} 个录像集成测试全部通过")


if __name__ == "__main__":
    _run_all()

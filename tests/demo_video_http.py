#!/usr/bin/env python3
"""试跳录像端到端演示 + 自测（真实 gunicorn 2 worker，与 Dockerfile 同一启动命令）。

自动完成：
  1. 生成两段真实 H.264 MP4（ffmpeg）与伪 MP4 / 截断 MP4；
  2. 启动 gunicorn（2 worker，DATABASE/MEDIA_DIR 指向演示目录，
     目录布局与 docker-compose 的 ./data:/data 一致）；
  3. 流水页每笔试跳都有上传入口，上传真片后可 Range 回看；
  4. 换片失败（伪文件/截断文件）后原片逐字节不变；普通表单失败在流水页闪错；
  5. 慢速上传进行中，并发执行记分、改判、回看原片，全部照常；
  6. 回归运行 tests/test_http_concurrency.py（双 worker 并发记分/改判）；
  7. 清空重开 + 新场已有相同笔号后，旧页面令牌的迟到上传被 409 退回；
  8. 重启服务后最后一次保存成功的录像仍可播放。

用法：
  /tmp/venv/bin/python tests/demo_video_http.py [port] [demo_dir] [--keep]
默认 port=8011，demo_dir=/tmp/video-demo；--keep 表示结束后保留服务进程。
"""

import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 8011
DEMO_DIR = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("--") \
    else "/tmp/video-demo"
KEEP = "--keep" in sys.argv
BASE = "http://127.0.0.1:%d" % PORT

FAILURES = []
CHECKS = 0


def check(cond, label, detail=""):
    global CHECKS
    CHECKS += 1
    mark = "[PASS]" if cond else "[FAIL]"
    print("%s %s%s" % (mark, label, (" -- " + detail) if detail and not cond else ""),
          flush=True)
    if not cond:
        FAILURES.append(label)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find_ffmpeg():
    try:
        import imageio_ffmpeg  # type: ignore
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def run_ffmpeg(ff, out, *args):
    cmd = [ff, "-y", "-loglevel", "error", *args, out]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg 生成失败 %s: %s" % (out, r.stderr[-500:]))


def wait_port(timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=1):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def http_get(path, timeout=30):
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def post_form(path, data, timeout=30):
    """不跟随重定向：302 即事务已受理。"""
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(BASE + path, data=body, method="POST")
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPHandler())
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def get_state():
    code, body = http_get("/api/state")
    assert code == 200, body[:200]
    return json.loads(body.decode())


def curl_upload(seq, token, file_path, ajax=True, rate=None, extra=None,
                cookie=None):
    """用 curl 发 multipart 上传；返回 (http_code, response_bytes, proc_or_None)。"""
    cmd = ["curl", "-sS", "--max-time", "120"]
    if rate:
        cmd += ["--limit-rate", rate]
    if cookie:
        cmd += ["-b", cookie, "-c", cookie]
    cmd += ["-o", "-", "-w", "\n__HTTP_CODE__:%{http_code}"]
    cmd += ["-F", "meet_uuid=" + token]
    if ajax:
        cmd += ["-F", "ajax=1"]
    cmd += ["-F", "video=@%s;type=video/mp4" % file_path]
    if extra:
        cmd += extra
    cmd.append(BASE + "/attempt/%d/video" % seq)
    p = subprocess.run(cmd, capture_output=True)
    out = p.stdout
    marker = b"\n__HTTP_CODE__:"
    code = None
    if marker in out:
        body, _, tail = out.rpartition(marker)
        code = int(tail.strip() or b"0")
    else:
        body = out
    return code, body, p.stderr.decode(errors="replace")


def curl_range(seq, rng, out_path, cookie=None):
    cmd = ["curl", "-sS", "-r", rng, "-D", out_path + ".hdr",
           "-o", out_path, "-w", "%{http_code}", BASE + "/video/%d" % seq]
    if cookie:
        cmd[1:1] = ["-b", cookie]
    r = subprocess.run(cmd, capture_output=True, text=True)
    code = int(r.stdout.strip() or "0")
    headers = {}
    try:
        with open(out_path + ".hdr", encoding="utf-8", errors="replace") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
    except OSError:
        pass
    body = open(out_path, "rb").read() if os.path.exists(out_path) else b""
    return code, headers, body


def curl_full(seq, out_path, cookie=None):
    cmd = ["curl", "-sS", "-D", out_path + ".hdr", "-o", out_path,
           "-w", "%{http_code}", BASE + "/video/%d" % seq]
    if cookie:
        cmd[1:1] = ["-b", cookie]
    r = subprocess.run(cmd, capture_output=True, text=True)
    code = int(r.stdout.strip() or "0")
    return code, open(out_path, "rb").read() if os.path.exists(out_path) else b""


def start_server():
    os.makedirs(DEMO_DIR, exist_ok=True)
    log = open(os.path.join(DEMO_DIR, "gunicorn.log"), "ab")
    env = os.environ.copy()
    env["DATABASE"] = os.path.join(DEMO_DIR, "meet.db")
    env["MEDIA_DIR"] = os.path.join(DEMO_DIR, "videos")
    env["SECRET_KEY"] = "demo-video-secret"
    env["MAX_VIDEO_MB"] = "100"
    cmd = [sys.executable, "-m", "gunicorn",
           "-b", "127.0.0.1:%d" % PORT, "-w", "2",
           "--timeout", "300", "app:create_app()"]
    proc = subprocess.Popen(cmd, cwd=REPO_ROOT, env=env,
                             stdout=log, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL,
                             start_new_session=True)
    return proc, log


def stop_server(proc, log):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        proc.wait()
    try:
        log.close()
    except Exception:
        pass


def main():
    if not shutil.which("curl"):
        print("需要 curl 运行本演示脚本")
        return 2
    if os.path.exists(DEMO_DIR):
        shutil.rmtree(DEMO_DIR, ignore_errors=True)
    clips = os.path.join(DEMO_DIR, "clips")
    os.makedirs(clips, exist_ok=True)

    ff = find_ffmpeg()
    print("=== 试跳录像端到端演示 ===")
    print("仓库: %s" % REPO_ROOT)
    print("演示目录(等价 compose 的 ./data): %s" % DEMO_DIR)
    print("ffmpeg: %s" % (ff or "未找到（将使用盒结构最小 MP4 替代）"))

    red = os.path.join(clips, "red.mp4")
    blue = os.path.join(clips, "blue.mp4")
    green = os.path.join(clips, "green.mp4")
    persist = os.path.join(clips, "persist.mp4")
    bad = os.path.join(clips, "bad.mp4")
    trunc = os.path.join(clips, "trunc.mp4")

    if ff:
        run_ffmpeg(ff, red, "-f", "lavfi", "-i",
                   "color=c=0xc0392b:s=320x240:d=2:r=25",
                   "-c:v", "libx264", "-preset", "veryfast",
                   "-pix_fmt", "yuv420p", "-movflags", "+faststart")
        run_ffmpeg(ff, blue, "-f", "lavfi", "-i",
                   "color=c=0x1d4ed8:s=320x240:d=2:r=25",
                   "-c:v", "libx264", "-preset", "veryfast",
                   "-pix_fmt", "yuv420p", "-movflags", "+faststart")
        run_ffmpeg(ff, green, "-f", "lavfi", "-i",
                   "testsrc2=s=640x480:d=8:r=25",
                   "-c:v", "libx264", "-preset", "veryfast",
                   "-pix_fmt", "yuv420p", "-movflags", "+faststart")
        run_ffmpeg(ff, persist, "-f", "lavfi", "-i",
                   "color=c=0xf59e0b:s=320x240:d=1:r=25",
                   "-c:v", "libx264", "-preset", "veryfast",
                   "-pix_fmt", "yuv420p", "-movflags", "+faststart")
    else:
        # 兜底：结构完整的最小 MP4（容器校验/Range 仍可测，非真实编码画面）
        import struct
        def mini(path, payload):
            def box(k, p):
                return struct.pack(">I4s", 8 + len(p), k.encode()) + p
            with open(path, "wb") as f:
                f.write(box("ftyp", b"isom" + struct.pack(">I", 0x200)
                            + b"isom"))
                f.write(box("moov", b"\0" * 96))
                f.write(box("mdat", payload))
        mini(red, b"R" * 20000)
        mini(blue, b"B" * 20000)
        mini(green, b"G" * 200000)
        mini(persist, b"P" * 20000)
    with open(bad, "wb") as f:
        f.write(b"this is plain text, not an mp4\n" * 100)
    with open(trunc, "wb") as f:  # 真实 MP4 砍头？砍尾部 1500 字节
        with open(red, "rb") as src:
            data = src.read()
        f.write(data[:1500])
    for p in (red, blue, green, persist, bad, trunc):
        print("  夹具 %-12s %8d 字节" % (os.path.basename(p), os.path.getsize(p)))

    proc, log = start_server()
    try:
        if not wait_port():
            print("[FATAL] gunicorn 未启动，日志尾部：")
            print(open(os.path.join(DEMO_DIR, "gunicorn.log"),
                       errors="replace").read()[-3000:])
            return 2
        print("[OK] gunicorn 2 worker 已启动 %s" % BASE)

        # ---- 建场：甲乙 / 120 125，造出 4 笔记录 ----
        post_form("/reset", {})
        code, _ = post_form("/setup", {"names": "甲\n乙", "heights": "120 125"})
        check(code == 302, "录入名单/高度")

        def score_current(result):
            s = get_state()
            code, _ = post_form("/score", {
                "seq": s["seq"], "athlete_id": s["current"]["athlete_id"],
                "height_id": s["current"]["height_id"], "result": result})
            return code, s

        for result in ("fail", "fail", "fail"):  # 甲三连败淘汰（第1-3笔）
            code, s = score_current(result)
            check(code == 302, "记分 %s（第 %d 笔）" % (result, s["seq"]))
        code, s4 = score_current("clear")  # 第4笔：乙 @120 过杆
        check(code == 302 and s4["current"]["athlete"] == "乙",
              "第4笔乙在120过杆，随后升到125", json.dumps(s4["current"], ensure_ascii=False))
        st = get_state()
        check(st["seq"] == 5 and st["current"]["height"] == 125.0,
              "当前叫号为第5笔 乙/125", json.dumps(st["current"], ensure_ascii=False))

        page_code, page_bytes = http_get("/")
        page = page_bytes.decode()
        import re
        m = re.search(r'name="meet_uuid" value="([0-9a-f]+)"', page)
        token = m.group(1) if m else ""
        check(bool(token), "流水页渲染出当前场次令牌", token)
        check(page.count('class="video-form"') == 4,
              "4 笔已记试跳各有一个上传入口（实际 %d）"
              % page.count('class="video-form"'))
        check(page.count('btn-play js-video-open') == 0, "尚无录像时没有回看按钮")
        old_page_html = page  # 保留旧页面，模拟裁判一直开着的流水页

        media_root = os.path.join(DEMO_DIR, "videos")

        # ---- 上传红片到第 1 笔并验证播放/Range ----
        code, body, err = curl_upload(1, token, red)
        j = json.loads(body.decode())
        check(code == 200 and j.get("ok"), "上传红片到第1笔成功",
              "code=%s body=%s err=%s" % (code, body[:200], err[:200]))
        check(j["url"].startswith("/video/1"), "返回播放地址", j.get("url", ""))

        out = os.path.join(DEMO_DIR, "range.bin")
        code, hdr, chunk = curl_range(1, "0-99", out)
        check(code == 206 and hdr.get("content-range", "").startswith(
            "bytes 0-99/%d" % os.path.getsize(red)),
            "Range 请求返回 206 与正确 Content-Range",
            "code=%s hdr=%s" % (code, hdr))
        check(chunk == open(red, "rb").read()[:100], "Range 分段字节正确")
        code, full = curl_full(1, os.path.join(DEMO_DIR, "play1.bin"))
        check(code == 200 and hashlib.sha256(full).hexdigest() == sha256_file(red),
              "整段播放与原文件 SHA-256 一致")
        page = http_get("/")[1].decode()
        check('data-url="/video/1?v=' in page and "▶ 回看录像" in page,
              "流水页第1笔出现「回看录像」按钮与播放地址")

        # ---- 演示换片失败：伪 MP4、截断 MP4 ----
        code, body, _ = curl_upload(1, token, bad)
        try:
            jb = json.loads(body.decode())
        except Exception:
            jb = {}
        check(code == 400 and not jb.get("ok") and "MP4" in jb.get("error", ""),
              "换片失败①：文本伪装 MP4 被拒（400）", body[:200].decode(errors="replace"))
        code, body, _ = curl_upload(1, token, trunc)
        try:
            jt = json.loads(body.decode())
        except Exception:
            jt = {}
        check(code == 400 and not jt.get("ok"),
              "换片失败②：截断 MP4 被拒（400）", body[:200].decode(errors="replace"))
        code, still_red = curl_full(1, os.path.join(DEMO_DIR, "play1-after-fail.bin"))
        check(code == 200 and hashlib.sha256(still_red).hexdigest() == sha256_file(red),
              "两次换片失败后第1笔仍是原红片")

        # 普通表单（无 AJAX）失败 -> 302 + cookie 会话闪错，流水页可见
        cookie = os.path.join(DEMO_DIR, "cookies.txt")
        cmd = ["curl", "-sS", "-c", cookie, "-b", cookie, "-o", "/dev/null",
               "-w", "%{http_code}",
               "-F", "meet_uuid=" + token, "-F", "video=@%s;type=video/mp4" % bad,
               BASE + "/attempt/1/video"]
        c = subprocess.run(cmd, capture_output=True, text=True)
        check(c.stdout.strip() == "302", "普通表单换片失败返回 302 重定向", c.stdout)
        pc = subprocess.run(["curl", "-sS", "-b", cookie, BASE + "/"],
                            capture_output=True)
        page_cookie = pc.stdout.decode(errors="replace")
        check("flash error" in page_cookie and "MP4" in page_cookie,
              "流水页显示换片失败的红色提示")

        # ---- 换片成功：蓝片替换红片 ----
        code, body, _ = curl_upload(1, token, blue)
        j = json.loads(body.decode())
        check(code == 200 and j.get("ok"), "换片成功：蓝片存好并切换指针",
              body[:200].decode(errors="replace"))
        code, blue_play = curl_full(1, os.path.join(DEMO_DIR, "play1-blue.bin"))
        check(code == 200 and hashlib.sha256(blue_play).hexdigest() == sha256_file(blue),
              "换片后播放的是新蓝片")
        seq1_dir = os.path.join(media_root, token)
        seq1_files = [n for n in os.listdir(seq1_dir) if n.startswith("1-")] \
            if os.path.isdir(seq1_dir) else []
        check(len(seq1_files) == 1, "旧红片文件已清理，第1笔目录仅留当前片: %s"
              % seq1_files)

        # ---- 慢速上传绿片到第2笔，传输期间照常记分/改判/回看 ----
        green_size = os.path.getsize(green)
        rate = "256k"
        codefile = open(os.path.join(DEMO_DIR, "up2-code.txt"), "w")
        up_cmd = ["curl", "-sS", "--limit-rate", rate, "--max-time", "120",
                  "-o", os.path.join(DEMO_DIR, "up2.json"),
                  "-w", "%{http_code}",
                  "-F", "meet_uuid=" + token, "-F", "ajax=1",
                  "-F", "video=@%s;type=video/mp4" % green,
                  BASE + "/attempt/2/video"]
        t0 = time.time()
        up_proc = subprocess.Popen(up_cmd, stdout=codefile,
                                    stderr=subprocess.DEVNULL)
        print("[DEMO] 绿片 %d 字节以 %s 限速开始上传（第2笔），t=0.0s"
              % (green_size, rate), flush=True)

        overlap_ops = []
        # 传输窗口内：记第5笔 乙/125 失败（乙在125的第1败）
        code, s5 = score_current("fail")
        overlap_ops.append(("score-seq5-fail", code))
        check(code == 302, "上传进行中：记分第5笔照常受理")
        # 失败后乙仍在125待跳 -> 第6笔还是乙/125；再记一次失败（第2败）
        st_now = get_state()
        check(st_now["seq"] == 6 and st_now["current"]["athlete"] == "乙",
              "第5笔后当前叫号推进到第6笔 乙/125",
              json.dumps(st_now["current"], ensure_ascii=False))
        code, _ = post_form("/score", {
            "seq": 6, "athlete_id": st_now["current"]["athlete_id"],
            "height_id": st_now["current"]["height_id"], "result": "fail"})
        overlap_ops.append(("score-seq6-fail", code))
        check(code == 302, "上传进行中：记分第6笔照常受理")
        # 改判最新一笔（第6笔 乙/125 失败 -> 免跳，其后无记录，无冲突应接受）
        code, body = post_form("/correct", {"seq": 6, "result": "pass"})
        overlap_ops.append(("correct-seq6", code))
        check(code == 302, "上传进行中：改判第6笔照常受理（302，落库以查库为准）")
        # 回看第1笔当前蓝片（Range）
        code, hdr, chunk = curl_range(1, "0-2047", os.path.join(DEMO_DIR, "mid-range.bin"))
        overlap_ops.append(("range-video1", code))
        check(code == 206 and chunk == open(blue, "rb").read()[:2048],
              "上传进行中：原片（第1笔蓝片）Range 回看正常")
        # 轮询赛况
        st = None
        for _ in range(4):
            st = get_state()
            overlap_ops.append(("poll", st["seq"]))
            time.sleep(0.5)
        check(st["seq"] == 7, "上传进行中：轮询看到笔数为 7（第5、6笔各入一笔，改判不增笔；实际 %s）" % st["seq"])

        up_code = up_proc.wait(timeout=120)
        dt = time.time() - t0
        codefile.close()
        up_code_str = open(os.path.join(DEMO_DIR, "up2-code.txt")).read().strip()
        up_json = json.loads(open(os.path.join(DEMO_DIR, "up2.json")).read())
        print("[DEMO] 绿片上传结束：HTTP %s，耗时 %.1fs；期间操作: %s"
              % (up_code_str, dt, overlap_ops), flush=True)
        check(up_code_str == "200" and up_json.get("ok"),
              "慢速上传完成且第2笔录像生效", str(up_json)[:200])
        code, green_play = curl_full(2, os.path.join(DEMO_DIR, "play2-green.bin"))
        check(code == 200 and hashlib.sha256(green_play).hexdigest() == sha256_file(green),
              "第2笔播放的正是上传的绿片")

        # 直接查库确认并发期的记分/改判落库
        import sqlite3
        conn = sqlite3.connect(os.path.join(DEMO_DIR, "meet.db"))
        conn.row_factory = sqlite3.Row
        rows = {r["seq"]: dict(r) for r in conn.execute(
            "SELECT seq,result FROM attempt ORDER BY seq")}
        conn.close()
        check(rows[5]["result"] == "fail" and rows[6]["result"] == "pass",
              "并发期记分=第5笔fail、改判=第6笔pass 均已落库",
              json.dumps(rows, ensure_ascii=False))

        # ---- 回归：原有真实 HTTP 并发/改判测试（双 worker） ----
        print("[DEMO] 运行 tests/test_http_concurrency.py 回归 …", flush=True)
        env = os.environ.copy()
        env["BASE_URL"] = BASE
        env["DATABASE"] = os.path.join(DEMO_DIR, "meet.db")
        reg = subprocess.run(
            [sys.executable, "-I",
             os.path.join(REPO_ROOT, "tests", "test_http_concurrency.py")],
            env=env, capture_output=True, text=True, timeout=180)
        print(reg.stdout[-1200:], flush=True)
        if reg.returncode != 0:
            print(reg.stderr[-2000:], flush=True)
        check(reg.returncode == 0, "原有 HTTP 并发/改判回归全部通过")

        # ---- 演示清空重开后旧上传被退回（新场已有相同笔号） ----
        old_token = token
        stale_page_saved = old_page_html
        check('name="meet_uuid" value="%s"' % old_token in stale_page_saved
              and ('/attempt/1/video' in stale_page_saved),
              "旧流水页表单确实携带旧场次令牌与第1笔上传地址")

        code, _ = post_form("/reset", {})
        check(code == 302, "执行清空重开")
        code, _ = post_form("/setup", {"names": "丙\n丁", "heights": "120"})
        check(code == 302, "新场录入 丙/丁 与高度120")
        st = get_state()
        new_token = st["meet_uuid"]
        check(new_token != old_token, "新场场次令牌已轮换", "%s -> %s"
              % (old_token[:8], new_token[:8]))
        score_current("fail")  # 新场第 1 笔（丙）入账 -> 新场也有笔号 1
        st = get_state()
        check(st["seq"] == 2, "新场已存在第 1 笔（相同笔号）", "seq=%s" % st["seq"])

        # 模拟裁判没刷新旧页面，直接用旧页表单迟到上传蓝片到 /attempt/1/video
        code, body, err = curl_upload(1, old_token, blue)
        try:
            sj = json.loads(body.decode())
        except Exception:
            sj = {}
        check(code == 409 and sj.get("code") == "stale_meet"
              and "上一场" in sj.get("error", "") and "退回" in sj.get("error", ""),
              "重开后旧场次迟到上传被 409 退回并说明原因",
              "code=%s body=%s" % (code, body[:300].decode(errors="replace")))
        code, _ = http_get("/video/1")
        check(code == 404, "新场第1笔没有挂上任何旧录像（播放 404）")
        new_page = http_get("/")[1].decode()
        check('value="%s"' % new_token in new_page
              and 'value="%s"' % old_token not in new_page,
              "新流水页只携带新场次令牌")
        check(new_page.count("btn-play js-video-open") == 0,
              "新场流水页尚无录像回看按钮")
        staging_left = os.listdir(os.path.join(media_root, ".staging")) \
            if os.path.isdir(os.path.join(media_root, ".staging")) else []
        check(staging_left == [], "被退回上传的暂存分片已清理", str(staging_left))
        check(not os.path.isdir(os.path.join(media_root, old_token)),
              "旧场录像目录已随清空删除")

        # ---- 重启服务：最后一次保存成功的录像仍可播放 ----
        code, body, _ = curl_upload(1, new_token, persist)
        pj = json.loads(body.decode())
        check(code == 200 and pj.get("ok"), "新场第1笔上传持久片成功",
              body[:200].decode(errors="replace"))
        code, before_restart = curl_full(1, os.path.join(DEMO_DIR, "persist-before.bin"))
        check(hashlib.sha256(before_restart).hexdigest() == sha256_file(persist),
              "重启前持久片可播放且字节一致")

        print("[DEMO] 重启 gunicorn 进程（同一 DATABASE/MEDIA_DIR）…", flush=True)
        stop_server(proc, log)
        proc, log = start_server()
        if not wait_port():
            print("[FATAL] 重启后 gunicorn 未启动")
            print(open(os.path.join(DEMO_DIR, "gunicorn.log"),
                       errors="replace").read()[-3000:])
            return 2
        st = get_state()
        check(st["meet_uuid"] == new_token and st["ready"],
              "重启后数据库场次与赛况仍在", json.dumps(st, ensure_ascii=False)[:200])
        code, after_restart = curl_full(1, os.path.join(DEMO_DIR, "persist-after.bin"))
        check(code == 200
              and hashlib.sha256(after_restart).hexdigest() == sha256_file(persist),
              "重启后仍能播放最后一次保存成功的录像（SHA-256 一致）")
        code, hdr, chunk = curl_range(1, "0-49",
                                      os.path.join(DEMO_DIR, "persist-range.bin"))
        check(code == 206 and chunk == open(persist, "rb").read()[:50],
              "重启后 Range 拖动播放正常")
        page = http_get("/")[1].decode()
        check("▶ 回看录像" in page and "/video/1" in page,
              "重启后流水页仍显示该笔回看入口")

        print("\n=== 演示结果：%d 项检查，%d 项失败 ===" % (CHECKS, len(FAILURES)))
        if FAILURES:
            print("失败项:")
            for f in FAILURES:
                print("  -", f)
            return 1
        print("全部通过。演示目录: %s" % DEMO_DIR)
        if KEEP:
            print("服务仍在运行: %s （PID %d，日志 %s）"
                  % (BASE, proc.pid, os.path.join(DEMO_DIR, "gunicorn.log")))
            # 不 stop_server
            return 0
        return 0
    finally:
        if not KEEP:
            try:
                stop_server(proc, log)
                print("[DEMO] 已停止 gunicorn")
            except Exception as e:
                print("停止服务时异常: %s" % e)


if __name__ == "__main__":
    sys.exit(main())

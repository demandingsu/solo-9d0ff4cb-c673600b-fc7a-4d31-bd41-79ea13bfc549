"""校运会跳高叫号台 Flask 应用。

页面：
  GET  /            叫号台主页（当前叫号、记分、赛况表、试跳流水+录像、改判、清空重开）
  GET  /setup       录入选手名单与横杆高度
  POST /setup       保存（已有试跳记录时禁止）
  POST /score       裁判记分：过杆/失败/免跳
  POST /correct     改判旧记录（冲突则指出第一条冲突，赛况照旧）
  POST /reset       清空全部数据并轮换场次令牌（旧场迟到录像上传随之被拒）
  GET  /api/state   当前赛况 JSON（供页面轮询）
  POST /attempt/<seq>/video  为某笔试跳上传/更换 MP4（暂存校验后原子切换指针）
  GET  /video/<seq>          播放该笔当前生效录像（支持 Range）
"""

from __future__ import annotations

import os
import shutil
import sqlite3

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)

from . import db as dbmod
from . import video as video_mod
from .engine import RESULT_LABELS, RESULTS, EngineError, replay


def create_app(database=None):
    app = Flask(__name__)
    app.config["DATABASE"] = database or os.environ.get(
        "DATABASE", os.path.join(app.instance_path, "meet.db")
    )
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    # 录像目录默认与数据库同目录（Compose 中即 /data/videos，挂在 ./data 卷上，
    # 重启/重建容器后仍在）；也可用 MEDIA_DIR 显式指定。
    app.config["MEDIA_DIR"] = os.environ.get(
        "MEDIA_DIR", os.path.join(os.path.dirname(app.config["DATABASE"]), "videos")
    )
    app.config["MAX_VIDEO_MB"] = int(os.environ.get("MAX_VIDEO_MB", "500"))
    # 整个 multipart 请求体的上限（含表单开销），超限由 413 处理器提示
    app.config["MAX_CONTENT_LENGTH"] = (
        app.config["MAX_VIDEO_MB"] + 2
    ) * 1024 * 1024
    os.makedirs(os.path.dirname(app.config["DATABASE"]), exist_ok=True)
    os.makedirs(app.config["MEDIA_DIR"], exist_ok=True)
    video_mod.clean_staging(app.config["MEDIA_DIR"])

    app.teardown_appcontext(dbmod.close_db)
    with app.app_context():
        dbmod.init_db(app)

    # ---------- 状态组装 ----------

    def build_state():
        db = dbmod.get_db()
        athletes = dbmod.load_athletes(db)
        heights = dbmod.load_heights(db)
        attempts = dbmod.load_attempts(db)
        rep = replay(athletes, heights, attempts)

        a_map = {a["id"]: a for a in athletes}
        h_map = {h["id"]: h for h in heights}
        current = rep["current"]

        # 每位选手各高度的记录（用于赛况表）
        grid = {}
        for att in attempts:
            grid.setdefault(att["athlete_id"], {})[att["height_id"]] = att

        # 当前场次每笔试跳的生效录像（改判只改 result，不影响这里的指针）
        meet_uuid = dbmod.get_meet_uuid(db)
        videos = {}
        for seq, v in dbmod.load_videos(db, meet_uuid).items():
            videos[seq] = {
                "url": url_for(
                    "video_play",
                    seq=seq,
                    v=(v["uploaded_at"] or "").replace(" ", "T"),
                ),
                "size": v["size"],
                "size_kb": round((v["size"] or 0) / 1024, 1),
                "uploaded_at": v["uploaded_at"],
                "orig_name": v["orig_name"],
            }

        return {
            "athletes": athletes,
            "heights": heights,
            "attempts": attempts,
            "a_map": a_map,
            "h_map": h_map,
            "replay": rep,
            "grid": grid,
            "current": current,
            "ready": bool(athletes and heights),
            "meet_uuid": meet_uuid,
            "videos": videos,
        }

    # ---------- 页面 ----------

    @app.route("/")
    def index():
        st = build_state()
        return render_template("index.html", st=st, labels=RESULT_LABELS)

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        db = dbmod.get_db()
        if request.method == "POST":
            names = _parse_names(request.form.get("names", ""))
            values, herr = _parse_heights(request.form.get("heights", ""))
            if not names:
                flash("名单不能为空（每行一个姓名）", "error")
            elif herr:
                flash(herr, "error")
            else:
                dbmod.begin_immediate()
                try:
                    if dbmod.load_attempts(db):
                        db.execute("ROLLBACK")
                        flash("已有试跳记录，请先清空再重新录入", "error")
                    else:
                        dbmod.replace_roster(db, names, values)
                        db.execute("COMMIT")
                        flash(
                            "已录入 %d 名选手、%d 个高度"
                            % (len(names), len(values)),
                            "ok",
                        )
                        return redirect(url_for("index"))
                except Exception:
                    _safe_rollback(db)
                    raise
        return render_template(
            "setup.html",
            athletes=dbmod.load_athletes(db),
            heights=dbmod.load_heights(db),
        )

    @app.route("/score", methods=["POST"])
    def score():
        seq = _to_int(request.form.get("seq"))
        aid = _to_int(request.form.get("athlete_id"))
        hid = _to_int(request.form.get("height_id"))
        result = request.form.get("result", "")
        if result not in RESULTS:
            flash("无效的试跳结果", "error")
            return redirect(url_for("index"))

        db = dbmod.begin_immediate()
        try:
            state = _snapshot(db)
            rep = replay(state["athletes"], state["heights"], state["attempts"])
            conflict = _check_call(rep, seq, aid, hid)
            if conflict:
                db.execute("ROLLBACK")
                flash(conflict, "error")
                return redirect(url_for("index"))
            db.execute(
                "INSERT INTO attempt(athlete_id, height_id, result) VALUES (?, ?, ?)",
                (aid, hid, result),
            )
            db.execute("COMMIT")
        except Exception:
            _safe_rollback(db)
            raise
        flash("已记录：%s —— %s" % (_call_desc(aid, hid), RESULT_LABELS[result]), "ok")
        return redirect(url_for("index"))

    @app.route("/correct", methods=["POST"])
    def correct():
        seq = _to_int(request.form.get("seq"))
        new_result = request.form.get("result", "")
        if new_result not in RESULTS:
            flash("改判结果无效", "error")
            return redirect(url_for("index"))

        db = dbmod.begin_immediate()
        try:
            state = _snapshot(db)
            target = next(
                (a for a in state["attempts"] if a["seq"] == seq), None
            )
            if target is None:
                db.execute("ROLLBACK")
                flash("找不到第 %d 笔记录" % seq, "error")
                return redirect(url_for("index"))
            if target["result"] == new_result:
                db.execute("ROLLBACK")
                flash("新结果与原记录相同，无需改判", "error")
                return redirect(url_for("index"))

            # 从被改判那笔起重放，找第一条与现存记录不符的叫号
            prefix = [a for a in state["attempts"] if a["seq"] < seq]
            later = [a for a in state["attempts"] if a["seq"] > seq]
            trial = prefix + [
                {
                    "seq": seq,
                    "athlete_id": target["athlete_id"],
                    "height_id": target["height_id"],
                    "result": new_result,
                }
            ]
            conflict = _first_conflict(
                state["athletes"], state["heights"], trial, later
            )
            if conflict:
                db.execute("ROLLBACK")
                flash("改判被拒：" + conflict, "error")
                return redirect(url_for("index"))

            db.execute(
                "UPDATE attempt SET result = ? WHERE seq = ?", (new_result, seq)
            )
            db.execute("COMMIT")
        except Exception:
            _safe_rollback(db)
            raise
        flash(
            "第 %d 笔已改判为“%s”，后续叫号仍然一致"
            % (seq, RESULT_LABELS[new_result]),
            "ok",
        )
        return redirect(url_for("index"))

    @app.route("/reset", methods=["POST"])
    def reset():
        media_dir = app.config["MEDIA_DIR"]
        db = dbmod.begin_immediate()
        old_uuid = None
        try:
            old_uuid = dbmod.wipe_all(db)  # 内部轮换 meet_uuid、清录像索引
            db.execute("COMMIT")
        except Exception:
            _safe_rollback(db)
            raise
        # 提交成功后再删旧场录像目录；迟到的旧令牌上传会在各自事务里被拒并自清暂存
        if old_uuid:
            shutil.rmtree(os.path.join(media_dir, old_uuid), ignore_errors=True)
        flash("已清空全部名单、高度、试跳记录与本场录像，场次已重新开始", "ok")
        return redirect(url_for("setup"))

    @app.route("/api/state")
    def api_state():
        st = build_state()
        rep = st["replay"]
        cur = rep["current"]
        return jsonify(
            {
                "ready": st["ready"],
                "finished": rep["finished"],
                "seq": rep["seq"],
                "current": None
                if cur is None
                else {
                    "athlete_id": cur.athlete_id,
                    "height_id": cur.height_id,
                    "athlete": st["a_map"][cur.athlete_id]["name"],
                    "height": st["h_map"][cur.height_id]["value"],
                },
                "strike": rep["strike"],
                "alive": sorted(rep["alive"]),
                "meet_uuid": st["meet_uuid"],
            }
        )

    # ---------- 试跳录像 ----------

    @app.route("/attempt/<int:seq>/video", methods=["POST"])
    def upload_video(seq):
        """给第 seq 笔试跳挂载/更换 MP4 录像。

        上传体接收与校验在数据库事务之外完成（传输期间不阻塞记分/改判）；
        只有新文件落盘校验通过、并在写事务内核对场次与笔号后，
        才原子改名并切换数据库指针。任何失败都保留原片。
        """
        media_dir = app.config["MEDIA_DIR"]
        token = (request.form.get("meet_uuid") or "").strip()
        is_ajax = (
            request.form.get("ajax") == "1"
            or request.args.get("ajax") == "1"
            or "application/json" in request.headers.get("Accept", "")
        )
        upload = request.files.get("video")

        def fail(message, status, code="video_rejected"):
            if is_ajax:
                return jsonify(ok=False, error=message, code=code), status
            flash(message, "error")
            return redirect(url_for("index") + "#flow")

        if upload is None or not upload.filename:
            return fail("未选择要上传的 MP4 文件", 400)

        # 1) 流式落暂存 + 容器校验（慢传输只占本请求，不持数据库锁）
        try:
            staging, size, sha = video_mod.save_staging(upload, media_dir)
        except video_mod.VideoError as e:
            return fail(str(e), 400)
        except OSError as e:
            app.logger.exception("录像暂存写入失败 seq=%s", seq)
            return fail("录像保存失败（磁盘错误）：%s；原片继续保留" % e, 500,
                        code="save_failed")

        # 2) 写事务内核对场次令牌与笔号，再发布新文件、切换指针
        try:
            db = dbmod.begin_immediate()
        except Exception:
            video_mod._quiet_unlink(staging)
            raise
        final_rel = None
        renamed = False
        old_name = None
        try:
            cur_uuid = dbmod.get_meet_uuid(db)
            if not token or token != cur_uuid:
                db.execute("ROLLBACK")
                video_mod._quiet_unlink(staging)
                return fail(
                    "该上传属于已清空重开的上一场（场次已更换），文件已退回、"
                    "未写入当前比赛；即使新场已有第 %d 笔，也不会挂错录像" % seq,
                    409, code="stale_meet",
                )
            if db.execute(
                "SELECT 1 FROM attempt WHERE seq = ?", (seq,)
            ).fetchone() is None:
                db.execute("ROLLBACK")
                video_mod._quiet_unlink(staging)
                return fail("第 %d 笔试跳不存在，无法挂载录像" % seq, 404)

            old = dbmod.get_video(db, cur_uuid, seq)
            old_name = old["file_name"] if old else None

            final_rel = video_mod.final_rel_path(cur_uuid, seq)
            final_abs = os.path.join(media_dir, final_rel)
            os.makedirs(os.path.dirname(final_abs), exist_ok=True)
            os.replace(staging, final_abs)  # 同文件系统原子改名
            renamed = True

            dbmod.upsert_video(
                db, cur_uuid, seq, final_rel,
                (upload.filename or "")[:255], size, sha,
            )
            db.execute("COMMIT")
        except Exception:
            _safe_rollback(db)
            # 发布未完成：清掉暂存/半成品新片；数据库指针仍指向原片
            video_mod._quiet_unlink(staging)
            if final_rel is not None and not renamed:
                video_mod._quiet_unlink(os.path.join(media_dir, final_rel))
            elif final_rel is not None:
                # 改名成功但提交失败的极小窗口：新文件孤立，指针未切换
                video_mod._quiet_unlink(os.path.join(media_dir, final_rel))
            raise

        # 3) 提交成功后清理被替换的旧文件（失败也不影响新片生效）
        if old_name and old_name != final_rel:
            video_mod._quiet_unlink(os.path.join(media_dir, old_name))

        cache_bust = sha[:16]
        play_url = url_for("video_play", seq=seq, v=cache_bust)
        size_text = "%.1f MB" % (size / 1024 / 1024) if size >= 1024 * 1024 \
            else "%.1f KB" % (size / 1024)
        message = "第 %d 笔录像已存好并可回看（%s）" % (seq, size_text)
        if is_ajax:
            return jsonify(
                ok=True, seq=seq, url=play_url, size=size,
                meet_uuid=cur_uuid, message=message,
            )
        flash(message, "ok")
        return redirect(url_for("index") + "#flow")

    @app.route("/video/<int:seq>")
    def video_play(seq):
        """播放某笔试跳当前生效的录像，支持 Range（拖动/分段加载）。"""
        db = dbmod.get_db()
        meet_uuid = dbmod.get_meet_uuid(db)
        row = dbmod.get_video(db, meet_uuid, seq)
        if row is None:
            abort(404)
        media_dir = app.config["MEDIA_DIR"]
        if video_mod.resolve_inside(media_dir, row["file_name"]) is None:
            app.logger.error("录像文件缺失或路径非法: seq=%s file=%s",
                             seq, row["file_name"])
            abort(404)
        resp = send_from_directory(
            media_dir, row["file_name"],
            mimetype="video/mp4", conditional=True,
        )
        # URL 带内容版本参数；这里再要求重验，换片后绝不播旧片
        resp.headers["Cache-Control"] = "private, max-age=0, must-revalidate"
        return resp

    @app.errorhandler(413)
    def too_large(_err):
        message = "录像超过大小上限（%d MB），请压缩后再传；原片继续保留" % (
            app.config["MAX_VIDEO_MB"]
        )
        ajax = request.args.get("ajax") == "1" or (
            "application/json" in request.headers.get("Accept", "")
        )
        if not ajax:
            try:  # 超限发生在解析 body 时，form 可能已不可读
                ajax = request.form.get("ajax") == "1"
            except Exception:
                ajax = False
        if ajax:
            return jsonify(ok=False, error=message, code="too_large"), 413
        flash(message, "error")
        return redirect(url_for("index") + "#flow")

    # ---------- 辅助 ----------

    def _snapshot(db):
        return {
            "athletes": dbmod.load_athletes(db),
            "heights": dbmod.load_heights(db),
            "attempts": dbmod.load_attempts(db),
        }

    def _safe_rollback(db):
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass  # 事务已结束（含已回滚），无需再抛，避免掩盖原始异常

    def _check_call(rep, seq, aid, hid):
        """核对一笔记分是否正好对应本次叫号，不符返回冲突说明。"""
        if rep["finished"]:
            return "比赛已结束（无人待跳），不再接受记分"
        cur = rep["current"]
        if seq != rep["seq"]:
            return (
                "叫号已过期：本页对应第 %d 笔，当前应为第 %d 笔，"
                "请刷新页面后再记分" % (seq, rep["seq"])
            )
        if aid != cur.athlete_id or hid != cur.height_id:
            return (
                "叫号已变更：当前应叫 %s（%s），请刷新页面后再记分"
                % (_call_desc(cur.athlete_id, cur.height_id),)
            )
        return None

    def _first_conflict(athletes, heights, trial, later):
        """把 trial 当作前缀重放，逐条核对 later，返回第一条冲突说明。"""
        try:
            rep = replay(athletes, heights, trial)
        except EngineError as e:
            return "重放至第 %d 笔即不成立：%s" % (len(trial), e)
        for old in later:
            cur = rep["current"]
            if cur is None:
                return (
                    "第 %d 笔冲突：改判后比赛已结束，但原记录仍有 %s 的试跳"
                    % (
                        old["seq"],
                        _name_of(athletes, old["athlete_id"]),
                    )
                )
            if (
                old["athlete_id"] != cur.athlete_id
                or old["height_id"] != cur.height_id
            ):
                return (
                    "第 %d 笔冲突：改判后应叫「%s / %s」，"
                    "而原记录是「%s / %s」；赛况照旧"
                    % (
                        old["seq"],
                        _name_of(athletes, cur.athlete_id),
                        _height_of(heights, cur.height_id),
                        _name_of(athletes, old["athlete_id"]),
                        _height_of(heights, old["height_id"]),
                    )
                )
            trial = trial + [
                {
                    "seq": old["seq"],
                    "athlete_id": old["athlete_id"],
                    "height_id": old["height_id"],
                    "result": old["result"],
                }
            ]
            rep = replay(athletes, heights, trial)
        return None

    def _call_desc(aid, hid):
        st = build_state()
        try:
            name = st["a_map"][aid]["name"]
            value = st["h_map"][hid]["value"]
        except KeyError:
            return "第 %s 人 / 高度#%s" % (aid, hid)
        return "%s / 高度 %s" % (name, value)

    def _parse_names(raw):
        names = []
        seen = set()
        for line in raw.splitlines():
            n = line.strip()
            if n and n not in seen:
                names.append(n)
                seen.add(n)
        return names

    def _parse_heights(raw):
        values = []
        for i, token in enumerate(raw.replace("，", ",").replace(",", " ").split()):
            try:
                v = float(token)
            except ValueError:
                return None, "高度第 %d 项不是数字：%s" % (i + 1, token)
            if v <= 0:
                return None, "高度必须为正数：%s" % token
            values.append(v)
        if values != sorted(values) or len(set(values)) != len(values):
            return None, "横杆高度必须严格递增且不重复"
        return values, None

    def _to_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    def _name_of(athletes, aid):
        for a in athletes:
            if a["id"] == aid:
                return a["name"]
        return "#%s" % aid

    def _height_of(heights, hid):
        for h in heights:
            if h["id"] == hid:
                return str(h["value"])
        return "#%s" % hid

    return app

"""校运会跳高叫号台 Flask 应用。

页面：
  GET  /            叫号台主页（显示当前姓名/高度、记分按钮、改判区、赛况）
  GET  /setup       录入选手名单与横杆高度
  POST /setup       保存（已有试跳记录时禁止）
  POST /score       裁判记分：过杆/失败/免跳
  POST /correct     改判旧记录（冲突则指出第一条冲突，赛况照旧）
  POST /reset       清空全部数据
  GET  /api/state   当前赛况 JSON（供页面轮询）
"""

from __future__ import annotations

import os
import sqlite3

from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from . import db as dbmod
from .engine import RESULT_LABELS, RESULTS, EngineError, replay


def create_app(database=None):
    app = Flask(__name__)
    app.config["DATABASE"] = database or os.environ.get(
        "DATABASE", os.path.join(app.instance_path, "meet.db")
    )
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    os.makedirs(os.path.dirname(app.config["DATABASE"]), exist_ok=True)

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
        db = dbmod.begin_immediate()
        try:
            dbmod.wipe_all(db)
            db.execute("COMMIT")
        except Exception:
            _safe_rollback(db)
            raise
        flash("已清空全部名单、高度与试跳记录", "ok")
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
            }
        )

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

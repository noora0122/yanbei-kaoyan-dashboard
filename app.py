"""
研备 · 考研备考任务与数据管理平台（课程示意项目）

运行方式：
    py -m pip install -r requirements.txt
    py app.py

浏览器访问：
    http://127.0.0.1:5000

首次启动会自动创建 kaoyan.db，并写入一套“以今天为基准”的示例数据。
"""

import json
import math
import os
import re
import sqlite3
import urllib.request
from datetime import date, datetime, time, timedelta
from pathlib import Path

from flask import (
    Flask,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

# ---------------------------------------------------------------------------
# 基础配置
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
# 支持通过环境变量指定测试数据库，默认使用项目目录下的 kaoyan.db
DB_PATH = Path(os.environ.get("YANBEI_DB", str(BASE_DIR / "kaoyan.db")))

STAGES = ["基础期", "强化期", "冲刺期", "模考期"]
DEFAULT_SUBJECTS = ["数学", "英语", "政治", "专业课"]
WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
SUBJECT_SPLIT_RE = re.compile(r"[,，、;；\n\r]+")

app = Flask(__name__)
# 演示项目固定密钥；正式部署请从环境变量读取随机值
app.secret_key = "yanbei-demo-secret-key"


# ---------------------------------------------------------------------------
# 数据库连接与初始化
# ---------------------------------------------------------------------------
def get_db():
    """获取当前请求的数据库连接（同一请求内复用）。"""
    if "db" not in g:
        g.db = sqlite3.connect(str(DB_PATH))
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    """请求结束后关闭连接。"""
    db = g.pop("db", None)
    if db is not None:
        db.close()


def get_setting(db, key, default=None):
    """读取 settings 表中的单个配置。"""
    row = db.execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    return row["value"] if row is not None else default


def set_setting(db, key, value):
    """写入或覆盖 settings 表中的配置。"""
    db.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (key, str(value)),
    )


def ensure_schema(db):
    """建表，并把旧版 checkins（duration_min）迁移为 manual_minutes。"""
    db.executescript(
        """
        -- 学习计划：科目和任务均为自由文本，适配任意专业
        CREATE TABLE IF NOT EXISTS plans (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            subject   TEXT    NOT NULL,
            task      TEXT    NOT NULL,
            plan_date TEXT    NOT NULL,              -- YYYY-MM-DD
            done      INTEGER NOT NULL DEFAULT 0     -- 0 未完成 / 1 已完成
        );

        -- 全局配置：key-value，便于后续扩展
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        -- 番茄专注记录：只追加，不提供删除/修改接口
        CREATE TABLE IF NOT EXISTS pomodoro_sessions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id      INTEGER,
            plan_task    TEXT    NOT NULL DEFAULT '',  -- 任务快照
            subject      TEXT    NOT NULL,
            session_date TEXT    NOT NULL,             -- 按结束时间的本地日期
            started_at   TEXT    NOT NULL,
            ended_at     TEXT    NOT NULL,
            duration_min INTEGER NOT NULL,
            status       TEXT    NOT NULL DEFAULT 'completed', -- completed / partial
            created_at   TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
        );

        CREATE INDEX IF NOT EXISTS idx_plans_date ON plans(plan_date);
        CREATE INDEX IF NOT EXISTS idx_sessions_date ON pomodoro_sessions(session_date);
        CREATE INDEX IF NOT EXISTS idx_sessions_plan ON pomodoro_sessions(plan_id);

        -- v0.3 复盘卡存档：同周覆盖，快照历史
        CREATE TABLE IF NOT EXISTS weekly_reviews (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            week_start TEXT NOT NULL UNIQUE,           -- 周一日期 YYYY-MM-DD
            data       TEXT NOT NULL,                  -- JSON 快照
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );

        -- v0.3 单变量实验：一次只允许一个进行中
        CREATE TABLE IF NOT EXISTS experiments (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            kind       TEXT NOT NULL,                  -- subject_first / daily_review / custom
            title      TEXT NOT NULL,
            detail     TEXT NOT NULL DEFAULT '',
            subject    TEXT NOT NULL DEFAULT '',
            week_start TEXT NOT NULL,                  -- 实验开始的周一
            status     TEXT NOT NULL DEFAULT 'active', -- active / done
            result     TEXT NOT NULL DEFAULT '',       -- JSON 判定结果
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        """
    )

    has_checkins = db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'checkins'"
    ).fetchone()

    if has_checkins is None:
        # 新库直接创建新版结构
        db.execute(
            """
            CREATE TABLE checkins (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                check_date     TEXT    NOT NULL UNIQUE,
                manual_minutes INTEGER NOT NULL DEFAULT 0,
                note           TEXT    NOT NULL DEFAULT ''
            )
            """
        )
    else:
        columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(checkins)").fetchall()
        }
        if "manual_minutes" not in columns:
            # 旧库迁移：把原来的 duration_min 视为手动补录，保留历史数据
            db.executescript(
                """
                ALTER TABLE checkins RENAME TO checkins_old;
                CREATE TABLE checkins (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    check_date     TEXT    NOT NULL UNIQUE,
                    manual_minutes INTEGER NOT NULL DEFAULT 0,
                    note           TEXT    NOT NULL DEFAULT ''
                );
                INSERT INTO checkins (id, check_date, manual_minutes, note)
                SELECT id, check_date, duration_min, note FROM checkins_old;
                DROP TABLE checkins_old;
                """
            )

    db.commit()


def init_db():
    """建表、写入默认配置，并在首次启动时生成示例数据。"""
    db = get_db()
    ensure_schema(db)

    exam_date = default_exam_date()
    defaults = {
        "exam_date": exam_date.isoformat(),
        "stage": suggest_stage(exam_date),
        "daily_target": "360",
        "subjects": json.dumps(DEFAULT_SUBJECTS, ensure_ascii=False),
        "setup_done": "0",
        "demo_seeded": "0",
        # 番茄钟默认配置
        "focus_minutes": "25",
        "short_break_minutes": "5",
        "long_break_minutes": "15",
        "long_break_every": "4",
    }
    for key, value in defaults.items():
        # 已存在的配置不会被覆盖，用户修改在重启后仍然保留
        db.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )

    # 只在第一次初始化时写入示例数据
    if get_setting(db, "demo_seeded", "0") != "1":
        seed_demo_data(db)
        set_setting(db, "demo_seeded", "1")

    db.commit()


def seed_demo_data(db):
    """生成一套相对“今天”的示例数据，保证任何时候打开看板都是活的。"""
    today = date.today()

    plan_samples = [
        (-3, "数学", "高数强化：中值定理专题", 1),
        (-2, "英语", "2019 阅读精读", 1),
        (-1, "专业课", "真题 2023 第二遍复盘", 1),
        (0, "数学", "真题二刷：级数与微分方程", 0),
        (0, "英语", "阅读 2 篇 + 长难句整理", 0),
        (0, "政治", "背诵手册：马原第 3 章", 0),
        (0, "数学", "错题回炉：中值定理", 1),
        (1, "政治", "肖八选择题一套", 0),
        (2, "数学", "模拟卷一套（限时 3 小时）", 0),
    ]
    plan_ids = {}
    for offset, subject, task, done in plan_samples:
        plan_date = (today + timedelta(days=offset)).isoformat()
        cursor = db.execute(
            "INSERT INTO plans (subject, task, plan_date, done) "
            "VALUES (?, ?, ?, ?)",
            (subject, task, plan_date, done),
        )
        plan_ids[(offset, subject, task)] = cursor.lastrowid

    # 过去 6 天：番茄专注 + 少量手动补录；今天留空，方便现场演示
    day_samples = [
        (6, 3, 60, "线下补笔记"),
        (5, 4, 45, "单词本 + 长难句"),
        (4, 5, 60, "真题复盘"),
        (3, 3, 30, "整理框架"),
        (2, 6, 60, "模拟卷复盘"),
        (1, 4, 50, "作文模板"),
    ]
    subject_cycle = ["数学", "英语", "政治", "专业课"]
    hours = [9, 10, 14, 15, 16, 19]

    for days_ago, count, manual_minutes, note in day_samples:
        day = today - timedelta(days=days_ago)

        # 当天若有一条种子计划，把第一个番茄关联上去，展示计划投入
        linked_plan = None
        for (offset, p_subject, p_task), pid in plan_ids.items():
            if offset == -days_ago:
                linked_plan = (pid, p_subject, p_task)
                break

        for index in range(count):
            if index == 0 and linked_plan:
                plan_id, subject, plan_task = linked_plan
            else:
                plan_id = None
                subject = subject_cycle[(days_ago + index) % len(subject_cycle)]
                plan_task = ""

            started = datetime.combine(day, time(hours[index % len(hours)], 0))
            ended = started + timedelta(minutes=25)
            db.execute(
                "INSERT INTO pomodoro_sessions "
                "(plan_id, plan_task, subject, session_date, started_at, "
                " ended_at, duration_min, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 25, 'completed')",
                (
                    plan_id,
                    plan_task,
                    subject,
                    day.isoformat(),
                    started.isoformat(timespec="seconds"),
                    ended.isoformat(timespec="seconds"),
                ),
            )

        db.execute(
            "INSERT INTO checkins (check_date, manual_minutes, note) "
            "VALUES (?, ?, ?)",
            (day.isoformat(), manual_minutes, note),
        )

    db.commit()


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def parse_iso_date(value):
    """把 YYYY-MM-DD 解析为 date；非法输入返回 None。"""
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except (AttributeError, ValueError):
        return None


def parse_iso_datetime(value):
    """解析前端传来的 ISO 时间；带时区时转换为服务器本地时间。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def parse_bounded_int(raw, low, high):
    """把表单值解析为闭区间内的整数；非法或越界返回 None。"""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if low <= value <= high else None


def default_exam_date(today=None):
    """默认考试日期：下一个 12 月 26 日（今天已过则顺延一年）。"""
    today = today or date.today()
    candidate = date(today.year, 12, 26)
    if candidate <= today:
        candidate = date(today.year + 1, 12, 26)
    return candidate


def suggest_stage(exam_date, today=None):
    """根据剩余天数给一个阶段默认值，用户可自行修改。"""
    today = today or date.today()
    days = (exam_date - today).days
    if days > 240:
        return "基础期"
    if days > 120:
        return "强化期"
    if days > 30:
        return "冲刺期"
    return "模考期"


def read_subjects(db):
    """读取科目列表；缺失或损坏时回退到默认科目。"""
    raw = get_setting(db, "subjects", "")
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            cleaned = [str(item).strip() for item in data if str(item).strip()]
            if cleaned:
                return cleaned
    except (TypeError, json.JSONDecodeError):
        pass
    return list(DEFAULT_SUBJECTS)


def save_subjects(db, subjects):
    """科目列表以 JSON 字符串存入 settings，便于自由扩展。"""
    set_setting(db, "subjects", json.dumps(subjects, ensure_ascii=False))


def parse_subjects(raw):
    """支持中英文逗号、顿号、分号、换行分隔，去重并限制长度。"""
    names = []
    for chunk in SUBJECT_SPLIT_RE.split(raw or ""):
        name = chunk.strip()
        if name and name not in names:
            names.append(name[:20])
    return names[:12]


def read_exam_date(db):
    """读取考试日期；非法值回退到默认日期。"""
    parsed = parse_iso_date(get_setting(db, "exam_date", ""))
    return parsed or default_exam_date()


def load_focus_config(db):
    """读取番茄钟配置，并做范围兜底。"""
    return {
        "focus_minutes": parse_bounded_int(
            get_setting(db, "focus_minutes", "25"), 1, 120
        )
        or 25,
        "short_break_minutes": parse_bounded_int(
            get_setting(db, "short_break_minutes", "5"), 1, 60
        )
        or 5,
        "long_break_minutes": parse_bounded_int(
            get_setting(db, "long_break_minutes", "15"), 1, 120
        )
        or 15,
        "long_break_every": parse_bounded_int(
            get_setting(db, "long_break_every", "4"), 1, 12
        )
        or 4,
    }


def load_profile(db):
    """把设置表整理成模板和业务逻辑都能直接使用的字典。"""
    try:
        daily_target = int(get_setting(db, "daily_target", "360"))
    except (TypeError, ValueError):
        daily_target = 360
    daily_target = max(30, min(1440, daily_target))

    stage = get_setting(db, "stage", "冲刺期")
    if stage not in STAGES:
        stage = "冲刺期"

    profile = {
        "exam_date": read_exam_date(db),
        "stage": stage,
        "daily_target": daily_target,
        "subjects": read_subjects(db),
        "setup_done": get_setting(db, "setup_done", "0") == "1",
    }
    profile.update(load_focus_config(db))
    return profile


def today_summary(db, day):
    """某天的番茄 + 手动补录汇总。"""
    session = db.execute(
        "SELECT "
        "SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_count, "
        "COALESCE(SUM(duration_min), 0) AS pomodoro_minutes "
        "FROM pomodoro_sessions WHERE session_date = ?",
        (day.isoformat(),),
    ).fetchone()
    manual_row = db.execute(
        "SELECT manual_minutes FROM checkins WHERE check_date = ?",
        (day.isoformat(),),
    ).fetchone()

    pomodoro_minutes = session["pomodoro_minutes"] or 0
    manual_minutes = manual_row["manual_minutes"] if manual_row else 0
    return {
        "completed_count": session["completed_count"] or 0,
        "pomodoro_minutes": pomodoro_minutes,
        "manual_minutes": manual_minutes,
        "total_minutes": pomodoro_minutes + manual_minutes,
    }


def calc_streak(db, today):
    """
    连续打卡天数：番茄记录或手动补录任一存在即算当天有记录。
    今天有记录从今天往前数；今天没有则从昨天往前数。
    """
    rows = db.execute(
        "SELECT session_date AS day FROM pomodoro_sessions WHERE duration_min > 0 "
        "UNION "
        "SELECT check_date AS day FROM checkins WHERE manual_minutes > 0"
    ).fetchall()
    checkin_days = {parse_iso_date(row["day"]) for row in rows}
    checkin_days.discard(None)

    cursor = today if today in checkin_days else today - timedelta(days=1)
    streak = 0
    while cursor in checkin_days:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def build_week(db, today, daily_target):
    """构造近 7 天数据：番茄分钟、手动分钟、总分钟与堆叠柱高度。"""
    start = today - timedelta(days=6)

    session_rows = db.execute(
        "SELECT session_date, COALESCE(SUM(duration_min), 0) AS minutes "
        "FROM pomodoro_sessions WHERE session_date BETWEEN ? AND ? "
        "GROUP BY session_date",
        (start.isoformat(), today.isoformat()),
    ).fetchall()
    manual_rows = db.execute(
        "SELECT check_date, manual_minutes, note FROM checkins "
        "WHERE check_date BETWEEN ? AND ?",
        (start.isoformat(), today.isoformat()),
    ).fetchall()

    pomodoro_by_date = {row["session_date"]: row["minutes"] for row in session_rows}
    manual_by_date = {
        row["check_date"]: (row["manual_minutes"], row["note"])
        for row in manual_rows
    }

    week = []
    for offset in range(6, -1, -1):
        day = today - timedelta(days=offset)
        key = day.isoformat()
        pomodoro = pomodoro_by_date.get(key, 0)
        manual, note = manual_by_date.get(key, (0, ""))
        total = pomodoro + manual
        week.append(
            {
                "date": key,
                "date_label": day.strftime("%m-%d"),
                "label": WEEKDAYS[day.weekday()],
                "pomodoro_minutes": pomodoro,
                "manual_minutes": manual,
                "minutes": total,
                "note": note,
                "is_today": day == today,
            }
        )

    # 纵轴上限至少包含每日目标，保证目标线位置稳定
    scale = max([item["minutes"] for item in week] + [daily_target, 60])
    for item in week:
        item["height"] = round(item["minutes"] * 100 / scale, 1)
        if item["minutes"] > 0:
            item["pomodoro_pct"] = round(
                item["pomodoro_minutes"] * 100 / item["minutes"], 1
            )
            item["manual_pct"] = round(100 - item["pomodoro_pct"], 1)
        else:
            item["pomodoro_pct"] = 0
            item["manual_pct"] = 0

    target_line = min(100, round(daily_target * 100 / scale, 1))
    return week, target_line


def build_subject_stats(db, configured_subjects):
    """按科目统计计划完成情况，配置科目排在前，额外科目自动追加。"""
    rows = db.execute(
        "SELECT subject, COUNT(*) AS total, COALESCE(SUM(done), 0) AS done "
        "FROM plans GROUP BY subject"
    ).fetchall()
    stats = {
        row["subject"]: {"total": row["total"], "done": row["done"]}
        for row in rows
    }

    order = list(configured_subjects)
    for name in stats:
        if name not in order:
            order.append(name)

    result = []
    for name in order:
        data = stats.get(name, {"total": 0, "done": 0})
        total = data["total"]
        done = data["done"]
        result.append(
            {
                "name": name,
                "total": total,
                "done": done,
                "pct": round(done * 100 / total) if total else 0,
            }
        )
    return result


def load_plan_focus(db):
    """每个计划累计的完成番茄数与专注分钟数。"""
    rows = db.execute(
        "SELECT plan_id, "
        "SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_count, "
        "COALESCE(SUM(duration_min), 0) AS minutes "
        "FROM pomodoro_sessions WHERE plan_id IS NOT NULL GROUP BY plan_id"
    ).fetchall()
    return {
        row["plan_id"]: {
            "count": row["completed_count"] or 0,
            "minutes": row["minutes"] or 0,
        }
        for row in rows
    }


def decorate_plan(row, today, focus_map):
    """给计划补充展示用的日期文案、逾期状态和番茄投入。"""
    plan_date = parse_iso_date(row["plan_date"]) or today
    delta = (plan_date - today).days
    done = bool(row["done"])

    if not done and delta < 0:
        label = "已逾期 " + plan_date.strftime("%m-%d")
    elif delta == 0:
        label = "今天"
    elif delta == 1:
        label = "明天"
    elif delta == -1:
        label = "昨天"
    else:
        label = plan_date.strftime("%m-%d")

    focus = focus_map.get(row["id"], {"count": 0, "minutes": 0})
    return {
        "id": row["id"],
        "subject": row["subject"],
        "task": row["task"],
        "done": done,
        "date_label": label,
        "overdue": (not done and delta < 0),
        "focus_count": focus["count"],
        "focus_minutes": focus["minutes"],
    }


def redirect_back(default_endpoint):
    """按表单 next 参数回到来源页；只允许站内路径。"""
    next_url = request.form.get("next", "").strip()
    if next_url.startswith("/") and not next_url.startswith("//"):
        return redirect(next_url)
    return redirect(url_for(default_endpoint))


# ---------------------------------------------------------------------------
# v0.2 进度预测与差距诊断引擎
#
# 设计原则：
# 1. 先算准事实（规则），再生成建议（模板文案）——数字与结论永远由规则产出；
# 2. 未来接入 LLM 时，只替换 build_weekly_card 的文案层，让 AI 只负责「说人话」；
# 3. 所有输入都来自现有四张表，不新增记录成本。
# ---------------------------------------------------------------------------
PACE_WINDOW_DAYS = 14       # 完成速度的统计窗口
PACE_WEEK_DAYS = 7          # 复盘卡「本周」窗口
PACE_MAX_ETA_DAYS = 730     # 预计完成日期的展示上限，避免异常遥远的日期

STATUS_LABELS = {
    "done": "已清零",
    "unknown": "待积累",
    "ahead": "领先",
    "ontrack": "正常",
    "behind": "落后",
    "critical": "危险",
}


def fmt_speed(value):
    """把速度格式化成紧凑小数文本（0.06 / 0.6 / 2.5 / 12）。"""
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def pace_status(margin_days, backlog):
    """由「提前 / 落后天数」映射为进度状态。"""
    if backlog <= 0:
        return "done"
    if margin_days is None:
        return "unknown"
    if margin_days >= 7:
        return "ahead"
    if margin_days >= -7:
        return "ontrack"
    if margin_days >= -30:
        return "behind"
    return "critical"


def build_pacing_subjects(db, today):
    """各科目基础统计：余量、逾期、窗口内完成速度与分钟投入。"""
    today_str = today.isoformat()
    start_str = (today - timedelta(days=PACE_WINDOW_DAYS - 1)).isoformat()

    plan_rows = db.execute(
        "SELECT subject, COUNT(*) AS total, COALESCE(SUM(done), 0) AS done, "
        "COALESCE(SUM(CASE WHEN done = 0 AND plan_date < ? THEN 1 ELSE 0 END), 0) AS overdue, "
        "COALESCE(SUM(CASE WHEN plan_date <= ? THEN 1 ELSE 0 END), 0) AS due_total, "
        "COALESCE(SUM(CASE WHEN plan_date <= ? AND done = 1 THEN 1 ELSE 0 END), 0) AS due_done "
        "FROM plans GROUP BY subject",
        (today_str, today_str, today_str),
    ).fetchall()

    window_done = {
        row["subject"]: row["cnt"]
        for row in db.execute(
            "SELECT subject, COUNT(*) AS cnt FROM plans "
            "WHERE done = 1 AND plan_date BETWEEN ? AND ? GROUP BY subject",
            (start_str, today_str),
        ).fetchall()
    }
    window_minutes = {
        row["subject"]: row["minutes"]
        for row in db.execute(
            "SELECT subject, COALESCE(SUM(duration_min), 0) AS minutes "
            "FROM pomodoro_sessions WHERE session_date BETWEEN ? AND ? "
            "GROUP BY subject",
            (start_str, today_str),
        ).fetchall()
    }
    all_time = {
        row["subject"]: row
        for row in db.execute(
            "SELECT subject, COALESCE(SUM(duration_min), 0) AS minutes, "
            "COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS completed "
            "FROM pomodoro_sessions GROUP BY subject"
        ).fetchall()
    }

    rows = []
    for row in plan_rows:
        subject = row["subject"]
        total = row["total"] or 0
        done = row["done"] or 0
        history = all_time.get(subject)
        hist_minutes = hist_completed = 0
        if history is not None:
            hist_minutes = history["minutes"] or 0
            hist_completed = history["completed"] or 0
        rows.append(
            {
                "subject": subject,
                "total": total,
                "done": done,
                "backlog": total - done,
                "overdue": row["overdue"] or 0,
                "due_total": row["due_total"] or 0,
                "due_done": row["due_done"] or 0,
                "window_done": window_done.get(subject, 0) or 0,
                "window_minutes": window_minutes.get(subject, 0) or 0,
                "avg_minutes": round(hist_minutes / hist_completed)
                if hist_completed
                else None,
            }
        )
    return rows


def build_pacing_model(db, today, exam_date, configured_subjects):
    """组装进度预测：总体结论 + 科目明细 + 差距诊断 + 投入缺口。"""
    window_days = PACE_WINDOW_DAYS
    days_left = (exam_date - today).days
    today_str = today.isoformat()
    start_str = (today - timedelta(days=window_days - 1)).isoformat()

    active_days = db.execute(
        "SELECT COUNT(DISTINCT d) AS n FROM ("
        "SELECT session_date AS d FROM pomodoro_sessions "
        "WHERE session_date BETWEEN ? AND ? "
        "UNION SELECT check_date AS d FROM checkins "
        "WHERE check_date BETWEEN ? AND ?)",
        (start_str, today_str, start_str, today_str),
    ).fetchone()["n"] or 0

    pomo_minutes = db.execute(
        "SELECT COALESCE(SUM(duration_min), 0) AS m FROM pomodoro_sessions "
        "WHERE session_date BETWEEN ? AND ?",
        (start_str, today_str),
    ).fetchone()["m"] or 0
    manual_minutes = db.execute(
        "SELECT COALESCE(SUM(manual_minutes), 0) AS m FROM checkins "
        "WHERE check_date BETWEEN ? AND ?",
        (start_str, today_str),
    ).fetchone()["m"] or 0
    daily_minutes_now = round((pomo_minutes + manual_minutes) / window_days)

    all_session = db.execute(
        "SELECT COALESCE(SUM(duration_min), 0) AS minutes, "
        "COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS completed "
        "FROM pomodoro_sessions"
    ).fetchone()
    avg_minutes_overall = (
        round(all_session["minutes"] / all_session["completed"])
        if all_session["completed"]
        else None
    )

    subjects = []
    for row in build_pacing_subjects(db, today):
        item = dict(row)
        backlog = item["backlog"]
        speed = item["window_done"] / window_days
        item["speed_tasks"] = round(speed, 3)
        item["speed_label"] = fmt_speed(speed)
        item["daily_minutes"] = round(item["window_minutes"] / window_days)
        if item["avg_minutes"] is None:
            item["avg_minutes"] = avg_minutes_overall or 25
        if backlog > 0 and days_left > 0:
            item["needed_daily"] = min(
                1440, math.ceil(backlog * item["avg_minutes"] / days_left)
            )
        else:
            item["needed_daily"] = None

        if backlog <= 0:
            item["status"] = "done"
            item["eta_days"] = None
            item["eta_date"] = None
            item["margin_days"] = None
        elif speed <= 0:
            item["status"] = "unknown"
            item["eta_days"] = None
            item["eta_date"] = None
            item["margin_days"] = None
        else:
            item["eta_days"] = min(math.ceil(backlog / speed), PACE_MAX_ETA_DAYS)
            item["eta_date"] = today + timedelta(days=item["eta_days"])
            item["margin_days"] = days_left - item["eta_days"]
            item["status"] = pace_status(item["margin_days"], backlog)
        subjects.append(item)

    order = list(configured_subjects)
    for item in subjects:
        if item["subject"] not in order:
            order.append(item["subject"])
    by_name = {item["subject"]: item for item in subjects}
    subjects = [by_name[name] for name in order if name in by_name]

    total_backlog = sum(item["backlog"] for item in subjects)
    overall_speed = sum(item["window_done"] for item in subjects) / window_days

    if total_backlog <= 0:
        overall_status = "done"
        eta_days = eta_date = margin_days = None
    elif overall_speed <= 0:
        overall_status = "unknown"
        eta_days = eta_date = margin_days = None
    else:
        eta_days = min(math.ceil(total_backlog / overall_speed), PACE_MAX_ETA_DAYS)
        eta_date = today + timedelta(days=eta_days)
        margin_days = days_left - eta_days
        overall_status = pace_status(margin_days, total_backlog)

    # 考试日前完成全部剩余计划所需的日均分钟数
    minutes_needed = sum(
        item["backlog"] * item["avg_minutes"]
        for item in subjects
        if item["backlog"] > 0
    )
    if days_left > 0 and minutes_needed > 0:
        needed_daily = min(1440, math.ceil(minutes_needed / days_left))
    else:
        needed_daily = None
    extra_minutes = (
        max(0, needed_daily - daily_minutes_now)
        if needed_daily is not None
        else None
    )

    overdue_days = round(
        db.execute(
            "SELECT COALESCE(SUM(julianday(?) - julianday(plan_date)), 0) AS d "
            "FROM plans WHERE done = 0 AND plan_date < ?",
            (today_str, today_str),
        ).fetchone()["d"] or 0
    )

    overdue_rows = [item for item in subjects if item["overdue"] > 0]
    overdue_rows.sort(key=lambda item: -item["overdue"])

    severity = {
        "critical": 4,
        "behind": 3,
        "unknown": 2,
        "ontrack": 1,
        "ahead": 0,
        "done": -1,
    }
    with_backlog = [item for item in subjects if item["backlog"] > 0]
    weakest = (
        max(
            with_backlog,
            key=lambda item: (
                severity[item["status"]],
                item["overdue"],
                item["backlog"],
            ),
        )
        if with_backlog
        else None
    )
    fastest = [
        item
        for item in subjects
        if item["backlog"] > 0 and item["margin_days"] is not None
    ]
    strongest = max(fastest, key=lambda item: item["margin_days"]) if fastest else None

    overall = {
        "backlog": total_backlog,
        "done": sum(item["done"] for item in subjects),
        "speed_tasks": round(overall_speed, 3),
        "speed_label": fmt_speed(overall_speed),
        "daily_minutes_now": daily_minutes_now,
        "avg_minutes": avg_minutes_overall or 25,
        "status": overall_status,
        "eta_days": eta_days,
        "eta_date": eta_date,
        "margin_days": margin_days,
        "needed_daily": needed_daily,
        "extra_minutes": extra_minutes,
    }

    return {
        "ready": total_backlog > 0 and overall_speed > 0,
        "window_days": window_days,
        "active_days": active_days,
        "days_left": days_left,
        "exam_date": exam_date,
        "overall": overall,
        "subjects": subjects,
        "diagnosis": {
            "overdue_total": sum(item["overdue"] for item in subjects),
            "overdue_days": overdue_days,
            "overdue_subjects": overdue_rows,
            "weakest": weakest,
            "strongest": strongest,
        },
    }


def build_week_stats(db, today):
    """复盘卡用的近 7 天汇总（与仪表盘图表口径一致）。"""
    start = (today - timedelta(days=PACE_WEEK_DAYS - 1)).isoformat()
    today_str = today.isoformat()
    pomo = db.execute(
        "SELECT COALESCE(SUM(duration_min), 0) AS minutes, COUNT(*) AS count "
        "FROM pomodoro_sessions WHERE session_date BETWEEN ? AND ?",
        (start, today_str),
    ).fetchone()
    manual = db.execute(
        "SELECT COALESCE(SUM(manual_minutes), 0) AS minutes "
        "FROM checkins WHERE check_date BETWEEN ? AND ?",
        (start, today_str),
    ).fetchone()
    plans = db.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(done), 0) AS done "
        "FROM plans WHERE plan_date BETWEEN ? AND ?",
        (start, today_str),
    ).fetchone()
    return {
        "minutes": (pomo["minutes"] or 0) + (manual["minutes"] or 0),
        "pomodoro_minutes": pomo["minutes"] or 0,
        "pomodoro_count": pomo["count"] or 0,
        "manual_minutes": manual["minutes"] or 0,
        "plan_total": plans["total"] or 0,
        "plan_done": plans["done"] or 0,
    }


def build_weekly_card(model, week_stats, daily_target, streak):
    """每周复盘卡：规则生成事实与建议；文案层可整体替换为 LLM。"""
    overall = model["overall"]
    diagnosis = model["diagnosis"]
    facts = []

    facts.append(
        "近 7 天累计学习 {minutes} 分钟（目标 {target} 分钟/天）："
        "番茄 {pomo} 分钟、手动补录 {manual} 分钟。".format(
            minutes=week_stats["minutes"],
            target=daily_target,
            pomo=week_stats["pomodoro_minutes"],
            manual=week_stats["manual_minutes"],
        )
    )
    if week_stats["plan_total"]:
        facts.append(
            "近 7 天计划完成 {done}/{total} 项。".format(
                done=week_stats["plan_done"], total=week_stats["plan_total"]
            )
        )
    facts.append("连续打卡 {} 天。".format(streak))

    if overall["status"] == "done":
        facts.append("全部计划已完成，没有剩余任务。")
    elif overall["status"] == "unknown":
        facts.append("近 14 天还没有完成过计划，暂时算不出完成速度。")
    else:
        lead = overall["margin_days"]
        facts.append(
            "按近 {window} 天的完成速度，剩余 {backlog} 个计划预计 {date} 完成，"
            "比考试日{lead_text} {days} 天。".format(
                window=model["window_days"],
                backlog=overall["backlog"],
                date=overall["eta_date"].strftime("%m 月 %d 日"),
                lead_text="提前" if lead >= 0 else "落后",
                days=abs(lead),
            )
        )

    suggestions = []
    weakest = diagnosis["weakest"]
    strongest = diagnosis["strongest"]

    if overall["status"] == "done":
        suggestions.append("剩余时间全部投入错题复盘与模拟训练。")
    elif overall["status"] == "unknown":
        suggestions.append("先完成 1~2 个计划，引擎就能给出完成速度预测。")
        if diagnosis["overdue_total"]:
            suggestions.append(
                "有 {} 个逾期任务，先从它们开始清。".format(
                    diagnosis["overdue_total"]
                )
            )
    else:
        if (
            overall["needed_daily"] is not None
            and overall["needed_daily"] > overall["daily_minutes_now"]
        ):
            suggestions.append(
                "接下来 {days} 天，建议日均学习提高到 {needed} 分钟"
                "（当前约 {now} 分钟，每天 +{extra} 分钟）。".format(
                    days=max(model["days_left"], 1),
                    needed=overall["needed_daily"],
                    now=overall["daily_minutes_now"],
                    extra=overall["extra_minutes"],
                )
            )
        if diagnosis["overdue_total"]:
            top = "、".join(
                item["subject"] for item in diagnosis["overdue_subjects"][:2]
            )
            suggestions.append(
                "先清理 {} 个逾期任务（集中在 {}）。".format(
                    diagnosis["overdue_total"], top
                )
            )
        if (
            weakest
            and weakest["status"] in ("behind", "critical")
            and strongest
            and strongest["subject"] != weakest["subject"]
        ):
            transfer = min(60, max(10, round((weakest["needed_daily"] or 0) / 2)))
            suggestions.append(
                "把 {strong} 每天约 {minutes} 分钟挪给 {weak}，先把它拉回正轨。".format(
                    strong=strongest["subject"],
                    minutes=transfer,
                    weak=weakest["subject"],
                )
            )
        if not suggestions:
            suggestions.append("节奏健康，按当前安排推进，把余力留给模考。")

    if overall["status"] == "done":
        experiment = {
            "kind": "daily_review",
            "subject": "",
            "title": "每天 15 分钟当日复盘",
            "detail": "结束学习前用 3 分钟写下：完成了什么 / 卡在哪里 / 明天第一件事。",
        }
    elif weakest:
        experiment = {
            "kind": "subject_first",
            "subject": weakest["subject"],
            "title": "把 {} 固定在每天第一个番茄".format(weakest["subject"]),
            "detail": "本周只改这一个变量，下周对比它的完成速度与逾期数是否改善。",
        }
    else:
        experiment = {
            "kind": "custom",
            "subject": "",
            "title": "每天第一个番茄给最想突破的科目",
            "detail": "固定顺序，省掉每次纠结先学什么的时间。",
        }

    return {"facts": facts, "suggestions": suggestions, "experiment": experiment}


# ---------------------------------------------------------------------------
# v0.3 单变量实验系统
#
# 设计原则：
# 1. 每周只改一个变量（产品承诺），系统强制同时只有一个进行中的实验；
# 2. 复盘卡每周自动存档，既是历史回顾，也是实验判定的「基线」；
# 3. 判定全部由规则完成：对比基线窗口与实验窗口的指标，输出有效/无效/无结论。
# ---------------------------------------------------------------------------
EXPERIMENT_KINDS = {"subject_first", "daily_review", "custom"}
EXPERIMENT_MIN_DAYS = 3   # 提前判定至少需要 3 天
EXPERIMENT_AUTO_DAYS = 7  # 满 7 天自动判定


def archive_weekly_review(db, model, week_stats, card, streak):
    """把本周复盘卡快照进 weekly_reviews（同周覆盖）。"""
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    overall = model["overall"]
    snapshot = {
        "week_start": monday.isoformat(),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "facts": card["facts"],
        "suggestions": card["suggestions"],
        "experiment": card["experiment"],
        "metrics": {
            "minutes": week_stats["minutes"],
            "plan_done": week_stats["plan_done"],
            "plan_total": week_stats["plan_total"],
            "streak": streak,
            "backlog": overall["backlog"],
            "status": overall["status"],
            "margin_days": overall["margin_days"],
            "speed_label": overall["speed_label"],
            "daily_minutes_now": overall["daily_minutes_now"],
        },
    }
    db.execute(
        "INSERT OR REPLACE INTO weekly_reviews (week_start, data) VALUES (?, ?)",
        (monday.isoformat(), json.dumps(snapshot, ensure_ascii=False)),
    )
    db.commit()


def window_metrics(db, start, end, subject=""):
    """某窗口内的关键指标；subject 非空时按科目过滤。"""
    days = max(1, (end - start).days + 1)
    start_s, end_s = start.isoformat(), end.isoformat()

    if subject:
        plan = db.execute(
            "SELECT COALESCE(SUM(done), 0) AS done, COUNT(*) AS total FROM plans "
            "WHERE subject = ? AND plan_date BETWEEN ? AND ?",
            (subject, start_s, end_s),
        ).fetchone()
        pomo = db.execute(
            "SELECT COALESCE(SUM(duration_min), 0) AS m FROM pomodoro_sessions "
            "WHERE subject = ? AND session_date BETWEEN ? AND ?",
            (subject, start_s, end_s),
        ).fetchone()
        manual = 0
        checkin_days = db.execute(
            "SELECT COUNT(DISTINCT session_date) AS n FROM pomodoro_sessions "
            "WHERE subject = ? AND session_date BETWEEN ? AND ?",
            (subject, start_s, end_s),
        ).fetchone()["n"] or 0
    else:
        plan = db.execute(
            "SELECT COALESCE(SUM(done), 0) AS done, COUNT(*) AS total FROM plans "
            "WHERE plan_date BETWEEN ? AND ?",
            (start_s, end_s),
        ).fetchone()
        pomo = db.execute(
            "SELECT COALESCE(SUM(duration_min), 0) AS m FROM pomodoro_sessions "
            "WHERE session_date BETWEEN ? AND ?",
            (start_s, end_s),
        ).fetchone()
        manual = db.execute(
            "SELECT COALESCE(SUM(manual_minutes), 0) AS m FROM checkins "
            "WHERE check_date BETWEEN ? AND ?",
            (start_s, end_s),
        ).fetchone()["m"] or 0
        checkin_days = db.execute(
            "SELECT COUNT(DISTINCT d) AS n FROM ("
            "SELECT session_date AS d FROM pomodoro_sessions WHERE session_date BETWEEN ? AND ? "
            "UNION SELECT check_date AS d FROM checkins WHERE check_date BETWEEN ? AND ?)",
            (start_s, end_s, start_s, end_s),
        ).fetchone()["n"] or 0

    return {
        "days": days,
        "speed": round((plan["done"] or 0) / days, 3),
        "plan_done": plan["done"] or 0,
        "plan_total": plan["total"] or 0,
        "minutes": round(((pomo["m"] or 0) + manual) / days),
        "checkin_days": checkin_days,
    }


def evaluate_experiment(db, exp_row, today):
    """规则判定：对比基线窗口与实验窗口的主要指标。"""
    week_start = parse_iso_date(exp_row["week_start"]) or today
    kind = exp_row["kind"]
    subject = exp_row["subject"] or ""
    window_end = today - timedelta(days=1)
    window_days = max(1, (window_end - week_start).days + 1)

    base = window_metrics(db, week_start - timedelta(days=7), week_start - timedelta(days=1), subject)
    now = window_metrics(db, week_start, window_end, subject)

    specs = {
        "subject_first": ("speed", "完成速度（个/天）", "plan_rate", "窗口计划完成率"),
        "daily_review": ("checkin_days", "打卡天数（天）", "speed", "完成速度（个/天）"),
        "custom": ("speed", "完成速度（个/天）", "minutes", "日均投入（分钟）"),
    }
    primary_key, primary_label, secondary_key, secondary_label = specs.get(kind, specs["custom"])

    def metric_value(win, key):
        if key == "plan_rate":
            return round(win["plan_done"] * 100 / win["plan_total"]) if win["plan_total"] else None
        return win[key]

    def metric_text(value, key):
        if value is None:
            return "—"
        if key == "speed":
            return fmt_speed(value)
        if key == "checkin_days":
            return "{} 天".format(value)
        if key == "minutes":
            return "{} 分钟".format(value)
        if key == "plan_rate":
            return "{}%".format(value)
        return str(value)

    primary_base = metric_value(base, primary_key)
    primary_now = metric_value(now, primary_key)

    if window_days < EXPERIMENT_MIN_DAYS:
        verdict, label = "inconclusive", "无结论"
        reason = "实验窗口不足 {} 天，数据太少，无法判定。".format(EXPERIMENT_MIN_DAYS)
    elif primary_base is None:
        verdict, label = "inconclusive", "无结论"
        reason = "基线窗口没有可用数据，无法对比。"
    elif primary_base <= 0:
        if primary_now and primary_now > 0:
            verdict, label = "effective", "有效"
            reason = "从 0 到 {}，说明这个习惯开始产生效果。".format(
                metric_text(primary_now, primary_key)
            )
        else:
            verdict, label = "inconclusive", "无结论"
            reason = "基线窗口没有完成任务，对比无意义，再观察一周。"
    else:
        change = (primary_now - primary_base) / primary_base
        pct = round(change * 100)
        if change >= 0.2:
            verdict, label = "effective", "有效"
            reason = "{} 从 {} 提升到 {}（+{}%），判定有效，建议保留这个习惯。".format(
                primary_label,
                metric_text(primary_base, primary_key),
                metric_text(primary_now, primary_key),
                pct,
            )
        elif change <= -0.1:
            verdict, label = "ineffective", "无效"
            reason = "{} 从 {} 下降到 {}（{}%），判定无效，建议换回原来的安排。".format(
                primary_label,
                metric_text(primary_base, primary_key),
                metric_text(primary_now, primary_key),
                pct,
            )
        else:
            verdict, label = "inconclusive", "无结论"
            reason = "{} 从 {} 到 {}（{}%），变化不明显，建议再观察一周。".format(
                primary_label,
                metric_text(primary_base, primary_key),
                metric_text(primary_now, primary_key),
                pct,
            )

    return {
        "verdict": verdict,
        "verdict_label": label,
        "days": window_days,
        "reason": reason,
        "primary_label": primary_label,
        "primary_base": metric_text(primary_base, primary_key),
        "primary_now": metric_text(primary_now, primary_key),
        "secondary_label": secondary_label,
        "secondary_base": metric_text(metric_value(base, secondary_key), secondary_key),
        "secondary_now": metric_text(metric_value(now, secondary_key), secondary_key),
    }


def auto_evaluate_due(db, today):
    """满 7 天的进行中实验自动判定并归档为 done。"""
    rows = db.execute("SELECT * FROM experiments WHERE status = 'active'").fetchall()
    for row in rows:
        week_start = parse_iso_date(row["week_start"])
        if week_start is None:
            continue
        if (today - week_start).days >= EXPERIMENT_AUTO_DAYS:
            result = evaluate_experiment(db, row, today)
            db.execute(
                "UPDATE experiments SET status = 'done', result = ? WHERE id = ?",
                (json.dumps(result, ensure_ascii=False), row["id"]),
            )
    db.commit()


# ---------------------------------------------------------------------------
# v0.4 LLM 文案层（可选）：AI 只负责说人话，数字永远由规则产出
#
# 设计原则：
# 1. 未配置 API Key / 调用失败 / 解析失败 → 自动降级为规则模板文案；
# 2. 每周只生成一次，结果缓存在 weekly_reviews 里，避免重复调用；
# 3. 只用标准库 urllib，不新增依赖；兼容任何 OpenAI 风格接口。
# ---------------------------------------------------------------------------
LLM_TIMEOUT_SECONDS = 20
LLM_SYSTEM_PROMPT = (
    "你是「研备」考研备考平台的周报复盘文案助手。"
    "用户提供的所有事实与数字都由规则引擎算出，绝对准确。"
    "你的任务只是把它们改写成自然、有温度、有具体感的文案。"
    "硬性规则："
    "1) 只能引用给出的数字，严禁自行计算、修改或编造任何数字；"
    "2) 只输出一个 JSON 对象，格式为 "
    "{\"review\": \"本周回顾（1-3 句）\", \"actions\": \"本周行动（2-3 句）\"}；"
    "3) 不要输出 JSON 以外的任何文字；"
    "4) 语气像了解用户备考节奏的同伴，直接、具体，不喊口号。"
)


def load_llm_config(db):
    """读取 AI 文案配置；未配置 API Key 视为禁用。"""
    api_key = (get_setting(db, "llm_api_key", "") or "").strip()
    return {
        "enabled": bool(api_key),
        "api_key": api_key,
        "base_url": (get_setting(db, "llm_base_url", "https://api.deepseek.com") or "")
        .strip()
        .rstrip("/"),
        "model": (get_setting(db, "llm_model", "deepseek-chat") or "").strip()
        or "deepseek-chat",
    }


def build_llm_prompt(model, card, week_stats, daily_target, streak):
    """把规则算好的事实序列化成 LLM 输入（数字全部来自规则）。"""
    overall = model["overall"]
    lines = [
        "事实数据（全部由规则引擎算出，直接引用即可）：",
        "- 近 7 天累计学习 {m} 分钟（每日目标 {t} 分钟），"
        "其中番茄 {p} 分钟、手动补录 {a} 分钟".format(
            m=week_stats["minutes"],
            t=daily_target,
            p=week_stats["pomodoro_minutes"],
            a=week_stats["manual_minutes"],
        ),
    ]
    if week_stats["plan_total"]:
        lines.append(
            "- 近 7 天计划完成 {done}/{total} 项".format(
                done=week_stats["plan_done"], total=week_stats["plan_total"]
            )
        )
    lines.append("- 连续打卡 {} 天".format(streak))

    if overall["status"] == "done":
        lines.append("- 预测结论：全部计划已完成，没有剩余任务。")
    elif overall["status"] == "unknown":
        lines.append("- 预测结论：近 14 天还没有完成过计划，暂时算不出完成速度。")
    else:
        lead = overall["margin_days"]
        lines.append(
            "- 预测结论：按近 {w} 天速度，剩余 {b} 个计划预计 {d} 完成，"
            "比考试日{lead}{n} 天。".format(
                w=model["window_days"],
                b=overall["backlog"],
                d=overall["eta_date"].strftime("%m 月 %d 日"),
                lead="提前" if lead >= 0 else "落后",
                n=abs(lead),
            )
        )
    if card["suggestions"]:
        lines.append("- 规则建议：")
        for suggestion in card["suggestions"]:
            lines.append("  * " + suggestion)
    weakest = model["diagnosis"]["weakest"]
    if weakest:
        lines.append(
            "- 最弱科目：{}，剩余 {} 项".format(
                weakest["subject"], weakest["backlog"]
            )
        )
    return "\n".join(lines)


def parse_llm_json(text):
    """从 LLM 输出里宽容地提取 {review, actions}；失败返回 None。"""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        try:
            start = text.index("{")
            end = text.rindex("}")
            data = json.loads(text[start : end + 1])
        except (ValueError, json.JSONDecodeError):
            return None
    if not isinstance(data, dict):
        return None
    review = str(data.get("review", "")).strip()
    actions = str(data.get("actions", "")).strip()
    if not review and not actions:
        return None
    return {"review": review[:600], "actions": actions[:600]}


def call_llm(cfg, prompt):
    """调用 OpenAI 兼容的 chat/completions；任何异常都返回 None。"""
    url = cfg["base_url"] + "/chat/completions"
    payload = json.dumps(
        {
            "model": cfg["model"],
            "messages": [
                {"role": "system", "content": LLM_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.4,
            "max_tokens": 500,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + cfg["api_key"],
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
    except Exception:
        return None
    return parse_llm_json(content)


def generate_llm_review(db, cfg, model, card, week_stats, daily_target, streak):
    """生成并缓存本周 AI 文案；失败返回 None（调用方降级为模板）。"""
    text = call_llm(cfg, build_llm_prompt(model, card, week_stats, daily_target, streak))
    if text is None:
        return None
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    row = db.execute(
        "SELECT data FROM weekly_reviews WHERE week_start = ?", (monday.isoformat(),)
    ).fetchone()
    if row is None:
        return None
    data = json.loads(row["data"])
    data["llm_text"] = {
        "review": text["review"],
        "actions": text["actions"],
        "model": cfg["model"],
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    db.execute(
        "UPDATE weekly_reviews SET data = ? WHERE week_start = ?",
        (json.dumps(data, ensure_ascii=False), monday.isoformat()),
    )
    db.commit()
    return data["llm_text"]


def load_llm_text(db):
    """读取本周缓存的 AI 文案；没有则返回 None。"""
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    row = db.execute(
        "SELECT data FROM weekly_reviews WHERE week_start = ?", (monday.isoformat(),)
    ).fetchone()
    if row is None:
        return None
    return (json.loads(row["data"]) or {}).get("llm_text")


# ---------------------------------------------------------------------------
# 全局模板变量：番茄钟配置（所有页面悬浮计时器都需要）
# ---------------------------------------------------------------------------
@app.context_processor
def inject_focus_config():
    return {"focus_config": load_focus_config(get_db())}


# ---------------------------------------------------------------------------
# 首次访问引导：完成初始设置前，只允许访问设置页
# ---------------------------------------------------------------------------
@app.before_request
def require_setup():
    if request.endpoint is None:
        return None
    if request.endpoint in {"settings", "save_settings", "static"}:
        return None
    db = get_db()
    if get_setting(db, "setup_done", "0") != "1":
        return redirect(url_for("settings"))
    return None


# ---------------------------------------------------------------------------
# 仪表盘
# ---------------------------------------------------------------------------
@app.get("/")
def index():
    db = get_db()
    profile = load_profile(db)
    today = date.today()

    exam_date = profile["exam_date"]
    days_left = (exam_date - today).days

    focus_map = load_plan_focus(db)
    today_rows = db.execute(
        "SELECT * FROM plans WHERE plan_date = ? ORDER BY done ASC, id ASC",
        (today.isoformat(),),
    ).fetchall()
    today_plans = []
    for row in today_rows:
        item = dict(row)
        focus = focus_map.get(row["id"], {"count": 0, "minutes": 0})
        item["focus_count"] = focus["count"]
        item["focus_minutes"] = focus["minutes"]
        today_plans.append(item)

    today_total = len(today_plans)
    today_done = sum(1 for item in today_plans if item["done"])

    totals = db.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(done), 0) AS done FROM plans"
    ).fetchone()
    total_plans = totals["total"]
    done_plans = totals["done"]
    completion_rate = round(done_plans * 100 / total_plans) if total_plans else 0

    summary = today_summary(db, today)
    today_checkin = db.execute(
        "SELECT * FROM checkins WHERE check_date = ?", (today.isoformat(),)
    ).fetchone()

    daily_target = profile["daily_target"]
    today_minutes = summary["total_minutes"]
    today_pct = (
        min(100, round(today_minutes * 100 / daily_target)) if daily_target else 0
    )
    streak = calc_streak(db, today)
    week, target_line = build_week(db, today, daily_target)
    week_total = sum(day["minutes"] for day in week)
    week_recent = list(reversed(week))
    pace = build_pacing_model(db, today, exam_date, profile["subjects"])

    return render_template(
        "dashboard.html",
        profile=profile,
        today_cn=today.strftime("%Y 年 %m 月 %d 日"),
        weekday_cn=WEEKDAYS[today.weekday()],
        exam_date=exam_date,
        days_left=days_left,
        today_plans=today_plans,
        today_total=today_total,
        today_done=today_done,
        total_plans=total_plans,
        done_plans=done_plans,
        completion_rate=completion_rate,
        today_checkin=today_checkin,
        today_minutes=today_minutes,
        today_pomodoro_minutes=summary["pomodoro_minutes"],
        today_pomodoro_count=summary["completed_count"],
        today_manual=summary["manual_minutes"],
        has_today_record=today_minutes > 0,
        today_pct=today_pct,
        daily_target=daily_target,
        streak=streak,
        week=week,
        week_recent=week_recent,
        target_line=target_line,
        week_total=week_total,
        week_avg=round(week_total / 7),
        subject_stats=build_subject_stats(db, profile["subjects"]),
        pace=pace,
        status_labels=STATUS_LABELS,
    )


@app.post("/checkin")
def save_checkin():
    """手动补录：同一天重复提交时更新当天的手动分钟数。"""
    today_str = date.today().isoformat()
    raw_minutes = request.form.get("manual_minutes", "").strip()
    note = request.form.get("note", "").strip()

    try:
        minutes = int(raw_minutes)
    except ValueError:
        flash("手动补录时长必须是整数分钟。", "error")
        return redirect(url_for("index"))

    if not 0 <= minutes <= 1440:
        flash("手动补录需在 0 到 1440 分钟之间。", "error")
        return redirect(url_for("index"))

    db = get_db()
    existing = db.execute(
        "SELECT id FROM checkins WHERE check_date = ?", (today_str,)
    ).fetchone()

    if existing is not None:
        db.execute(
            "UPDATE checkins SET manual_minutes = ?, note = ? WHERE id = ?",
            (minutes, note, existing["id"]),
        )
        message = "今日手动补录已更新。"
    else:
        db.execute(
            "INSERT INTO checkins (check_date, manual_minutes, note) "
            "VALUES (?, ?, ?)",
            (today_str, minutes, note),
        )
        message = "今日手动补录已保存。"

    db.commit()
    flash(message, "success")
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# 番茄钟 API（只追加记录，不提供删除/编辑）
# ---------------------------------------------------------------------------
@app.post("/api/pomodoro/sessions")
def create_pomodoro_session():
    payload = request.get_json(silent=True) or {}

    duration = parse_bounded_int(payload.get("duration_min"), 1, 240)
    if duration is None:
        return jsonify({"ok": False, "error": "学习时长不合法。"}), 400

    status = str(payload.get("status", "completed")).strip()
    if status not in {"completed", "partial"}:
        return jsonify({"ok": False, "error": "记录状态不合法。"}), 400

    ended_at = parse_iso_datetime(payload.get("ended_at")) or datetime.now()
    started_at = parse_iso_datetime(payload.get("started_at")) or (
        ended_at - timedelta(minutes=duration)
    )
    session_date = ended_at.date().isoformat()

    subject = str(payload.get("subject", "")).strip()[:20] or "未分类"
    plan_task = str(payload.get("plan_task", "")).strip()[:200]

    plan_id = payload.get("plan_id")
    if plan_id in ("", None, 0, "0"):
        plan_id = None
    else:
        try:
            plan_id = int(plan_id)
        except (TypeError, ValueError):
            plan_id = None

    db = get_db()
    if plan_id is not None:
        plan = db.execute(
            "SELECT id, subject, task FROM plans WHERE id = ?", (plan_id,)
        ).fetchone()
        if plan is not None:
            # 用数据库中的计划信息做快照，避免前端篡改展示内容
            subject = plan["subject"]
            plan_task = plan["task"]
        else:
            # 计划可能已被删除：保留前端传来的快照，但不保留失效外键
            plan_id = None

    db.execute(
        "INSERT INTO pomodoro_sessions "
        "(plan_id, plan_task, subject, session_date, started_at, ended_at, "
        " duration_min, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            plan_id,
            plan_task,
            subject,
            session_date,
            started_at.isoformat(timespec="seconds"),
            ended_at.isoformat(timespec="seconds"),
            duration,
            status,
        ),
    )
    db.commit()

    summary = today_summary(db, date.today())
    summary["streak"] = calc_streak(db, date.today())
    return jsonify(
        {
            "ok": True,
            "session_date": session_date,
            "summary": summary,
        }
    )


# ---------------------------------------------------------------------------
# 学习计划
# ---------------------------------------------------------------------------
@app.get("/plans")
def plans():
    db = get_db()
    profile = load_profile(db)
    today = date.today()
    focus_map = load_plan_focus(db)

    rows = db.execute(
        "SELECT * FROM plans ORDER BY done ASC, plan_date ASC, id ASC"
    ).fetchall()
    pending = [
        decorate_plan(row, today, focus_map) for row in rows if not row["done"]
    ]
    finished = [
        decorate_plan(row, today, focus_map) for row in rows if row["done"]
    ]

    return render_template(
        "plans.html",
        pending=pending,
        finished=finished,
        subjects=profile["subjects"],
        today=today.isoformat(),
        total=len(rows),
    )


@app.post("/plans/add")
def add_plan():
    subject = request.form.get("subject", "").strip()
    task = request.form.get("task", "").strip()
    plan_date = parse_iso_date(request.form.get("plan_date", ""))

    if not subject or not task:
        flash("科目和任务内容不能为空。", "error")
        return redirect(url_for("plans"))
    if plan_date is None:
        flash("计划日期格式不正确。", "error")
        return redirect(url_for("plans"))
    if len(subject) > 20 or len(task) > 200:
        flash("科目最多 20 字，任务最多 200 字。", "error")
        return redirect(url_for("plans"))

    db = get_db()
    # 新科目自动加入设置，科目进度卡会同步出现
    subjects = read_subjects(db)
    if subject not in subjects:
        subjects.append(subject)
        save_subjects(db, subjects)

    db.execute(
        "INSERT INTO plans (subject, task, plan_date, done) "
        "VALUES (?, ?, ?, 0)",
        (subject, task, plan_date.isoformat()),
    )
    db.commit()
    flash("学习计划已添加。", "success")
    return redirect(url_for("plans"))


@app.post("/plans/<int:plan_id>/toggle")
def toggle_plan(plan_id):
    db = get_db()
    cursor = db.execute(
        "UPDATE plans SET done = 1 - done WHERE id = ?", (plan_id,)
    )
    db.commit()
    if cursor.rowcount == 0:
        flash("该计划不存在。", "error")
    return redirect_back("plans")


@app.post("/plans/<int:plan_id>/delete")
def delete_plan(plan_id):
    db = get_db()
    cursor = db.execute("DELETE FROM plans WHERE id = ?", (plan_id,))
    db.commit()
    if cursor.rowcount == 0:
        flash("该计划不存在。", "error")
    else:
        flash("学习计划已删除。", "success")
    return redirect(url_for("plans"))


# ---------------------------------------------------------------------------
# 专注历史（基础版：按月份查看；年/月/日下钻留到第二轮）
# ---------------------------------------------------------------------------
@app.get("/focus")
def focus_history():
    db = get_db()
    today = date.today()
    month_raw = request.args.get("month", "").strip()

    try:
        month_start = datetime.strptime(month_raw, "%Y-%m").date().replace(day=1)
    except ValueError:
        month_start = today.replace(day=1)

    next_month = (month_start + timedelta(days=32)).replace(day=1)
    start_str = month_start.isoformat()
    end_str = next_month.isoformat()

    sessions = db.execute(
        "SELECT * FROM pomodoro_sessions "
        "WHERE session_date >= ? AND session_date < ? "
        "ORDER BY started_at DESC",
        (start_str, end_str),
    ).fetchall()
    checkins = db.execute(
        "SELECT * FROM checkins WHERE check_date >= ? AND check_date < ?",
        (start_str, end_str),
    ).fetchall()

    days = {}
    for row in sessions:
        key = row["session_date"]
        day = days.setdefault(
            key,
            {"date": key, "sessions": [], "manual_minutes": 0, "note": ""},
        )
        start_dt = parse_iso_datetime(row["started_at"])
        end_dt = parse_iso_datetime(row["ended_at"])
        time_range = (
            f"{start_dt.strftime('%H:%M')} – {end_dt.strftime('%H:%M')}"
            if start_dt and end_dt
            else "—"
        )
        day["sessions"].append(
            {
                "time_range": time_range,
                "subject": row["subject"],
                "plan_task": row["plan_task"],
                "duration_min": row["duration_min"],
                "status": row["status"],
            }
        )

    for row in checkins:
        key = row["check_date"]
        day = days.setdefault(
            key,
            {"date": key, "sessions": [], "manual_minutes": 0, "note": ""},
        )
        day["manual_minutes"] = row["manual_minutes"]
        day["note"] = row["note"]

    day_list = []
    for key in sorted(days, reverse=True):
        item = days[key]
        parsed = parse_iso_date(key)
        item["date_label"] = parsed.strftime("%m 月 %d 日") if parsed else key
        item["weekday"] = WEEKDAYS[parsed.weekday()] if parsed else ""
        item["pomodoro_minutes"] = sum(
            session["duration_min"] for session in item["sessions"]
        )
        item["pomodoro_count"] = sum(
            1 for session in item["sessions"] if session["status"] == "completed"
        )
        item["total_minutes"] = item["pomodoro_minutes"] + item["manual_minutes"]
        day_list.append(item)

    completed_count = sum(1 for row in sessions if row["status"] == "completed")
    focus_minutes = sum(row["duration_min"] for row in sessions)
    manual_minutes = sum(row["manual_minutes"] for row in checkins)

    return render_template(
        "focus_history.html",
        day_list=day_list,
        month_value=month_start.strftime("%Y-%m"),
        month_label=month_start.strftime("%Y 年 %m 月"),
        prev_month=(month_start - timedelta(days=1)).strftime("%Y-%m"),
        next_month=next_month.strftime("%Y-%m"),
        completed_count=completed_count,
        focus_minutes=focus_minutes,
        manual_minutes=manual_minutes,
        total_minutes=focus_minutes + manual_minutes,
        active_days=sum(1 for item in day_list if item["total_minutes"] > 0),
        today=today.isoformat(),
    )


# ---------------------------------------------------------------------------
# 进度诊断（v0.2：预测引擎 + 差距诊断 + 每周复盘卡）
# ---------------------------------------------------------------------------
@app.get("/pace")
def pace():
    db = get_db()
    profile = load_profile(db)
    today = date.today()

    model = build_pacing_model(db, today, profile["exam_date"], profile["subjects"])
    week_stats = build_week_stats(db, today)
    streak = calc_streak(db, today)
    card = build_weekly_card(model, week_stats, profile["daily_target"], streak)

    # v0.3：存档本周复盘卡，并把到期的实验自动判定
    archive_weekly_review(db, model, week_stats, card, streak)
    auto_evaluate_due(db, today)

    active_rows = db.execute(
        "SELECT * FROM experiments WHERE status = 'active' ORDER BY id DESC"
    ).fetchall()
    active_experiments = []
    for row in active_rows:
        item = dict(row)
        week_start = parse_iso_date(row["week_start"]) or today
        item["elapsed_days"] = (today - week_start).days
        active_experiments.append(item)
    llm_cfg = load_llm_config(db)
    llm_text = load_llm_text(db)

    return render_template(
        "pace.html",
        profile=profile,
        model=model,
        week_stats=week_stats,
        card=card,
        status_labels=STATUS_LABELS,
        active_experiments=active_experiments,
        llm_cfg=llm_cfg,
        llm_text=llm_text,
    )


# ---------------------------------------------------------------------------
# AI 文案生成（v0.4）
# ---------------------------------------------------------------------------
@app.post("/pace/llm-generate")
def generate_llm():
    db = get_db()
    profile = load_profile(db)
    cfg = load_llm_config(db)
    if not cfg["enabled"]:
        flash("请先在「设置」里填写 AI 文案的 API Key。", "error")
        return redirect(url_for("pace"))

    today = date.today()
    model = build_pacing_model(db, today, profile["exam_date"], profile["subjects"])
    week_stats = build_week_stats(db, today)
    streak = calc_streak(db, today)
    card = build_weekly_card(model, week_stats, profile["daily_target"], streak)
    archive_weekly_review(db, model, week_stats, card, streak)
    text = generate_llm_review(
        db, cfg, model, card, week_stats, profile["daily_target"], streak
    )
    if text is None:
        flash("AI 生成失败（网络或接口问题），已保留规则模板文案。", "error")
    else:
        flash("AI 文案已生成：数字仍由规则计算，AI 只负责说人话。", "success")
    return redirect(url_for("pace"))


# ---------------------------------------------------------------------------
# 单变量实验（v0.3）
# ---------------------------------------------------------------------------
@app.get("/experiments")
def experiments():
    db = get_db()
    today = date.today()
    auto_evaluate_due(db, today)

    rows = db.execute("SELECT * FROM experiments ORDER BY id DESC").fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["result_data"] = json.loads(row["result"]) if row["result"] else None
        week_start = parse_iso_date(row["week_start"]) or today
        item["elapsed_days"] = (today - week_start).days
        items.append(item)

    review_rows = db.execute(
        "SELECT * FROM weekly_reviews ORDER BY week_start DESC LIMIT 8"
    ).fetchall()
    reviews = []
    for row in review_rows:
        data = json.loads(row["data"])
        reviews.append({"week_start": row["week_start"], "metrics": data.get("metrics", {})})

    return render_template(
        "experiments.html",
        active=[item for item in items if item["status"] == "active"],
        done=[item for item in items if item["status"] == "done"],
        reviews=reviews,
        status_labels=STATUS_LABELS,
    )


@app.post("/experiments/start")
def start_experiment():
    db = get_db()
    kind = request.form.get("kind", "").strip()
    title = request.form.get("title", "").strip()
    detail = request.form.get("detail", "").strip()
    subject = request.form.get("subject", "").strip()

    if kind not in EXPERIMENT_KINDS:
        flash("实验类型不正确。", "error")
        return redirect(url_for("pace"))
    if not title:
        flash("实验内容不能为空。", "error")
        return redirect(url_for("pace"))

    title = title[:100]
    detail = detail[:300]
    subject = subject[:20]

    active = db.execute(
        "SELECT id FROM experiments WHERE status = 'active'"
    ).fetchone()
    if active is not None:
        flash("一次只改一个变量：已有进行中的实验，先完成它再开始下一个。", "error")
        return redirect(url_for("pace"))

    today = date.today()
    monday = today - timedelta(days=today.weekday())
    db.execute(
        "INSERT INTO experiments (kind, title, detail, subject, week_start, status) "
        "VALUES (?, ?, ?, ?, ?, 'active')",
        (kind, title, detail, subject, monday.isoformat()),
    )
    db.commit()
    flash("实验已开始：{}。坚持 {} 天后系统会自动判定。".format(title, EXPERIMENT_AUTO_DAYS), "success")
    return redirect(url_for("pace"))


@app.post("/experiments/<int:exp_id>/finish")
def finish_experiment(exp_id):
    db = get_db()
    row = db.execute(
        "SELECT * FROM experiments WHERE id = ? AND status = 'active'", (exp_id,)
    ).fetchone()
    if row is None:
        flash("该实验不存在或已结束。", "error")
        return redirect(url_for("experiments"))

    today = date.today()
    week_start = parse_iso_date(row["week_start"]) or today
    if (today - week_start).days < EXPERIMENT_MIN_DAYS:
        flash("实验至少进行 {} 天才能判定，再坚持一下。".format(EXPERIMENT_MIN_DAYS), "error")
        return redirect(url_for("experiments"))

    result = evaluate_experiment(db, row, today)
    db.execute(
        "UPDATE experiments SET status = 'done', result = ? WHERE id = ?",
        (json.dumps(result, ensure_ascii=False), exp_id),
    )
    db.commit()
    flash("实验判定完成：{}。".format(result["verdict_label"]), "success")
    return redirect(url_for("experiments"))


# ---------------------------------------------------------------------------
# 设置 / 首次引导
# ---------------------------------------------------------------------------
@app.get("/settings")
def settings():
    db = get_db()
    profile = load_profile(db)
    counts = db.execute(
        "SELECT "
        "(SELECT COUNT(*) FROM plans) AS plans, "
        "(SELECT COUNT(*) FROM checkins) AS checkins, "
        "(SELECT COUNT(*) FROM pomodoro_sessions) AS sessions"
    ).fetchone()

    return render_template(
        "settings.html",
        profile=profile,
        stages=STAGES,
        subjects_text="，".join(profile["subjects"]),
        plan_count=counts["plans"],
        checkin_count=counts["checkins"],
        session_count=counts["sessions"],
        llm_cfg=load_llm_config(db),
    )


@app.post("/settings")
def save_settings():
    exam_date = parse_iso_date(request.form.get("exam_date", ""))
    stage = request.form.get("stage", "").strip()
    raw_target = request.form.get("daily_target", "").strip()
    subjects = parse_subjects(request.form.get("subjects", ""))

    focus_minutes = parse_bounded_int(
        request.form.get("focus_minutes"), 1, 120
    )
    short_break = parse_bounded_int(
        request.form.get("short_break_minutes"), 1, 60
    )
    long_break = parse_bounded_int(
        request.form.get("long_break_minutes"), 1, 120
    )
    long_every = parse_bounded_int(
        request.form.get("long_break_every"), 1, 12
    )
    llm_api_key = request.form.get("llm_api_key", "").strip()
    llm_base_url = request.form.get("llm_base_url", "").strip()
    llm_model = request.form.get("llm_model", "").strip()

    if exam_date is None:
        flash("考试日期格式不正确，请重新选择。", "error")
        return redirect(url_for("settings"))
    if stage not in STAGES:
        stage = "冲刺期"
    try:
        daily_target = int(raw_target)
    except ValueError:
        daily_target = 0
    if not 30 <= daily_target <= 1440:
        flash("每日目标建议在 30 到 1440 分钟之间。", "error")
        return redirect(url_for("settings"))
    if not subjects:
        flash("至少填写一个科目。", "error")
        return redirect(url_for("settings"))
    if None in (focus_minutes, short_break, long_break, long_every):
        flash("番茄钟时长设置不正确，请检查后再保存。", "error")
        return redirect(url_for("settings"))

    db = get_db()
    first_time = get_setting(db, "setup_done", "0") != "1"
    set_setting(db, "exam_date", exam_date.isoformat())
    set_setting(db, "stage", stage)
    set_setting(db, "daily_target", daily_target)
    save_subjects(db, subjects)
    set_setting(db, "focus_minutes", focus_minutes)
    set_setting(db, "short_break_minutes", short_break)
    set_setting(db, "long_break_minutes", long_break)
    set_setting(db, "long_break_every", long_every)
    set_setting(db, "llm_api_key", llm_api_key[:200])
    set_setting(db, "llm_base_url", llm_base_url[:200] or "https://api.deepseek.com")
    set_setting(db, "llm_model", llm_model[:100] or "deepseek-chat")
    set_setting(db, "setup_done", "1")
    db.commit()

    flash(
        "设置已保存，开始今天的备考吧！" if first_time else "设置已更新。",
        "success",
    )
    return redirect(url_for("index"))


@app.post("/demo/reset")
def reset_demo():
    """清空计划、补录与番茄记录，重新生成示例数据（保留当前设置）。"""
    db = get_db()
    db.execute("DELETE FROM pomodoro_sessions")
    db.execute("DELETE FROM plans")
    db.execute("DELETE FROM checkins")
    seed_demo_data(db)
    flash("示例数据已重置（仅演示用）。", "success")
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------
with app.app_context():
    init_db()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)

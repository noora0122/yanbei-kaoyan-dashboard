"""
v0.2 进度诊断引擎验证脚本（使用独立临时数据库，不污染 kaoyan.db）

运行：
    py verify_pace.py

验证内容：
1. 首次访问强制跳转设置页；保存设置后进入仪表盘
2. 总体预测：剩余计划、完成速度、预计完成日、领先/落后天数、状态
3. 科目级预测：各科剩余/速度/预计完成/状态
4. 差距诊断：逾期统计、最弱/最稳科目
5. 复盘卡：事实、建议、单变量实验
6. 页面渲染：仪表盘预览条 + /pace 页面关键内容
7. 边界场景：全部完成（done）、无完成记录（unknown）
8. v0.3 单变量实验：判定规则（有效/无效/无结论）、自动判定、单实验约束、复盘卡存档
9. v0.4 LLM 文案层：配置启停、提示词构造、宽容 JSON 解析、缓存、失败降级
"""
import os
import json
import tempfile
from datetime import date, timedelta

# 必须在 import app 之前设置，让测试使用临时数据库
TEST_DB = os.path.join(tempfile.gettempdir(), "yanbei_pace_test.db")
for suffix in ("", "-wal", "-shm"):
    try:
        os.remove(TEST_DB + suffix)
    except FileNotFoundError:
        pass
os.environ["YANBEI_DB"] = TEST_DB

import app as yanbei  # noqa: E402

PASSED = 0
FAILED = 0


def check(name, condition, detail=""):
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name} {detail}")


def main():
    today = date.today()
    exam_date = today + timedelta(days=1)  # 保持 days_left = 1，与示例数据相对
    yanbei.app.config["TESTING"] = True
    client = yanbei.app.test_client()

    print("== 1. 首次引导与设置 ==")
    resp = client.get("/")
    check("未设置时访问 / 跳转到 /settings", resp.status_code == 302 and "/settings" in resp.headers["Location"], f"got {resp.status_code} {resp.headers.get('Location')}")

    resp = client.post(
        "/settings",
        data={
            "exam_date": exam_date.isoformat(),
            "stage": "冲刺期",
            "daily_target": "360",
            "subjects": "数学，英语，政治，专业课",
            "focus_minutes": "25",
            "short_break_minutes": "5",
            "long_break_minutes": "15",
            "long_break_every": "4",
        },
    )
    check("保存设置后跳转", resp.status_code == 302, f"got {resp.status_code}")

    print("== 2. 引擎计算（总体）==")
    with yanbei.app.app_context():
        db = yanbei.get_db()
        profile = yanbei.load_profile(db)
        model = yanbei.build_pacing_model(db, today, profile["exam_date"], profile["subjects"])
        overall = model["overall"]

        print("    总体模型：", {
            k: (v.strftime("%Y-%m-%d") if hasattr(v, "strftime") else v)
            for k, v in overall.items()
        })
        check("剩余计划数 = 5", overall["backlog"] == 5, f"got {overall['backlog']}")
        check("完成速度 4/14 ≈ 0.29 个/天", overall["speed_label"] == "0.29", f"got {overall['speed_label']}")
        check("预计完成日 = 今天 + 18 天", overall["eta_days"] == 18, f"got {overall['eta_days']}")
        check("预计完成日 = 2027-01-12（相对今天）", overall["eta_date"] == today + timedelta(days=18), f"got {overall['eta_date']}")
        check("落后 17 天", overall["margin_days"] == -17, f"got {overall['margin_days']}")
        check("总体状态 = behind（落后）", overall["status"] == "behind", f"got {overall['status']}")
        check("当前日均 66 分钟", overall["daily_minutes_now"] == 66, f"got {overall['daily_minutes_now']}")
        check("考前完成需日均 125 分钟", overall["needed_daily"] == 125, f"got {overall['needed_daily']}")
        check("每天缺口 +59 分钟", overall["extra_minutes"] == 59, f"got {overall['extra_minutes']}")

        print("== 3. 科目级预测 ==")
        subjects = {s["subject"]: s for s in model["subjects"]}
        print("    ", [(s["subject"], s["backlog"], s["status"], s["margin_days"]) for s in model["subjects"]])
        math_row = subjects["数学"]
        check("数学：剩余 2、落后 13 天", math_row["backlog"] == 2 and math_row["margin_days"] == -13, f"got {math_row['backlog']}, {math_row['margin_days']}")
        check("数学：状态 behind", math_row["status"] == "behind", f"got {math_row['status']}")
        eng_row = subjects["英语"]
        check("英语：剩余 1、落后 13 天", eng_row["backlog"] == 1 and eng_row["margin_days"] == -13, f"got {eng_row['backlog']}, {eng_row['margin_days']}")
        pol_row = subjects["政治"]
        check("政治：无完成速度 → unknown", pol_row["backlog"] == 2 and pol_row["status"] == "unknown", f"got {pol_row['backlog']}, {pol_row['status']}")
        pro_row = subjects["专业课"]
        check("专业课：剩余 0 → done", pro_row["backlog"] == 0 and pro_row["status"] == "done", f"got {pro_row['backlog']}, {pro_row['status']}")

        print("== 4. 差距诊断 ==")
        diag = model["diagnosis"]
        print("    ", {k: v for k, v in diag.items() if k not in ("weakest", "strongest")})
        check("无逾期任务", diag["overdue_total"] == 0 and diag["overdue_days"] == 0, f"got {diag['overdue_total']}, {diag['overdue_days']}")
        check("最弱科目 = 数学", diag["weakest"] is not None and diag["weakest"]["subject"] == "数学", f"got {diag['weakest'] and diag['weakest']['subject']}")
        check("最稳科目 = 数学（有速度数据的科目中）", diag["strongest"] is not None and diag["strongest"]["subject"] == "数学", f"got {diag['strongest'] and diag['strongest']['subject']}")

        print("== 5. 复盘卡 ==")
        week_stats = yanbei.build_week_stats(db, today)
        card = yanbei.build_weekly_card(model, week_stats, 360, yanbei.calc_streak(db, today))
        print("    事实：")
        for f in card["facts"]:
            print("      -", f)
        print("    建议：")
        for s in card["suggestions"]:
            print("      -", s)
        print("    实验：", card["experiment"]["title"])
        check("事实含近 7 天 930 分钟", any("930" in f for f in card["facts"]), "930 not in facts")
        check("事实含计划完成 4/7", any("4/7" in f for f in card["facts"]), "4/7 not in facts")
        check("事实含连续打卡 6 天", any("连续打卡 6 天" in f for f in card["facts"]), "streak not in facts")
        check("事实含落后 17 天", any("落后 17 天" in f for f in card["facts"]), "17 not in facts")
        check("建议含日均提高到 125 分钟", any("125 分钟" in s for s in card["suggestions"]), "125 not in suggestions")
        check("建议含每天 +59 分钟", any("+59 分钟" in s for s in card["suggestions"]), "+59 not in suggestions")
        check("实验标题含数学", "数学" in card["experiment"]["title"], f"got {card['experiment']['title']}")

    print("== 6. 页面渲染 ==")
    resp = client.get("/")
    html = resp.get_data(as_text=True)
    check("仪表盘状态码 200", resp.status_code == 200, f"got {resp.status_code}")
    check("仪表盘含进度预览条", "pace-strip" in html, "pace-strip not in dashboard")
    check("仪表盘预览含「落后 17 天」", "落后 17 天" in html, "17 not in dashboard strip")
    check("仪表盘预览含导航「进度诊断」", "进度诊断" in html, "nav missing")

    resp = client.get("/pace")
    html = resp.get_data(as_text=True)
    check("/pace 状态码 200", resp.status_code == 200, f"got {resp.status_code}")
    for marker in ["进度诊断", "科目进度预测", "差距诊断", "本周复盘卡", "本周只改一个变量", "落后 17 天", "预计", "125", "+59"]:
        check(f"/pace 包含「{marker}」", marker in html, f"'{marker}' missing")

    print("== 7. 边界场景 ==")
    with yanbei.app.app_context():
        db = yanbei.get_db()
        subjects = ["数学", "英语", "政治", "专业课"]

        # 场景 A：全部计划完成
        db.execute("UPDATE plans SET done = 1")
        db.commit()
        model_a = yanbei.build_pacing_model(db, today, exam_date, subjects)
        check("全部完成 → 状态 done", model_a["overall"]["status"] == "done", f"got {model_a['overall']['status']}")
        resp = client.get("/pace")
        check("done 状态页面渲染", resp.status_code == 200 and "全部计划已完成" in resp.get_data(as_text=True))

        # 场景 B：计划未完成 + 无任何番茄记录（冷启动）
        db.execute("UPDATE plans SET done = 0")
        db.execute("DELETE FROM pomodoro_sessions")
        db.commit()
        model_b = yanbei.build_pacing_model(db, today, exam_date, subjects)
        check("冷启动 → 状态 unknown", model_b["overall"]["status"] == "unknown", f"got {model_b['overall']['status']}")
        resp = client.get("/pace")
        check("unknown 状态页面渲染", resp.status_code == 200 and "还没有足够的完成记录" in resp.get_data(as_text=True))

    print("== 8. v0.3 单变量实验系统 ==")
    today_monday = date(2026, 12, 28)  # 固定周一，便于构造基线/实验窗口

    def add_plan(subject, plan_date, done):
        db.execute(
            "INSERT INTO plans (subject, task, plan_date, done) VALUES (?, ?, ?, ?)",
            (subject, "任务-" + plan_date.isoformat(), plan_date.isoformat(), 1 if done else 0),
        )

    def add_session(subject, day):
        db.execute(
            "INSERT INTO pomodoro_sessions (plan_id, plan_task, subject, session_date, "
            "started_at, ended_at, duration_min, status) "
            "VALUES (NULL, '', ?, ?, ?, ?, 25, 'completed')",
            (subject, day.isoformat(), day.isoformat() + "T09:00:00", day.isoformat() + "T09:25:00"),
        )

    with yanbei.app.app_context():
        db = yanbei.get_db()
        db.execute("DELETE FROM pomodoro_sessions")
        db.execute("DELETE FROM plans")
        db.execute("DELETE FROM checkins")
        db.execute("DELETE FROM experiments")
        db.execute("DELETE FROM weekly_reviews")
        db.commit()

        # 受控数据：基线窗口 12-14..12-20，实验窗口 12-21..12-27
        for d in (date(2026, 12, 14), date(2026, 12, 16)):
            add_plan("数学", d, True)
        for d in (date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23), date(2026, 12, 24)):
            add_plan("数学", d, True)
        for d in (date(2026, 12, 15), date(2026, 12, 18)):
            add_plan("英语", d, True)
        add_plan("英语", date(2026, 12, 25), True)
        for d in (date(2026, 12, 15), date(2026, 12, 17)):
            add_session("政治", d)
        for d in (date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23),
                  date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26)):
            add_session("政治", d)
        db.commit()

        # 实验 A：数学第一个番茄 → 速度 2/7=0.286 → 4/7=0.571（+100%）→ 有效
        db.execute(
            "INSERT INTO experiments (kind, title, detail, subject, week_start, status) "
            "VALUES ('subject_first', '把 数学 固定在每天第一个番茄', '', '数学', ?, 'active')",
            (date(2026, 12, 21).isoformat(),),
        )
        db.commit()
        row = db.execute("SELECT * FROM experiments WHERE status = 'active'").fetchone()
        result = yanbei.evaluate_experiment(db, row, today_monday)
        print("    实验A（数学 +100%）:", result["verdict"], "|", result["reason"])
        check("实验A（速度 +100%）→ 有效", result["verdict"] == "effective", f"got {result['verdict']}")

        # 实验 B：英语 → 速度 0.286 → 1/7=0.143（-50%）→ 无效
        db.execute("DELETE FROM experiments")
        db.execute(
            "INSERT INTO experiments (kind, title, detail, subject, week_start, status) "
            "VALUES ('subject_first', '英语实验', '', '英语', ?, 'active')",
            (date(2026, 12, 21).isoformat(),),
        )
        db.commit()
        row = db.execute("SELECT * FROM experiments WHERE status = 'active'").fetchone()
        result = yanbei.evaluate_experiment(db, row, today_monday)
        print("    实验B（英语 -50%）:", result["verdict"], "|", result["reason"])
        check("实验B（速度 -50%）→ 无效", result["verdict"] == "ineffective", f"got {result['verdict']}")

        # 实验 C：daily_review（总体打卡 2 天 → 6 天，+200%）→ 有效
        db.execute("DELETE FROM experiments")
        db.execute(
            "INSERT INTO experiments (kind, title, detail, subject, week_start, status) "
            "VALUES ('daily_review', '每天 15 分钟当日复盘', '', '', ?, 'active')",
            (date(2026, 12, 21).isoformat(),),
        )
        db.commit()
        row = db.execute("SELECT * FROM experiments WHERE status = 'active'").fetchone()
        result = yanbei.evaluate_experiment(db, row, today_monday)
        print("    实验C（打卡 2→6 天）:", result["verdict"], "|", result["reason"])
        check("实验C（打卡 2→6 天）→ 有效", result["verdict"] == "effective", f"got {result['verdict']}")

        # 自动判定：开始于 8 天前 → 满 7 天自动 done
        db.execute("DELETE FROM experiments")
        db.execute(
            "INSERT INTO experiments (kind, title, detail, subject, week_start, status) "
            "VALUES ('custom', '自定义实验', '', '', ?, 'active')",
            ((date.today() - timedelta(days=8)).isoformat(),),
        )
        db.commit()
        yanbei.auto_evaluate_due(db, date.today())
        row = db.execute("SELECT status, result FROM experiments WHERE title = '自定义实验'").fetchone()
        check("满 7 天自动判定为 done", row is not None and row["status"] == "done", f"got {row and row['status']}")
        check("自动判定写入了结果", row is not None and bool(row["result"]), "result empty")
        db.execute("DELETE FROM experiments")
        db.commit()

        # 归档：同一周两次只保留一条
        model = yanbei.build_pacing_model(db, date.today(), exam_date, ["数学", "英语", "政治", "专业课"])
        week_stats = yanbei.build_week_stats(db, date.today())
        streak = yanbei.calc_streak(db, date.today())
        card = yanbei.build_weekly_card(model, week_stats, 360, streak)
        yanbei.archive_weekly_review(db, model, week_stats, card, streak)
        yanbei.archive_weekly_review(db, model, week_stats, card, streak)
        count = db.execute("SELECT COUNT(*) AS n FROM weekly_reviews").fetchone()["n"]
        check("同一周复盘卡只存档一条", count == 1, f"got {count}")

    # 路由与页面
    resp = client.post(
        "/experiments/start",
        data={"kind": "subject_first", "title": "把 数学 固定在每天第一个番茄",
              "detail": "测试", "subject": "数学"},
    )
    check("发起实验后跳转", resp.status_code == 302, f"got {resp.status_code}")
    client.post(
        "/experiments/start",
        data={"kind": "custom", "title": "第二个实验", "detail": "", "subject": ""},
    )
    with yanbei.app.app_context():
        db = yanbei.get_db()
        active_n = db.execute("SELECT COUNT(*) AS n FROM experiments WHERE status = 'active'").fetchone()["n"]
    check("一次只改一个变量：第二个实验被拒绝", active_n == 1, f"got {active_n} active")

    resp = client.get("/experiments")
    html = resp.get_data(as_text=True)
    check("/experiments 渲染", resp.status_code == 200 and "实验记录" in html and "复盘卡存档" in html, f"got {resp.status_code}")
    check("/experiments 含进行中实验", "实验进行中" in html, "missing active marker")

    resp = client.get("/pace")
    html = resp.get_data(as_text=True)
    check("/pace 显示进行中的实验", "进行中" in html and "开始这个实验" not in html, "unexpected experiment box")

    # 提前判定需至少 3 天
    with yanbei.app.app_context():
        db = yanbei.get_db()
        db.execute("DELETE FROM experiments")
        db.execute(
            "INSERT INTO experiments (kind, title, detail, subject, week_start, status) "
            "VALUES ('custom', '新实验', '', '', ?, 'active')",
            ((date.today() - timedelta(days=1)).isoformat(),),
        )
        db.commit()
        row = db.execute("SELECT id FROM experiments WHERE status = 'active'").fetchone()
        exp_id = row["id"]
    client.post(f"/experiments/{exp_id}/finish")
    with yanbei.app.app_context():
        db = yanbei.get_db()
        row = db.execute("SELECT status FROM experiments WHERE id = ?", (exp_id,)).fetchone()
    check("不足 3 天不可提前判定", row["status"] == "active", f"got {row['status']}")

    # 满 3 天可手动判定
    with yanbei.app.app_context():
        db = yanbei.get_db()
        db.execute("DELETE FROM experiments")
        db.execute(
            "INSERT INTO experiments (kind, title, detail, subject, week_start, status) "
            "VALUES ('custom', '手动判定实验', '', '', ?, 'active')",
            ((date.today() - timedelta(days=4)).isoformat(),),
        )
        db.commit()
        row = db.execute("SELECT id FROM experiments WHERE status = 'active'").fetchone()
        exp_id = row["id"]
    client.post(f"/experiments/{exp_id}/finish")
    with yanbei.app.app_context():
        db = yanbei.get_db()
        row = db.execute("SELECT status, result FROM experiments WHERE id = ?", (exp_id,)).fetchone()
    result_data = json.loads(row["result"]) if row["result"] else None
    check("满 3 天手动判定为 done", row["status"] == "done", f"got {row['status']}")
    check("手动判定结果 = 有效", result_data is not None and result_data["verdict"] == "effective", f"got {result_data and result_data['verdict']}")

    print("== 9. v0.4 LLM 文案层 ==")
    with yanbei.app.app_context():
        db = yanbei.get_db()
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('llm_api_key', '')")
        db.commit()
        cfg = yanbei.load_llm_config(db)
        check("未配置 API Key → 禁用", cfg["enabled"] is False, f"got {cfg['enabled']}")

        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('llm_api_key', 'test-key')")
        db.commit()
        cfg = yanbei.load_llm_config(db)
        check("配置 API Key → 启用", cfg["enabled"] is True, f"got {cfg['enabled']}")

        model = yanbei.build_pacing_model(db, date.today(), exam_date, ["数学", "英语", "政治", "专业课"])
        week_stats = yanbei.build_week_stats(db, date.today())
        streak = yanbei.calc_streak(db, date.today())
        card = yanbei.build_weekly_card(model, week_stats, 360, streak)
        prompt = yanbei.build_llm_prompt(model, card, week_stats, 360, streak)
        check("提示词包含规则算出的分钟数", str(week_stats["minutes"]) in prompt, "minutes missing")
        check("提示词包含连续打卡", "连续打卡" in prompt, "streak missing")
        check("提示词包含预测结论", "预测结论" in prompt, "conclusion missing")
        check("提示词包含规则建议", "规则建议" in prompt, "suggestions missing")

        parsed = yanbei.parse_llm_json('{"review": "本周回顾内容", "actions": "行动内容"}')
        check("正常 JSON 解析", parsed is not None and parsed["review"] == "本周回顾内容", f"got {parsed}")
        parsed = yanbei.parse_llm_json('```json\n{"review": "r", "actions": "a"}\n```')
        check("代码块包裹的 JSON 解析", parsed is not None and parsed["actions"] == "a", f"got {parsed}")
        parsed = yanbei.parse_llm_json('前缀 {"review": "r2", "actions": "a2"} 后缀')
        check("带前后缀的 JSON 解析", parsed is not None and parsed["review"] == "r2", f"got {parsed}")
        check("垃圾文本返回 None", yanbei.parse_llm_json("完全不是 JSON") is None, "should be None")
        check("空文本返回 None", yanbei.parse_llm_json("") is None, "should be None")

        yanbei.archive_weekly_review(db, model, week_stats, card, streak)
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        row = db.execute(
            "SELECT data FROM weekly_reviews WHERE week_start = ?", (monday.isoformat(),)
        ).fetchone()
        data = json.loads(row["data"])
        data["llm_text"] = {
            "review": "AI 回顾", "actions": "AI 行动",
            "model": "deepseek-chat", "generated_at": "2026-12-25 22:00",
        }
        db.execute(
            "UPDATE weekly_reviews SET data = ? WHERE week_start = ?",
            (json.dumps(data, ensure_ascii=False), monday.isoformat()),
        )
        db.commit()
        llm_text = yanbei.load_llm_text(db)
        check("缓存读取成功", llm_text is not None and llm_text["review"] == "AI 回顾", f"got {llm_text}")

    # 未配置 key：生成被拒，页面回退模板
    with yanbei.app.app_context():
        db = yanbei.get_db()
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('llm_api_key', '')")
        db.commit()
    resp = client.post("/pace/llm-generate")
    check("未配置 key 生成被拒", resp.status_code == 302, f"got {resp.status_code}")
    resp = client.get("/pace")
    html = resp.get_data(as_text=True)
    check("未配置 key 页面回退模板", "本周回顾" in html and "配置 AI 文案" in html, "fallback missing")

    # 配置 key 但接口不可达：快速失败，保留模板与按钮
    with yanbei.app.app_context():
        db = yanbei.get_db()
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('llm_api_key', 'test-key')")
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('llm_base_url', 'http://127.0.0.1:59999')")
        db.commit()
    resp = client.post("/pace/llm-generate")
    check("接口不可达时生成失败但请求完成", resp.status_code == 302, f"got {resp.status_code}")
    resp = client.get("/pace")
    html = resp.get_data(as_text=True)
    check("失败后仍回退模板与按钮", "用 AI 生成复盘文案" in html, "button missing")

    # 设置表单保存 LLM 配置
    resp = client.post(
        "/settings",
        data={
            "exam_date": exam_date.isoformat(), "stage": "冲刺期", "daily_target": "360",
            "subjects": "数学，英语，政治，专业课",
            "focus_minutes": "25", "short_break_minutes": "5",
            "long_break_minutes": "15", "long_break_every": "4",
            "llm_api_key": "sk-demo", "llm_base_url": "https://api.deepseek.com",
            "llm_model": "deepseek-chat",
        },
    )
    check("设置表单保存 LLM 配置", resp.status_code == 302, f"got {resp.status_code}")
    with yanbei.app.app_context():
        db = yanbei.get_db()
        saved_key = yanbei.get_setting(db, "llm_api_key", "")
    check("API Key 已保存", saved_key == "sk-demo", f"got {saved_key!r}")

    print()
    print(f"结果：{PASSED} 通过 / {FAILED} 失败")
    return 1 if FAILED else 0


if __name__ == "__main__":
    try:
        exit_code = main()
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(TEST_DB + suffix)
            except FileNotFoundError:
                pass
    raise SystemExit(exit_code)

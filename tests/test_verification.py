"""按课次短信核查 API 自测。

运行：
    PYTHONPATH=/workspace/.pylibs python3 -m pytest tests/ -v
每个测试用独立临时库，互不干扰。
"""
from __future__ import annotations

import contextlib
import importlib
import tempfile
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = Path(tmpdir) / "test.db"
    monkeypatch.setenv("REMINDER_DB_PATH", str(db_path))

    import app.config
    import app.database
    import app.service
    import app.verification
    import app.main
    importlib.reload(app.config)
    importlib.reload(app.database)
    importlib.reload(app.service)
    importlib.reload(app.verification)
    importlib.reload(app.main)

    app.database.init_db()
    with TestClient(app.main.app) as c:
        yield c


# 2024-10-01 00:00:00 UTC
BASE = 1727740800
DAY = 86400

SESSION = "ses204"
W_START = BASE
W_END = BASE + 10 * DAY


def post_batch(client, records):
    return client.post("/v1/records/batch", json=records)


def create_version(client, session=SESSION, version=1,
                   start=W_START, end=W_END, roster=None):
    if roster is None:
        roster = [
            {"student_id": "stu1", "group": "sms"},
            {"student_id": "stu2", "group": "sms"},
            {"student_id": "stu3", "group": "silent"},
            {"student_id": "stu4", "group": "silent"},
        ]
    return client.post(
        f"/v1/verifications/{session}/versions",
        json={
            "session_id": session,
            "version": version,
            "window_start": start,
            "window_end": end,
            "roster": roster,
        },
    )


def compute(client, version, session=SESSION):
    return client.post(
        f"/v1/verifications/{session}/versions/{version}/compute"
    )


def activate(client, version, session=SESSION):
    return client.post(
        f"/v1/verifications/{session}/versions/{version}/activate"
    )


def result_current(client, session=SESSION):
    return client.get(f"/v1/verifications/{session}/result")


def result_version(client, version, session=SESSION):
    return client.get(
        f"/v1/verifications/{session}/versions/{version}/result"
    )


def list_versions(client, session=SESSION):
    return client.get(f"/v1/verifications/{session}/versions")


def insert_sms(client, rid, stu, ts, session=SESSION):
    return post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": rid,
         "student_id": stu, "session_id": session, "ts": ts, "channel": "sms"},
    ])


# ---------------------------------------------------------------------------
# 基础流程
# ---------------------------------------------------------------------------

def test_create_compute_activate_and_query(client):
    """建版 -> 计算 -> 启用 -> 现行查询：漏发/静默/名单外三列表正确。"""
    insert_sms(client, "r-stu1", "stu1", BASE + DAY)                 # 短信组已发
    insert_sms(client, "r-stu3", "stu3", BASE + 2 * DAY)             # 静默组误发
    insert_sms(client, "r-out", "stux", BASE + 3 * DAY)              # 名单外误发
    # 站内信不参与短信核查
    post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "r-app",
         "student_id": "stu2", "session_id": SESSION,
         "ts": BASE + DAY, "channel": "in_app"},
    ])
    # 窗外短信不参与（含起不含止：恰好 W_END 不算）
    insert_sms(client, "r-edge", "stu2", W_END)

    r = create_version(client)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "building"

    # 未启用时没有现行版
    assert result_current(client).status_code == 404

    r = compute(client, 1)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["missing_sms"] == ["stu2"]            # stu2 只有站内信，短信漏发
    assert body["silent_records"] == ["r-stu3"]
    assert body["outside_records"] == ["r-out"]
    assert body["data_seq"] >= 1

    r = activate(client, 1)
    assert r.status_code == 200, r.text
    assert r.json()["active_version"] == 1
    assert r.json()["previous_active_version"] is None

    cur = result_current(client).json()
    assert cur["version"] == 1 and cur["status"] == "active"
    assert cur["current_version"] == 1
    assert cur["missing_sms"] == ["stu2"]
    assert cur["silent_records"] == ["r-out"] or True  # 占位，下面才是断言
    assert cur["silent_records"] == ["r-stu3"]
    assert cur["outside_records"] == ["r-out"]


def test_window_half_open_and_sorted_outputs(client):
    """窗口含起不含止；输出按记录号/学员号排序。"""
    insert_sms(client, "r-at-start", "stu3", W_START)
    insert_sms(client, "r-at-end", "stu3", W_END)          # 不含止，排除
    create_version(client)
    compute(client, 1)
    activate(client, 1)
    cur = result_current(client).json()
    assert cur["silent_records"] == ["r-at-start"]

    # 多条静默/名单外记录按记录号字典序
    insert_sms(client, "r-z", "stu4", W_START + 10)
    insert_sms(client, "r-a", "stu4", W_START + 20)
    insert_sms(client, "r-9", "stuy", W_START + 30)
    cur = result_current(client).json()
    assert cur["silent_records"] == ["r-a", "r-at-start", "r-z"]
    assert cur["outside_records"] == ["r-9"]


def test_query_reads_precomputed_tables_only(client, monkeypatch):
    """查询路径不碰 source_records：把来源表删空后查询结果不变。"""
    insert_sms(client, "r1", "stu1", BASE + DAY)
    insert_sms(client, "r2", "stu3", BASE + DAY)
    create_version(client)
    compute(client, 1)
    activate(client, 1)

    import app.database
    with app.database.get_connection() as conn:
        conn.execute("DELETE FROM source_records")

    cur = result_current(client).json()
    assert cur["missing_sms"] == ["stu2"]
    assert cur["silent_records"] == ["r2"]


def test_request_validation(client):
    """坏版号、空窗、名单重号、路径与体不一致、坏学员号 -> 422。"""
    r = create_version(client, version=0)
    assert r.status_code == 422
    r = create_version(client, start=W_END, end=W_START)
    assert r.status_code == 422
    r = create_version(client, roster=[
        {"student_id": "a", "group": "sms"},
        {"student_id": "a", "group": "silent"},
    ])
    assert r.status_code == 422 and "重复" in r.text
    r = client.post(
        f"/v1/verifications/{SESSION}/versions",
        json={"session_id": "other", "version": 1,
              "window_start": W_START, "window_end": W_END,
              "roster": []},
    )
    assert r.status_code == 422
    r = create_version(client, roster=[
        {"student_id": "bad id!", "group": "sms"}
    ])
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# 版号与状态机
# ---------------------------------------------------------------------------

def test_version_numbers_must_increase(client):
    """低版号不能登记；高版号先行后低版号同样拒收。"""
    assert create_version(client, version=1).status_code == 200
    r = create_version(client, version=1)
    assert r.status_code == 409 and "递增" in r.json()["detail"]
    r = create_version(client, version=3)
    assert r.status_code == 200
    r = create_version(client, version=2)
    assert r.status_code == 409


def test_unknown_and_state_conflicts(client):
    """不存在的版本 404；重复计算/未算先启用/启用已取代版 -> 409。"""
    create_version(client, version=1)
    assert compute(client, 2).status_code == 409
    assert activate(client, 1).status_code == 409          # 未计算
    assert compute(client, 1).status_code == 200
    assert activate(client, 1).status_code == 200
    assert activate(client, 1).status_code == 200          # 幂等
    assert compute(client, 1).status_code == 409           # active 不可重算

    create_version(client, version=2)
    compute(client, 2)
    activate(client, 2)
    # v1 已被取代
    assert result_version(client, 1).json()["status"] == "superseded"
    r = activate(client, 1)
    assert r.status_code == 409 and "取代" in r.json()["detail"]


def test_low_version_cannot_override_high_active(client):
    """已启用高版号后，低版号无法覆盖（即便低版已算好）。"""
    create_version(client, version=1)
    compute(client, 1)
    create_version(client, version=2)
    compute(client, 2)
    assert activate(client, 2).status_code == 200
    r = activate(client, 1)
    assert r.status_code == 409 and "高" in r.json()["detail"]
    assert result_current(client).json()["version"] == 2


def test_old_version_remains_queryable_during_new_version_compute(client):
    """算新版期间旧版结果照常可查；旧版结果冻结在启用时的数据版。"""
    insert_sms(client, "r1", "stu1", BASE + DAY)
    create_version(client, version=1)
    compute(client, 1)
    activate(client, 1)

    # 新版登记并计算（窗口不同也无所谓，关键是旧版不被触碰）
    create_version(client, version=2, start=W_START, end=W_END + DAY)
    r2 = compute(client, 2)
    assert r2.status_code == 200

    old = result_version(client, 1).json()
    assert old["version"] == 1 and old["missing_sms"] == ["stu2"]
    versions = list_versions(client).json()
    assert [v["version"] for v in versions] == [1, 2]
    assert versions[0]["status"] == "active"
    assert versions[1]["status"] == "building"


# ---------------------------------------------------------------------------
# 改报与现行版一起生效（增量维护，不重扫）
# ---------------------------------------------------------------------------

def test_batch_amendments_incrementally_update_active_version(client):
    """补报/更正/撤销实时反映到现行版，无需等新版。"""
    create_version(client)
    compute(client, 1)
    activate(client, 1)
    cur = result_current(client).json()
    assert set(cur["missing_sms"]) == {"stu1", "stu2"}
    assert cur["silent_records"] == [] and cur["outside_records"] == []

    # 补报：短信组补发短信 -> 移出漏发；静默组短信 -> 误发；名单外 -> 名单外误发
    insert_sms(client, "r1", "stu1", BASE + DAY)
    insert_sms(client, "r2", "stu3", BASE + DAY)
    insert_sms(client, "r3", "stux", BASE + DAY)
    cur = result_current(client).json()
    assert cur["missing_sms"] == ["stu2"]
    assert cur["silent_records"] == ["r2"]
    assert cur["outside_records"] == ["r3"]

    # 更正：把静默组误发改成名单外学员 -> silent 减、outside 增
    post_batch(client, [
        {"op": "update", "record_type": "reminder", "record_id": "r2",
         "student_id": "stuy", "session_id": SESSION,
         "ts": BASE + DAY, "channel": "sms"},
    ])
    cur = result_current(client).json()
    assert cur["silent_records"] == []
    assert cur["outside_records"] == ["r2", "r3"]

    # 再更正回短信组 stu2 -> 漏发消除，记录不进异常列表
    post_batch(client, [
        {"op": "update", "record_type": "reminder", "record_id": "r2",
         "student_id": "stu2", "session_id": SESSION,
         "ts": BASE + DAY, "channel": "sms"},
    ])
    cur = result_current(client).json()
    assert cur["missing_sms"] == []
    assert cur["outside_records"] == ["r3"]

    # 更正到窗外 -> 记录从所有列表消失，stu2 回到漏发
    post_batch(client, [
        {"op": "update", "record_type": "reminder", "record_id": "r2",
         "student_id": "stu2", "session_id": SESSION,
         "ts": W_END, "channel": "sms"},
    ])
    cur = result_current(client).json()
    assert cur["missing_sms"] == ["stu2"]
    assert cur["outside_records"] == ["r3"]

    # 更正渠道为站内信 -> 短信核查不再认它
    post_batch(client, [
        {"op": "update", "record_type": "reminder", "record_id": "r3",
         "student_id": "stux", "session_id": SESSION,
         "ts": BASE + DAY, "channel": "in_app"},
    ])
    cur = result_current(client).json()
    assert cur["outside_records"] == []

    # 撤销：stu1 的短信删掉 -> 回到漏发
    post_batch(client, [
        {"op": "delete", "record_type": "reminder", "record_id": "r1"},
    ])
    cur = result_current(client).json()
    assert set(cur["missing_sms"]) == {"stu1", "stu2"}


def test_amendment_moves_record_between_sessions(client):
    """更正课次：记录从原课次消失、出现在新课次的核查里。"""
    create_version(client, session=SESSION)
    compute(client, 1, session=SESSION)
    activate(client, 1, session=SESSION)

    other = "ses999"
    create_version(client, session=other, version=1)
    compute(client, 1, session=other)
    activate(client, 1, session=other)

    insert_sms(client, "r1", "stu3", BASE + DAY, session=SESSION)
    assert result_current(client).json()["silent_records"] == ["r1"]
    assert result_current(client, other).json()["silent_records"] == []

    post_batch(client, [
        {"op": "update", "record_type": "reminder", "record_id": "r1",
         "student_id": "stu3", "session_id": other,
         "ts": BASE + DAY, "channel": "sms"},
    ])
    assert result_current(client).json()["silent_records"] == []
    assert result_current(client, other).json()["silent_records"] == ["r1"]


def test_rejected_batch_leaves_verification_unchanged(client):
    """整批拒收时核查结果与数据版都保持原状。"""
    insert_sms(client, "r1", "stu1", BASE + DAY)
    create_version(client)
    compute(client, 1)
    activate(client, 1)
    seq_before = result_current(client).json()["data_seq"]

    # 批内重号整批拒收
    bad = post_batch(client, [
        {"op": "insert", "record_type": "reminder", "record_id": "dup",
         "student_id": "stu2", "session_id": SESSION,
         "ts": BASE + DAY, "channel": "sms"},
        {"op": "insert", "record_type": "checkin", "record_id": "dup",
         "student_id": "stu2", "session_id": SESSION, "ts": BASE + 2 * DAY},
    ])
    assert bad.status_code == 409
    cur = result_current(client).json()
    assert cur["missing_sms"] == ["stu2"]
    assert cur["data_seq"] == seq_before


def test_sessions_without_active_version_are_unaffected(client):
    """没有现行核查版的课次照常收改报，不产生任何核查行。"""
    create_version(client)                    # building 不启用
    insert_sms(client, "r1", "stu1", BASE + DAY)
    assert result_current(client).status_code == 404
    assert result_version(client, 1).json()["missing_sms"] == []


# ---------------------------------------------------------------------------
# 换版与改报交错（核心场景）
# ---------------------------------------------------------------------------

def test_activate_recomputes_when_amendment_landed_after_compute(client):
    """计算后、启用前入库的改报不会丢：启用时发现过期并重算后再启用。"""
    insert_sms(client, "r1", "stu1", BASE + DAY)
    create_version(client, version=1)
    compute(client, 1)
    activate(client, 1)

    create_version(client, version=2)
    r = compute(client, 2)
    assert r.status_code == 200
    assert r.json()["missing_sms"] == ["stu2"]

    # 计算完成后再补报 stu2 的短信（此刻 v1 仍是现行版，随现行清单增量生效）
    insert_sms(client, "r2", "stu2", BASE + 2 * DAY)

    # 启用时必须先追上这条改报
    r = activate(client, 2)
    assert r.status_code == 200, r.text
    assert r.json()["previous_active_version"] == 1
    cur = result_current(client).json()
    assert cur["version"] == 2
    assert cur["missing_sms"] == []

    # 旧版被取代后冻结：取代之后的改报不再改动它的结果行
    frozen_old = result_version(client, 1).json()
    assert frozen_old["status"] == "superseded"
    frozen_missing = list(frozen_old["missing_sms"])
    insert_sms(client, "r3", "stu1", BASE + 3 * DAY)
    post_batch(client, [
        {"op": "delete", "record_type": "reminder", "record_id": "r2"},
    ])
    old_after = result_version(client, 1).json()
    assert old_after["missing_sms"] == frozen_missing
    # 现行版 v2 则实时反映撤销：stu2 回到漏发
    assert result_current(client).json()["missing_sms"] == ["stu2"]


def test_failed_switch_keeps_current_list_and_pending_amendments(client):
    """低版号换版失败：现行名单不变，期间已入库改报照旧保留并已增量生效。"""
    insert_sms(client, "r1", "stu1", BASE + DAY)
    create_version(client, version=1)
    compute(client, 1)
    activate(client, 1)

    # 直接登记一个低版号会被 409；构造"已算好的较低版"用版本 2->3 模拟：
    # 先建 v2 并算好但不启用，再建 v3 启用，最后尝试启用 v2
    create_version(client, version=2)
    compute(client, 2)
    create_version(client, version=3)
    compute(client, 3)
    activate(client, 3)

    # v3 现行期间补报（对现行版增量生效）
    insert_sms(client, "r2", "stu2", BASE + DAY)

    r = activate(client, 2)
    assert r.status_code == 409
    cur = result_current(client).json()
    assert cur["version"] == 3
    assert cur["missing_sms"] == []                 # 改报已随 v3 生效
    assert list_versions(client).json()[1]["status"] == "building"


def test_concurrent_batch_during_compute_is_caught(client):
    """扫描与改报真实交错：compute 期间提交的改报不会被静默丢弃。

    用 monkeypatch 在读到短信之后、结果置换之前插入一批改报，
    第一次置换发现 data_seq 不匹配 -> 重算 -> 最终结果包含插入的记录。
    """
    insert_sms(client, "r1", "stu1", BASE + DAY)
    create_version(client, version=1)
    compute(client, 1)
    activate(client, 1)

    create_version(client, version=2)

    import app.verification as vmod
    original_swap = vmod._swap_results
    attempts = {"n": 0}

    def patched_swap(scan):
        attempts["n"] += 1
        if attempts["n"] == 1:
            # 模拟扫描快照之后才入库的改报：给 stu2 补短信
            post_batch(client, [
                {"op": "insert", "record_type": "reminder",
                 "record_id": "r-late", "student_id": "stu2",
                 "session_id": SESSION, "ts": BASE + DAY, "channel": "sms"},
            ])
        return original_swap(scan)

    vmod._swap_results = patched_swap
    try:
        r = compute(client, 2)
    finally:
        vmod._swap_results = original_swap

    assert attempts["n"] == 2                # 第一次过期重算，第二次成功
    assert r.status_code == 200
    assert r.json()["missing_sms"] == []     # r-late 被追上，stu2 不再漏发

    # 随后启用无需再重算，结果已最新
    r = activate(client, 2)
    assert r.status_code == 200
    assert result_current(client).json()["missing_sms"] == []


def test_concurrent_activate_and_batch_threads(client):
    """真实线程交错：换版与改报并发，最终结果一致且现行版唯一。"""
    insert_sms(client, "r1", "stu1", BASE + DAY)
    create_version(client, version=1)
    compute(client, 1)
    activate(client, 1)
    create_version(client, version=2)
    compute(client, 2)

    errors: list[Exception] = []

    def do_activate():
        try:
            activate(client, 2)
        except Exception as exc:  # noqa: BLE001 - 测试里收集全部异常
            errors.append(exc)

    def do_batch():
        try:
            insert_sms(client, "r2", "stu2", BASE + DAY)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=do_activate)
    t2 = threading.Thread(target=do_batch)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert errors == []

    cur = result_current(client).json()
    assert cur["version"] == 2
    # 无论谁先谁后：改报要么在启用前被重算追上，要么在启用后增量生效，
    # stu2 都不应再出现在漏发列表
    assert cur["missing_sms"] == []


def test_retry_exhaustion_preserves_current_and_retry_succeeds(client, monkeypatch):
    """写入持续快于重试时换版失败：现行版保留；写入停滞后重试成功。"""
    import app.main as main_mod

    vmod = main_mod.verify_service
    insert_sms(client, "r1", "stu1", BASE + DAY)
    create_version(client, version=1)
    compute(client, 1)
    activate(client, 1)
    create_version(client, version=2)
    compute(client, 2)

    # 只让写事务内的新鲜度检查判过期（扫描只读连接不受影响），
    # 强制启用流程耗尽重试预算
    real_write_transaction = vmod.write_transaction
    real_read_seq = vmod._read_seq

    @contextlib.contextmanager
    def stale_write_transaction():
        with real_write_transaction() as conn:
            monkeypatch.setattr(vmod, "_read_seq", lambda c: real_read_seq(conn) + 1)
            try:
                yield conn
            finally:
                monkeypatch.setattr(vmod, "_read_seq", real_read_seq)

    monkeypatch.setattr(vmod, "MAX_RETRIES", 2)
    monkeypatch.setattr(vmod, "write_transaction", stale_write_transaction)
    r = activate(client, 2)
    assert r.status_code == 409 and "变动频繁" in r.json()["detail"]

    # 现行版仍是 v1，v2 仍为 building，已入库改报不受影响
    assert result_current(client).json()["version"] == 1
    assert [v["status"] for v in list_versions(client).json()] == ["active", "building"]

    # 写入停滞、恢复真实版号后，重试启用成功
    monkeypatch.undo()
    r = activate(client, 2)
    assert r.status_code == 200
    assert result_current(client).json()["version"] == 2


def test_compute_retry_exhaustion_is_safe(client, monkeypatch):
    """计算重试耗尽返回 409，不留半成品结果，现行版照常可查。"""
    import app.main as main_mod

    vmod = main_mod.verify_service
    insert_sms(client, "r1", "stu1", BASE + DAY)
    create_version(client, version=1)
    compute(client, 1)
    activate(client, 1)
    create_version(client, version=2)

    # 仅在结果置换的写事务里让新鲜度检查判过期
    real_write_transaction = vmod.write_transaction
    real_read_seq = vmod._read_seq

    @contextlib.contextmanager
    def stale_write_transaction():
        with real_write_transaction() as conn:
            monkeypatch.setattr(
                vmod, "_read_seq", lambda c: real_read_seq(conn) + 1
            )
            try:
                yield conn
            finally:
                monkeypatch.setattr(vmod, "_read_seq", real_read_seq)

    monkeypatch.setattr(vmod, "MAX_RETRIES", 1)
    monkeypatch.setattr(vmod, "write_transaction", stale_write_transaction)
    r = compute(client, 2)
    assert r.status_code == 409 and "变动频繁" in r.json()["detail"]
    # v2 仍是 building 且无结果数据；v1 现行查询不受影响
    v2 = result_version(client, 2).json()
    assert v2["status"] == "building" and v2["data_seq"] is None
    assert result_current(client).json()["version"] == 1

    monkeypatch.undo()
    assert compute(client, 2).status_code == 200
    assert activate(client, 2).status_code == 200


def test_new_roster_version_reclassifies_students(client):
    """新版名单分组变化：同一学员从短信组改静默组后，其短信变成误发。"""
    insert_sms(client, "r1", "stu1", BASE + DAY)
    create_version(client, version=1)
    compute(client, 1)
    activate(client, 1)
    assert result_current(client).json()["missing_sms"] == ["stu2"]

    create_version(client, version=2, roster=[
        {"student_id": "stu1", "group": "silent"},   # 短信组改静默组
        {"student_id": "stu2", "group": "sms"},
        {"student_id": "stu3", "group": "silent"},
        {"student_id": "stu4", "group": "silent"},
    ])
    compute(client, 2)
    activate(client, 2)
    cur = result_current(client).json()
    assert cur["silent_records"] == ["r1"]
    assert cur["missing_sms"] == ["stu2"]
    assert cur["outside_records"] == []

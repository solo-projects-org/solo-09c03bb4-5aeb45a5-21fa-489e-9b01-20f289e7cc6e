"""按课次短信试发核查：版本化名单、预计算结果、换版与增量维护。

设计要点（对应业务约束）
------------------------
1. 每个课次维护一组**严格递增版号**的核查版（``verification_versions``），
   每版冻结自己的 UTC 窗口（含起不含止）与匿名学员名单（短信组/静默组）。
2. 新版创建后为 ``building``：全课次窗内短信扫描在**写事务外**的只读连接上
   完成，写事务内只做按 rowid 的结果置换与元数据更新——换版不在写事务里
   重扫全课提醒。
3. 全局数据版 ``kv_meta.data_seq`` 每批改报在同一写事务内 +1：
   - 现行（active）版在批处理事务内做**受影响学员的增量维护**，与改报一起生效；
   - building 版不增量维护，其 ``data_seq`` 落后即判为过期，启用前必须重算，
     因此新版一启用就包含启用前已入库的全部变动。
4. 计算/启用期间若有改报提交（data_seq 推进），靠快照版号比对发现并重算重试，
   重试有界；换版失败只回滚短事务，现行名单与已入库改报均不受影响。
5. 低版号不能覆盖已启用的高版号（启用事务内对当前 active 版再校验一次）。
6. 查询只读 ``verification_missing`` / ``verification_hits`` 预计算表，
   不重扫 ``source_records``；旧版结果行随版本永久保留，算新版期间旧版照常可查。
"""
from __future__ import annotations

import time
from typing import Optional

from .database import get_connection, write_transaction
from .models import VerificationCreateRequest

# 计算/启用与改报交错时的有界重试次数
MAX_RETRIES = 10

DATA_SEQ_KEY = "data_seq"


class VerificationError(Exception):
    """业务冲突（409/404 类），调用方修正参数或状态后可重试。"""


class _Stale(Exception):
    """内部信号：扫描快照后数据版已推进，需要重算。"""


# ---------------------------------------------------------------------------
# 全局数据版
# ---------------------------------------------------------------------------

def _read_seq(conn) -> int:
    row = conn.execute(
        "SELECT value FROM kv_meta WHERE key=?", (DATA_SEQ_KEY,)
    ).fetchone()
    return row["value"] if row is not None else 0


def advance_data_seq(conn) -> int:
    """在批处理写事务内推进全局数据版，返回新版号。"""
    conn.execute(
        "INSERT INTO kv_meta (key, value) VALUES (?, 1) "
        "ON CONFLICT(key) DO UPDATE SET value = value + 1",
        (DATA_SEQ_KEY,),
    )
    return _read_seq(conn)


# ---------------------------------------------------------------------------
# 创建核查版（短写事务，只写名单与版本元数据）
# ---------------------------------------------------------------------------

def create_verification(req: VerificationCreateRequest) -> dict:
    """登记一个 building 核查版；版号必须在课次内严格递增。"""
    now = int(time.time())
    with write_transaction() as conn:
        row = conn.execute(
            "SELECT MAX(version) AS v FROM verification_versions WHERE session_id=?",
            (req.session_id,),
        ).fetchone()
        max_version = row["v"]
        if max_version is not None and req.version <= max_version:
            raise VerificationError(
                f"课次 {req.session_id} 已有版号 {max_version}，"
                f"新版号必须严格递增，收到 {req.version}"
            )

        cur = conn.execute(
            "INSERT INTO verification_versions "
            "(session_id, version, window_start, window_end, status, data_seq, "
            "computed_at, created_at) VALUES (?, ?, ?, ?, 'building', NULL, NULL, ?)",
            (req.session_id, req.version, req.window_start, req.window_end, now),
        )
        version_rowid = cur.lastrowid
        conn.executemany(
            "INSERT INTO verification_roster (version_rowid, student_id, grp) "
            "VALUES (?, ?, ?)",
            [
                (version_rowid, entry.student_id, entry.group)
                for entry in req.roster
            ],
        )

    return {
        "session_id": req.session_id,
        "version": req.version,
        "status": "building",
        "roster_count": len(req.roster),
        "next_step": (
            f"POST /v1/verifications/{req.session_id}/versions/{req.version}/compute "
            "计算后再 activate"
        ),
    }


# ---------------------------------------------------------------------------
# 全量计算（重扫描在写事务外；短写事务只置换结果）
# ---------------------------------------------------------------------------

def _scan_version(session_id: str, version: int) -> dict:
    """只读连接上取版本、名单快照与窗内短信，完成分类（不开写事务）。"""
    conn = get_connection()
    try:
        vrow = conn.execute(
            "SELECT id, status, window_start, window_end FROM verification_versions "
            "WHERE session_id=? AND version=?",
            (session_id, version),
        ).fetchone()
        if vrow is None:
            raise VerificationError(
                f"课次 {session_id} 不存在版号 {version}"
            )
        if vrow["status"] != "building":
            raise VerificationError(
                f"课次 {session_id} 版号 {version} 状态为 {vrow['status']}，"
                "只有 building 版可以计算"
            )

        # 同一只读连接上的读事务持有同一 WAL 快照，名单与记录互相一致
        seq = _read_seq(conn)
        roster_rows = conn.execute(
            "SELECT student_id, grp FROM verification_roster WHERE version_rowid=?",
            (vrow["id"],),
        ).fetchall()
        roster = {r["student_id"]: r["grp"] for r in roster_rows}

        sms_rows = conn.execute(
            "SELECT record_id, student_id FROM source_records "
            "WHERE record_type='reminder' AND channel='sms' "
            "AND ts >= ? AND ts < ? ORDER BY record_id",
            (vrow["window_start"], vrow["window_end"]),
        ).fetchall()

        missing: list[str] = []
        silent: list[tuple[str, str]] = []
        outside: list[tuple[str, str]] = []
        seen_sms_students: set[str] = set()
        for r in sms_rows:
            seen_sms_students.add(r["student_id"])
            grp = roster.get(r["student_id"], "outside")
            if grp == "silent":
                silent.append((r["record_id"], r["student_id"]))
            elif grp == "outside":
                outside.append((r["record_id"], r["student_id"]))
            # 名单内短信组的发送记录属于正常命中，不进异常列表

        for student_id, grp in roster.items():
            if grp == "sms" and student_id not in seen_sms_students:
                missing.append(student_id)
        missing.sort()
        silent.sort()
        outside.sort()

        return {
            "version_rowid": vrow["id"],
            "seq": seq,
            "missing": missing,
            "silent": silent,
            "outside": outside,
        }
    finally:
        conn.close()


def _swap_results(scan: dict) -> None:
    """短写事务：新鲜度校验后置换该版预计算结果（无全课扫描）。"""
    with write_transaction() as conn:
        vrow = conn.execute(
            "SELECT status FROM verification_versions WHERE id=?",
            (scan["version_rowid"],),
        ).fetchone()
        if vrow is None or vrow["status"] != "building":
            raise VerificationError("版本状态已变化，计算结果作废")
        if _read_seq(conn) != scan["seq"]:
            # 扫描期间有改报入库：本快照过期，交给上层重算
            raise _Stale()

        conn.execute(
            "DELETE FROM verification_missing WHERE version_rowid=?",
            (scan["version_rowid"],),
        )
        conn.execute(
            "DELETE FROM verification_hits WHERE version_rowid=?",
            (scan["version_rowid"],),
        )
        conn.executemany(
            "INSERT INTO verification_missing (version_rowid, student_id) VALUES (?, ?)",
            [(scan["version_rowid"], s) for s in scan["missing"]],
        )
        # 静默组与名单外的窗内短信记录号分开落库
        conn.executemany(
            "INSERT INTO verification_hits (version_rowid, record_id, student_id, grp) "
            "VALUES (?, ?, ?, 'silent')",
            [
                (scan["version_rowid"], rid, sid)
                for rid, sid in scan["silent"]
            ],
        )
        conn.executemany(
            "INSERT INTO verification_hits (version_rowid, record_id, student_id, grp) "
            "VALUES (?, ?, ?, 'outside')",
            [
                (scan["version_rowid"], rid, sid)
                for rid, sid in scan["outside"]
            ],
        )
        conn.execute(
            "UPDATE verification_versions SET data_seq=?, computed_at=? WHERE id=?",
            (scan["seq"], int(time.time()), scan["version_rowid"]),
        )


def compute_verification(session_id: str, version: int) -> dict:
    """计算 building 版结果；与改报交错导致快照过期时自动重算（有界）。"""
    scan: Optional[dict] = None
    for _ in range(MAX_RETRIES):
        scan = _scan_version(session_id, version)
        try:
            _swap_results(scan)
        except _Stale:
            continue
        break
    else:
        raise VerificationError("数据变动频繁，计算始终未能追上最新改报，请稍后重试")

    return get_version_result(session_id, version)


# ---------------------------------------------------------------------------
# 启用（换版）：短事务切换，扫描绝不进入写事务
# ---------------------------------------------------------------------------

def activate_verification(session_id: str, version: int) -> dict:
    for _ in range(MAX_RETRIES):
        conn = get_connection()
        try:
            vrow = conn.execute(
                "SELECT id, version, status, data_seq FROM verification_versions "
                "WHERE session_id=? AND version=?",
                (session_id, version),
            ).fetchone()
            if vrow is None:
                raise VerificationError(
                    f"课次 {session_id} 不存在版号 {version}"
                )
            active = conn.execute(
                "SELECT version, data_seq FROM verification_versions "
                "WHERE session_id=? AND status='active'",
                (session_id,),
            ).fetchone()
            current_seq = _read_seq(conn)
        finally:
            conn.close()

        if vrow["status"] == "superseded":
            raise VerificationError(
                f"版号 {version} 已被取代，不能重新启用"
            )
        if active is not None and active["version"] > version:
            raise VerificationError(
                f"现行版号 {active['version']} 更高，低版号 {version} 不能覆盖"
            )
        if vrow["status"] == "active":
            # 幂等：已现行，直接回当前结果
            return _activate_response(session_id, vrow, active)

        # building：必须算过且结果仍新鲜（含启用前全部已入库变动）
        if vrow["data_seq"] is None:
            raise VerificationError(
                f"版号 {version} 尚未计算，请先调用 compute"
            )
        if vrow["data_seq"] != current_seq:
            # 计算之后又有改报：事务外重算，再尝试启用
            compute_verification(session_id, version)
            continue

        try:
            with write_transaction() as conn:
                # 事务内重新确认，防止读与写之间发生并发换版/改报
                locked = conn.execute(
                    "SELECT id, status, data_seq FROM verification_versions "
                    "WHERE session_id=? AND version=?",
                    (session_id, version),
                ).fetchone()
                if locked is None or locked["status"] != "building":
                    raise VerificationError("版本状态已变化，启用终止")
                if _read_seq(conn) != locked["data_seq"]:
                    raise _Stale()
                current_active = conn.execute(
                    "SELECT id, version FROM verification_versions "
                    "WHERE session_id=? AND status='active'",
                    (session_id,),
                ).fetchone()
                if current_active is not None:
                    if current_active["version"] >= version:
                        raise VerificationError(
                            f"现行版号 {current_active['version']} 不低于 {version}，"
                            "低版号不能覆盖高版号"
                        )
                    conn.execute(
                        "UPDATE verification_versions SET status='superseded' WHERE id=?",
                        (current_active["id"],),
                    )
                conn.execute(
                    "UPDATE verification_versions SET status='active' WHERE id=?",
                    (locked["id"],),
                )
        except _Stale:
            continue

        # 提交后重新读取，previous 以库内实际状态为准，不依赖循环变量
        return _activate_response_after_commit(session_id, version)

    raise VerificationError("数据变动频繁，换版未能完成，请稍后重试")


def _activate_response_after_commit(session_id: str, version: int) -> dict:
    with get_connection() as conn:
        vrow = conn.execute(
            "SELECT version, data_seq FROM verification_versions "
            "WHERE session_id=? AND version=?",
            (session_id, version),
        ).fetchone()
        previous = conn.execute(
            "SELECT MAX(version) AS v FROM verification_versions "
            "WHERE session_id=? AND status='superseded'",
            (session_id,),
        ).fetchone()["v"]
    result = get_version_result(session_id, version)
    return {
        "session_id": session_id,
        "active_version": vrow["version"],
        "data_seq": vrow["data_seq"],
        "computed_at": result["computed_at"],
        "previous_active_version": previous,
    }


def _activate_response(session_id: str, vrow: dict, active: dict | None) -> dict:
    result = get_version_result(session_id, vrow["version"])
    return {
        "session_id": session_id,
        "active_version": vrow["version"],
        "data_seq": vrow["data_seq"],
        "computed_at": result["computed_at"],
        "previous_active_version": active["version"] if active else None,
    }


# ---------------------------------------------------------------------------
# 查询：只读预计算表，不重扫原始日志
# ---------------------------------------------------------------------------

def _load_result_row(conn, session_id: str, version: Optional[int]) -> dict:
    if version is None:
        vrow = conn.execute(
            "SELECT * FROM verification_versions "
            "WHERE session_id=? AND status='active'",
            (session_id,),
        ).fetchone()
        if vrow is None:
            raise VerificationError(
                f"课次 {session_id} 尚无现行核查版"
            )
    else:
        vrow = conn.execute(
            "SELECT * FROM verification_versions WHERE session_id=? AND version=?",
            (session_id, version),
        ).fetchone()
        if vrow is None:
            raise VerificationError(
                f"课次 {session_id} 不存在版号 {version}"
            )

    current = conn.execute(
        "SELECT version FROM verification_versions "
        "WHERE session_id=? AND status='active'",
        (session_id,),
    ).fetchone()

    missing_rows = conn.execute(
        "SELECT student_id FROM verification_missing WHERE version_rowid=? "
        "ORDER BY student_id",
        (vrow["id"],),
    ).fetchall()
    silent_rows = conn.execute(
        "SELECT record_id FROM verification_hits WHERE version_rowid=? AND grp='silent' "
        "ORDER BY record_id",
        (vrow["id"],),
    ).fetchall()
    outside_rows = conn.execute(
        "SELECT record_id FROM verification_hits WHERE version_rowid=? AND grp='outside' "
        "ORDER BY record_id",
        (vrow["id"],),
    ).fetchall()

    return {
        "session_id": session_id,
        "version": vrow["version"],
        "status": vrow["status"],
        "current_version": current["version"] if current else None,
        "data_seq": vrow["data_seq"],
        "computed_at": vrow["computed_at"],
        "window_start": vrow["window_start"],
        "window_end": vrow["window_end"],
        "missing_sms": [r["student_id"] for r in missing_rows],
        "silent_records": [r["record_id"] for r in silent_rows],
        "outside_records": [r["record_id"] for r in outside_rows],
    }


def get_version_result(session_id: str, version: Optional[int] = None) -> dict:
    """取核查结果（不传 version 取现行版）。building 未算出时三个列表为空。"""
    with get_connection() as conn:
        return _load_result_row(conn, session_id, version)


def list_versions(session_id: str) -> list[dict]:
    """列出课次全部核查版（含 building / active / superseded），旧版仍可查。"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT v.*, "
            "(SELECT COUNT(*) FROM verification_roster r WHERE r.version_rowid=v.id) "
            "AS roster_count "
            "FROM verification_versions v WHERE v.session_id=? "
            "ORDER BY v.version",
            (session_id,),
        ).fetchall()
        return [
            {
                "session_id": r["session_id"],
                "version": r["version"],
                "status": r["status"],
                "window_start": r["window_start"],
                "window_end": r["window_end"],
                "roster_count": r["roster_count"],
                "data_seq": r["data_seq"],
                "computed_at": r["computed_at"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]


# ---------------------------------------------------------------------------
# 批处理写事务内的增量维护（只动受影响学员，不做全课扫描）
# ---------------------------------------------------------------------------

def collect_verify_context(conn, affected_keys: set[tuple[str, str]]) -> dict:
    """落来源记录前：圈定受影响课次的现行版，记下窗内旧短信记录。

    全部走 (student_id, session_id, ts) 索引点查，不是全表扫描。
    """
    sessions = sorted({session_id for _, session_id in affected_keys})
    if not sessions:
        return {}
    placeholders = ",".join("?" for _ in sessions)
    vrows = conn.execute(
        f"SELECT id, session_id, window_start, window_end "
        f"FROM verification_versions WHERE status='active' "
        f"AND session_id IN ({placeholders})",
        sessions,
    ).fetchall()
    if not vrows:
        return {}

    context: dict[int, dict] = {}
    for v in vrows:
        context[v["id"]] = {
            "session_id": v["session_id"],
            "window_start": v["window_start"],
            "window_end": v["window_end"],
            "students": set(),
            "pre_records": {},   # record_id -> student_id
        }

    for student_id, session_id in sorted(affected_keys):
        for v in vrows:
            if v["session_id"] != session_id:
                continue
            # 收集阶段与维护之间可能发生换版：只维护此刻仍为 active 的版，
            # 已 superseded 的旧版结果必须冻结
            locked = conn.execute(
                "SELECT status FROM verification_versions WHERE id=?",
                (v["id"],),
            ).fetchone()
            if locked is None or locked["status"] != "active":
                continue
            ctx = context[v["id"]]
            ctx["students"].add(student_id)
            rows = conn.execute(
                "SELECT record_id, student_id FROM source_records "
                "WHERE record_type='reminder' AND channel='sms' "
                "AND session_id=? AND student_id=? AND ts >= ? AND ts < ?",
                (
                    session_id,
                    student_id,
                    v["window_start"],
                    v["window_end"],
                ),
            ).fetchall()
            for r in rows:
                ctx["pre_records"][r["record_id"]] = r["student_id"]
    return context


def maintain_active_versions(conn, context: dict) -> None:
    """来源记录落库后：在同一写事务内增量维护受影响课次的现行版结果。"""
    if not context:
        return

    for version_rowid, ctx in context.items():
        # 收集与维护在同一事务内，正常情况下状态不会变；防御性再确认一次，
        # 任何非 active 版（building/superseded）都不做增量维护
        locked = conn.execute(
            "SELECT status FROM verification_versions WHERE id=?",
            (version_rowid,),
        ).fetchone()
        if locked is None or locked["status"] != "active":
            continue
        roster_rows = conn.execute(
            "SELECT student_id, grp FROM verification_roster WHERE version_rowid=?",
            (version_rowid,),
        ).fetchall()
        roster = {r["student_id"]: r["grp"] for r in roster_rows}

        post_records: dict[str, str] = {}
        for student_id in ctx["students"]:
            rows = conn.execute(
                "SELECT record_id, student_id FROM source_records "
                "WHERE record_type='reminder' AND channel='sms' "
                "AND session_id=? AND student_id=? AND ts >= ? AND ts < ?",
                (
                    ctx["session_id"],
                    student_id,
                    ctx["window_start"],
                    ctx["window_end"],
                ),
            ).fetchall()
            for r in rows:
                post_records[r["record_id"]] = r["student_id"]

        # record_id 不变但载荷变化（更正学员/课次/时间/渠道）的记录也要重分：
        # 受影响记录号取旧并集，先删后插，分类按写入后的最新状态
        affected_rids = set(ctx["pre_records"]) | set(post_records)
        if affected_rids:
            conn.executemany(
                "DELETE FROM verification_hits WHERE version_rowid=? AND record_id=?",
                [(version_rowid, rid) for rid in sorted(affected_rids)],
            )
        for rid, student_id in sorted(post_records.items()):
            grp = roster.get(student_id, "outside")
            conn.execute(
                "INSERT INTO verification_hits (version_rowid, record_id, student_id, grp) "
                "VALUES (?, ?, ?, ?)",
                (version_rowid, rid, student_id, grp),
            )

        # 漏发只与短信组学员有关：按受影响学员逐人重判
        for student_id in sorted(ctx["students"]):
            grp = roster.get(student_id)
            has_sms = any(sid == student_id for sid in post_records.values())
            if grp == "sms":
                if has_sms:
                    conn.execute(
                        "DELETE FROM verification_missing "
                        "WHERE version_rowid=? AND student_id=?",
                        (version_rowid, student_id),
                    )
                else:
                    conn.execute(
                        "INSERT OR IGNORE INTO verification_missing "
                        "(version_rowid, student_id) VALUES (?, ?)",
                        (version_rowid, student_id),
                    )
            else:
                # 静默组/名单外学员永远不进漏发表
                conn.execute(
                    "DELETE FROM verification_missing "
                    "WHERE version_rowid=? AND student_id=?",
                    (version_rowid, student_id),
                )

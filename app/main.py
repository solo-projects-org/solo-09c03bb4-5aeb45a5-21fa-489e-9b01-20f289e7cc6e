"""FastAPI 入口与路由。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query

from . import config
from .database import get_connection, init_db
from .models import (
    BatchRecord,
    BatchResponse,
    MonthlyReportResponse,
    PairingItem,
    VerificationActivateResponse,
    VerificationComputeResponse,
    VerificationCreateRequest,
    VerificationCreateResponse,
    VerificationResultResponse,
    VerificationVersionInfo,
)
from .service import BatchRejected, apply_batch
from . import verification as verify_service


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="实训提醒效果月报供数接口",
    version="1.0.0",
    description="接收提醒/签到记录，按提醒 UTC 发送月与渠道提供归因月报。",
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/records/batch", response_model=BatchResponse)
def submit_batch(records: list[BatchRecord]) -> BatchResponse:
    """批量补报 / 更正 / 撤销。

    批内重号、撞号、缺号、类型不符等任一校验失败即整批拒收，
    来源记录、配对、月报在同一事务内一起生效或一起保留原状。
    """
    if not records:
        raise HTTPException(status_code=422, detail="批次不能为空")
    try:
        applied, affected = apply_batch(records)
    except BatchRejected as exc:
        # 409 Conflict：与库内现状冲突或批内冲突，调用方可修正后重试
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return BatchResponse(
        accepted=True, applied=applied, affected_student_sessions=affected
    )


@app.get("/v1/reports/monthly", response_model=MonthlyReportResponse)
def monthly_report(
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="UTC 月 YYYY-MM"),
    channel: str | None = Query(default=None, description="不传则返回该月全部渠道"),
) -> MonthlyReportResponse:
    """月报查询：只读预计算表 monthly_report，不重扫原始日志。"""
    if channel is not None and channel not in config.CHANNELS:
        raise HTTPException(status_code=422, detail=f"channel 只能是 {config.CHANNELS} 之一")

    with get_connection() as conn:
        if channel is None:
            rows = conn.execute(
                "SELECT * FROM monthly_report WHERE report_month=? ORDER BY channel",
                (month,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM monthly_report WHERE report_month=? AND channel=?",
                (month, channel),
            ).fetchall()

    items = [
        {
            "report_month": r["report_month"],
            "channel": r["channel"],
            "reminders_sent": r["reminders_sent"],
            "attributed_count": r["attributed_count"],
            "pairing_ids": [int(x) for x in r["pairing_ids"].split(",") if x],
        }
        for r in rows
    ]
    return MonthlyReportResponse(report_month=month, channel=channel, items=items)


@app.get("/v1/pairings", response_model=list[PairingItem])
def list_pairings(
    month: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    channel: str | None = Query(default=None),
    student_id: str | None = Query(default=None),
) -> list[PairingItem]:
    """配对明细查询（核对/调试用），同样只读预计算的 pairings 表。"""
    if channel is not None and channel not in config.CHANNELS:
        raise HTTPException(status_code=422, detail=f"channel 只能是 {config.CHANNELS} 之一")

    sql = "SELECT * FROM pairings WHERE 1=1"
    params: list = []
    if month is not None:
        sql += " AND report_month=?"
        params.append(month)
    if channel is not None:
        sql += " AND channel=?"
        params.append(channel)
    if student_id is not None:
        sql += " AND student_id=?"
        params.append(student_id)
    sql += " ORDER BY id"

    with get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [
        PairingItem(
            pairing_id=r["id"],
            student_id=r["student_id"],
            session_id=r["session_id"],
            reminder_record=r["reminder_record"],
            checkin_record=r["checkin_record"],
            reminder_ts=r["reminder_ts"],
            checkin_ts=r["checkin_ts"],
            channel=r["channel"],
            report_month=r["report_month"],
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# 按课次短信试发核查（版本化名单）
# ---------------------------------------------------------------------------

# 路径参数不使用内联正则转换器（Starlette 不支持嵌套量词花括号），
# 统一在这里做与 Pydantic 相同的记录号字符集校验
def _check_path_session_id(session_id: str) -> None:
    from .models import _check_id

    try:
        _check_id(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post(
    "/v1/verifications/{session_id}/versions",
    response_model=VerificationCreateResponse,
)
def create_verification(session_id: str, req: VerificationCreateRequest):
    """登记新版核查（building）：递增版号、UTC 窗（含起不含止）、学员名单。

    路径中的 session_id 必须与请求体一致；版号在课次内必须严格递增。
    此接口只写名单与版本元数据，不扫描短信记录。
    """
    _check_path_session_id(session_id)
    if session_id != req.session_id:
        raise HTTPException(
            status_code=422,
            detail="路径 session_id 与请求体 session_id 不一致",
        )
    try:
        info = verify_service.create_verification(req)
    except verify_service.VerificationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return VerificationCreateResponse(**info)


@app.post(
    "/v1/verifications/{session_id}/versions/{version}/compute",
    response_model=VerificationComputeResponse,
)
def compute_verification(session_id: str, version: int):
    """计算 building 版核查结果。

    窗内短信扫描在写事务外完成；扫描期间若有改报入库则自动重算（有界重试）。
    旧版结果与现行版不受影响，计算期间旧版仍可查询。
    """
    _check_path_session_id(session_id)
    if version <= 0:
        raise HTTPException(status_code=422, detail="version 必须为正整数")
    try:
        result = verify_service.compute_verification(session_id, version)
    except verify_service.VerificationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return VerificationComputeResponse(
        session_id=result["session_id"],
        version=result["version"],
        status=result["status"],
        data_seq=result["data_seq"],
        computed_at=result["computed_at"],
        missing_sms=result["missing_sms"],
        silent_records=result["silent_records"],
        outside_records=result["outside_records"],
    )


@app.post(
    "/v1/verifications/{session_id}/versions/{version}/activate",
    response_model=VerificationActivateResponse,
)
def activate_verification(session_id: str, version: int):
    """启用新版（换版）。

    启用前确认结果包含全部已入库变动（data_seq 对齐，否则先重算）；
    换版只在短写事务内改版本状态，不在写事务里重扫全课提醒。
    低版号不能覆盖已启用的高版号；失败保留现行名单。
    """
    _check_path_session_id(session_id)
    if version <= 0:
        raise HTTPException(status_code=422, detail="version 必须为正整数")
    try:
        info = verify_service.activate_verification(session_id, version)
    except verify_service.VerificationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return VerificationActivateResponse(**info)


@app.get(
    "/v1/verifications/{session_id}/result",
    response_model=VerificationResultResponse,
)
def current_verification_result(session_id: str):
    """查课次现行核查版结果；只读预计算表，不重扫原始日志。"""
    _check_path_session_id(session_id)
    try:
        result = verify_service.get_version_result(session_id)
    except verify_service.VerificationError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return VerificationResultResponse(**result)


@app.get(
    "/v1/verifications/{session_id}/versions/{version}/result",
    response_model=VerificationResultResponse,
)
def version_verification_result(session_id: str, version: int):
    """查指定版核查结果（含 building / 已取代的旧版），旧版结果永久保留。"""
    _check_path_session_id(session_id)
    if version <= 0:
        raise HTTPException(status_code=422, detail="version 必须为正整数")
    try:
        result = verify_service.get_version_result(session_id, version)
    except verify_service.VerificationError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return VerificationResultResponse(**result)


@app.get(
    "/v1/verifications/{session_id}/versions",
    response_model=list[VerificationVersionInfo],
)
def list_verification_versions(session_id: str):
    """列课次全部核查版与状态（供教务核对换版历史）。"""
    _check_path_session_id(session_id)
    return [VerificationVersionInfo(**v) for v in verify_service.list_versions(session_id)]

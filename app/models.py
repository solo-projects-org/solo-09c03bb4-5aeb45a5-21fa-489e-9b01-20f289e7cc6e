"""Pydantic 请求/响应模型与字段校验。"""
from __future__ import annotations

import re
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

RecordType = Literal["reminder", "checkin"]
Operation = Literal["insert", "update", "delete"]

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def _check_id(value: str) -> str:
    if not _ID_RE.match(value):
        raise ValueError("只允许 1-64 位字母、数字及 . _ : - 字符")
    return value


class BatchRecord(BaseModel):
    """批量补报/更正/撤销的单条指令。"""

    op: Operation
    record_type: RecordType
    record_id: str
    student_id: Optional[str] = Field(default=None, max_length=64)
    session_id: Optional[str] = Field(default=None, max_length=64)
    ts: Optional[int] = Field(default=None)
    channel: Optional[Literal["in_app", "sms"]] = None

    @field_validator("record_id", "student_id", "session_id")
    @classmethod
    def _validate_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        return _check_id(v)

    @field_validator("ts")
    @classmethod
    def _validate_ts(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < 0:
            raise ValueError("UTC 秒必须为非负整数")
        return v

    @model_validator(mode="after")
    def _validate_shape(self) -> "BatchRecord":
        if self.op == "delete":
            # 撤销只需定位记录号；record_type 仍要求提供以便校验类型一致性
            return self
        # insert / update 必须给全业务字段
        missing = [
            name
            for name in ("student_id", "session_id", "ts")
            if getattr(self, name) is None
        ]
        if missing:
            raise ValueError(f"{self.op} 操作缺少必填字段: {', '.join(missing)}")
        if self.record_type == "reminder":
            if self.channel is None:
                raise ValueError("reminder 记录必须带 channel")
        elif self.channel is not None:
            raise ValueError("checkin 记录不允许带 channel")
        return self


class BatchResponse(BaseModel):
    accepted: bool
    applied: int
    affected_student_sessions: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class PairingItem(BaseModel):
    pairing_id: int
    student_id: str
    session_id: str
    reminder_record: str
    checkin_record: str
    reminder_ts: int
    checkin_ts: int
    channel: str
    report_month: str


class MonthlyReportItem(BaseModel):
    report_month: str
    channel: str
    reminders_sent: int
    attributed_count: int
    pairing_ids: list[int]


class MonthlyReportResponse(BaseModel):
    report_month: str
    channel: Optional[str]
    items: list[MonthlyReportItem]


# ---------------------------------------------------------------------------
# 按课次短信核查
# ---------------------------------------------------------------------------

Group = Literal["sms", "silent"]


class RosterEntry(BaseModel):
    """名单条目：匿名学员号 + 分组（短信组 / 静默组）。"""

    student_id: str
    group: Group

    @field_validator("student_id")
    @classmethod
    def _validate_student(cls, v: str) -> str:
        return _check_id(v)


class VerificationCreateRequest(BaseModel):
    """创建核查版：递增版号 + UTC 窗（含起不含止）+ 匿名学员名单。"""

    session_id: str
    version: int = Field(gt=0)
    window_start: int = Field(ge=0)
    window_end: int = Field(ge=0)
    roster: list[RosterEntry]

    @field_validator("session_id")
    @classmethod
    def _validate_session(cls, v: str) -> str:
        return _check_id(v)

    @model_validator(mode="after")
    def _validate_shape(self) -> "VerificationCreateRequest":
        if self.window_end <= self.window_start:
            raise ValueError("window_end 必须严格大于 window_start（含起不含止）")
        seen: set[str] = set()
        dup: list[str] = []
        for entry in self.roster:
            if entry.student_id in seen:
                dup.append(entry.student_id)
            seen.add(entry.student_id)
        if dup:
            raise ValueError(f"名单中学员号重复: {sorted(set(dup))}")
        return self


class VerificationVersionInfo(BaseModel):
    session_id: str
    version: int
    status: str
    window_start: int
    window_end: int
    roster_count: int
    data_seq: Optional[int]
    computed_at: Optional[int]
    created_at: int


class VerificationCreateResponse(BaseModel):
    session_id: str
    version: int
    status: str
    roster_count: int
    next_step: str


class VerificationComputeResponse(BaseModel):
    session_id: str
    version: int
    status: str
    data_seq: int
    computed_at: int
    missing_sms: list[str]
    silent_records: list[str]
    outside_records: list[str]


class VerificationActivateResponse(BaseModel):
    session_id: str
    active_version: int
    data_seq: int
    computed_at: int
    previous_active_version: Optional[int]


class VerificationResultResponse(BaseModel):
    """核查结果：三个列表分开，全部读预计算表。"""

    session_id: str
    version: int
    status: str
    current_version: Optional[int]
    data_seq: Optional[int]
    window_start: int
    window_end: int
    missing_sms: list[str]          # 短信组未见发送记录的学员
    silent_records: list[str]       # 静默组的窗内短信记录号（误发）
    outside_records: list[str]      # 名单外的窗内短信记录号（误发）

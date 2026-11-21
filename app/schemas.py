"""Pydantic 请求 / 响应模型。"""
from __future__ import annotations

from enum import Enum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .time_utils import parse_epoch_second


class Role(str, Enum):
    """仪器主备角色。"""

    PRIMARY = "primary"
    BACKUP = "backup"


class IntervalIn(BaseModel):
    """读数 / 校准单登记的共同字段。"""

    model_config = ConfigDict(extra="forbid")

    point: Annotated[str, Field(min_length=1, max_length=128, description="测点编号")]
    role: Role = Field(description="主表 primary / 备表 backup")
    start: Annotated[object, Field(description="区间起点，UTC 整秒（闭）")]
    end: Annotated[object, Field(description="区间终点，UTC 整秒（开）")]

    @field_validator("start", "end")
    @classmethod
    def _validate_time(cls, value: object) -> int:
        # 校验阶段即转成纪元秒，服务层只处理整数。
        return parse_epoch_second(value)


class ReadingIn(IntervalIn):
    """读数登记请求；区间内声级恒定。"""

    db: Annotated[float, Field(description="区间内恒定分贝值 dB(A)")]


class CalibrationIn(IntervalIn):
    """校准单登记 / 修改请求。"""

    offset: Annotated[float, Field(description="校准偏移 dB，叠加到读数分贝上")]


class ReadingOut(BaseModel):
    number: str
    point: str
    role: Role
    start: str
    end: str
    db: float


class CalibrationOut(BaseModel):
    number: str
    point: str
    role: Role
    start: str
    end: str
    offset: float
    withdrawn: bool


class HourlyResultOut(BaseModel):
    point: str
    hour: str
    leq_db: float
    covered_seconds: int
    primary_seconds: int
    backup_seconds: int


class HourlyRangeOut(BaseModel):
    point: str
    start_hour: str
    end_hour: str
    hours: list[HourlyResultOut]


class BackgroundSwitchIn(BaseModel):
    """切换施工测点某 UTC 日期的背景点。"""

    model_config = ConfigDict(extra="forbid")

    background_point: Annotated[
        str, Field(min_length=1, max_length=128, description="作为背景点的测点编号")
    ]


class PointHourSnapshotOut(BaseModel):
    """背景核算中某一测点在该小时的单测点结果。"""

    leq_db: float | None
    covered_seconds: int
    primary_seconds: int
    backup_seconds: int


class BackgroundHourOut(BaseModel):
    hour: str
    construction: PointHourSnapshotOut
    background: PointHourSnapshotOut
    common_covered_seconds: int
    construction_common_leq_db: float | None
    background_common_leq_db: float | None
    estimated: bool
    leq_db: float | None
    reason: str | None


class BackgroundDayOut(BaseModel):
    construction_point: str
    day: str
    background_point: str
    hours: list[BackgroundHourOut]


class BackgroundSwitchOut(BaseModel):
    construction_point: str
    day: str
    background_point: str
    previous_background_point: str | None
    switched: bool


class MessageOut(BaseModel):
    detail: str

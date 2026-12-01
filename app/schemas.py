"""请求/响应模型。"""
from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field, field_validator


class FeatureIn(BaseModel):
    category: str = Field(..., min_length=1, examples=["color"])
    value: str = Field(..., min_length=1, examples=["black"])

    @field_validator("category", "value")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v


class ItemIn(BaseModel):
    description: str = Field(
        ..., min_length=1, description="失物描述（非核对特征，仅便于管理）",
        examples=["黑色双肩包"],
    )
    features: List[FeatureIn] = Field(
        ..., min_length=1, description="登记的全部分类特征（类别不可重复）",
    )

    @field_validator("description")
    @classmethod
    def _strip_desc(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v


class ClaimIn(BaseModel):
    claimant: str = Field(..., min_length=1, examples=["张三"])
    contact: Optional[str] = Field(None, examples=["13800000000"])
    note: Optional[str] = Field(None, examples=["上周三在售票厅遗失"])
    features: List[FeatureIn] = Field(
        default_factory=list, description="初次申报的特征，可留空，之后补报"
    )


class ClaimFeatureIn(BaseModel):
    features: List[FeatureIn] = Field(..., min_length=1)


class ReturnRequest(BaseModel):
    claim_id: int = Field(..., description="拟交还的认领 id")


class TakebackRequest(BaseModel):
    return_id: int = Field(..., description="原交还号（returns 记录 id），凭此登记收回")
    note: Optional[str] = Field(None, examples=["失主退回车站，重新开放认领"])


class FeatureView(BaseModel):
    category: str
    value: str
    ever_published: bool
    is_public: bool


class PublicFeatureView(BaseModel):
    category: str
    value: str


class ClaimFeatureView(BaseModel):
    category: str
    value: str


class ClaimView(BaseModel):
    id: int
    item_id: int
    claimant: str
    contact: Optional[str]
    note: Optional[str]
    created_at: str
    round: int = Field(description="认领所属轮次；失物收回后旧轮次的认领不能再办理")
    is_current_round: bool = Field(description="是否属于失物当前轮次（旧认领为 false）")
    features: List[ClaimFeatureView]
    matched_never_published: int
    return_eligible: bool
    required_matches: int


class ItemView(BaseModel):
    id: int
    description: str
    registered_at: str
    returned_at: Optional[str]
    round: int = Field(description="当前认领轮次，初始为 1，每收回一次加 1")
    is_open_for_claims: bool = Field(description="是否处于可认领/可交还状态")
    public_features: List[PublicFeatureView]


class ItemDetailView(ItemView):
    """保管员视角：含全部特征的公开状态。"""

    all_features: List[FeatureView]
    claims: List[ClaimView]
    returns: List["ReturnView"] = Field(default_factory=list, description="历次交还记录")
    takebacks: List["TakebackView"] = Field(default_factory=list, description="历次收回记录")


class AnnouncementView(BaseModel):
    id: int
    description: str
    registered_at: str
    returned_at: Optional[str]
    public_features: List[PublicFeatureView]


class ReturnView(BaseModel):
    return_id: int
    item_id: int
    claim_id: int
    claimant: str
    matched_count: int
    required_count: int
    returned_at: str
    round: int = Field(description="该次交还所属轮次")
    replayed: bool = Field(
        description="True 表示重报命中既有记录、返回的是原回执，未改变任何现状"
    )


class TakebackView(BaseModel):
    takeback_id: int
    return_id: int = Field(description="被收回的原交还号")
    item_id: int
    taken_back_at: str
    reopened_round: int = Field(description="收回后重新开放的轮次")
    note: Optional[str]
    replayed: bool = Field(
        description="True 表示同一交还号重复登记，返回首次收回记录，不重开认领"
    )


# 前向引用的视图在模块加载后补全
ItemDetailView.model_rebuild()

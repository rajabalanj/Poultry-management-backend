from typing import Optional
from pydantic import BaseModel, validator
from datetime import date
from decimal import Decimal

class BatchBase(BaseModel):
    age: Decimal
    opening_count: int
    batch_no: str
    shed_id: int
    date: date
    performance_standard_source: Optional[str] = None

    @validator('opening_count')
    def validate_opening_count(cls, v):
        if v < 0:
            raise ValueError('Opening count must be greater than or equal to 0')
        return v

    @validator('age')
    def validate_age(cls, v):
        if v < Decimal('0.1'):
            raise ValueError('Age must be 0.1 or greater')
        return v

    @validator('performance_standard_source', pre=True)
    def validate_performance_standard_source(cls, v):
        if v is None or v == "":
            return None
        v_clean = str(v).strip().lower()
        if v_clean not in ('bovans', 'bv300', 'highline'):
            raise ValueError("Performance standard must be 'bovans', 'bv300', or 'highline'")
        return v_clean

class BatchCreate(BatchBase):
    pass

class Batch(BaseModel):
    id: int
    age: Decimal
    opening_count: int
    batch_no: str
    date: date
    tenant_id: Optional[str] = None
    batch_type: Optional[str] = None
    performance_standard_source: Optional[str] = None

    class Config:
        from_attributes = True

class ShedInfo(BaseModel):
    id: int
    shed_no: str

class BatchResponse(Batch):
    current_shed: Optional[ShedInfo] = None
    is_active: Optional[bool] = None

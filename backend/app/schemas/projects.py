from pydantic import BaseModel, field_validator
from uuid import UUID
from datetime import datetime
from typing import List, Optional

class ProjectCreate(BaseModel):
    name: str

class TemplateRequest(BaseModel):
    template_id: str

class TemplateResponse(BaseModel):
    project_id: UUID
    sheet_id: UUID
    project_name: str
    existed: bool  # True if a project with that name already existed

    class Config:
        from_attributes = True

class SheetSummary(BaseModel):
    id: UUID
    file_id: Optional[UUID] = None   # nullable — sheets created by AI have no file
    name: str
    created_at: datetime
    
    class Config:
        from_attributes = True

class FileSummary(BaseModel):
    id: UUID
    original_filename: str
    parse_status: str
    table_metadata: Optional[list] = None   # table preview data for the select-tables modal
    created_at: datetime
    
    class Config:
        from_attributes = True

class ProjectResponse(BaseModel):
    id: UUID
    name: str
    created_at: datetime
    updated_at: datetime
    sheets: List[SheetSummary] = []
    files: List[FileSummary] = []

    @field_validator("sheets", mode="before")
    @classmethod
    def _drop_staging_sheets(cls, v):
        # A workflow run's staging sheet lives in the project so it is purged
        # with it, but it is not something the user created or should browse to.
        return [s for s in (v or []) if not getattr(s, "hidden", False)]

    class Config:
        from_attributes = True

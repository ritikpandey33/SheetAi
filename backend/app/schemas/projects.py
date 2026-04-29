from pydantic import BaseModel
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
    
    class Config:
        from_attributes = True

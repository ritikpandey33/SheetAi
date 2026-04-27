from pydantic import BaseModel
from uuid import UUID
from datetime import datetime
from typing import List, Optional

class ProjectCreate(BaseModel):
    name: str

class SheetSummary(BaseModel):
    id: UUID
    file_id: UUID
    name: str
    created_at: datetime
    
    class Config:
        from_attributes = True

class FileSummary(BaseModel):
    id: UUID
    original_filename: str
    parse_status: str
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

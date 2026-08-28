from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload
from typing import List
from uuid import UUID, uuid4

from app.db.session import get_db
from app.db.cleanup import purge_project
from app.db.models import Project, Sheet, User
from app.schemas.projects import ProjectCreate, ProjectResponse, TemplateRequest, TemplateResponse
from app.dependencies import get_current_user
from app.templates.definitions import TEMPLATES, build_template_sheet_data
from app.files.base_sheet import base_from_univer

router = APIRouter()

@router.post("/from-template", response_model=TemplateResponse, status_code=status.HTTP_200_OK)
async def create_from_template(
    body: TemplateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Create a project + pre-filled sheet from a template.
    If a project with the same name already exists, return existed=True
    and the first sheet's id from that project.
    """
    template = TEMPLATES.get(body.template_id)
    if not template:
        raise HTTPException(status_code=400, detail=f"Unknown template: {body.template_id}")

    project_name = template["name"]

    # Check if project with same name already exists for this user
    existing_result = await db.execute(
        select(Project)
        .options(selectinload(Project.sheets))
        .where(Project.user_id == current_user.id, Project.name == project_name)
    )
    existing_project = existing_result.scalars().first()

    if existing_project:
        # Return the first sheet in the project (if any)
        first_sheet = existing_project.sheets[0] if existing_project.sheets else None
        if not first_sheet:
            # Edge case: project exists but has no sheets — create one
            sheet_data = build_template_sheet_data(body.template_id)
            sheet_id = uuid4()
            base = await base_from_univer(sheet_id, {"sheets": [sheet_data]})
            first_sheet = Sheet(
                id=sheet_id,
                project_id=existing_project.id,
                user_id=current_user.id,
                name=project_name,
                base_file_url=base["base_file_url"],
                base_row_count=base["row_count"],
                base_col_schema=base["columns"],
                row_count=base["row_count"],
                col_count=len(base["columns"]),
            )
            db.add(first_sheet)
            await db.commit()
            await db.refresh(first_sheet)

        return TemplateResponse(
            project_id=existing_project.id,
            sheet_id=first_sheet.id,
            project_name=project_name,
            existed=True,
        )

    # Create new project
    new_project = Project(name=project_name, user_id=current_user.id)
    db.add(new_project)
    await db.flush()  # Get the ID without committing yet

    # Create pre-filled sheet
    sheet_data = build_template_sheet_data(body.template_id)
    sheet_id = uuid4()
    base = await base_from_univer(sheet_id, {"sheets": [sheet_data]})
    new_sheet = Sheet(
        id=sheet_id,
        project_id=new_project.id,
        user_id=current_user.id,
        name=project_name,
        base_file_url=base["base_file_url"],
        base_row_count=base["row_count"],
        base_col_schema=base["columns"],
        row_count=base["row_count"],
        col_count=len(base["columns"]),
    )
    db.add(new_sheet)
    await db.commit()
    await db.refresh(new_sheet)

    return TemplateResponse(
        project_id=new_project.id,
        sheet_id=new_sheet.id,
        project_name=project_name,
        existed=False,
    )


@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
async def create_project(
    project_in: ProjectCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    new_project = Project(
        name=project_in.name,
        user_id=current_user.id
    )
    db.add(new_project)
    await db.commit()
    await db.refresh(new_project)
    # Build the response explicitly: returning the ORM object would make
    # Pydantic touch .sheets/.files, which lazy-load AFTER the commit and
    # raise MissingGreenlet under async SQLAlchemy — a 500 on a project that
    # was in fact created. A brand-new project has no sheets or files.
    return ProjectResponse(
        id=new_project.id,
        name=new_project.name,
        created_at=new_project.created_at,
        updated_at=new_project.updated_at,
        sheets=[],
        files=[],
    )


@router.get("", response_model=List[ProjectResponse])
async def read_projects(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Project)
        .options(selectinload(Project.sheets), selectinload(Project.files))
        .where(Project.user_id == current_user.id)
        .order_by(Project.created_at.desc())
    )
    return result.scalars().all()

@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    project_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Project).where(Project.id == project_id, Project.user_id == current_user.id)
    )
    project = result.scalars().first()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # Not db.delete(project): the relationships carry no cascade, so that left
    # every sheet, delta and base file behind — and in an async session the
    # cascade load raises MissingGreenlet before it gets that far.
    await purge_project(db, project)
    await db.commit()


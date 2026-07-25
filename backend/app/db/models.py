import uuid
from datetime import datetime
from sqlalchemy import Column, String, DateTime, ForeignKey, Integer, JSON
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from .session import Base

def generate_uuid():
    return str(uuid.uuid4())

class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email = Column(String, unique=True, nullable=False)
    password_hash = Column(String, nullable=False)
    name = Column(String, nullable=True)
    plan = Column(String, default="free")
    created_at = Column(DateTime, default=datetime.utcnow)

    projects = relationship("Project", back_populates="user")

class Project(Base):
    __tablename__ = "projects"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), index=True)
    name = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User", back_populates="projects")
    files = relationship("File", back_populates="project")
    sheets = relationship("Sheet", back_populates="project")

class File(Base):
    __tablename__ = "files"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id"), index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    original_filename = Column(String, nullable=False)
    file_type = Column(String, nullable=True) # pdf | image | xlsx | csv
    storage_url = Column(String, nullable=False)
    parse_status = Column(String, default="pending") # pending | processing | tables_ready | done | failed
    parsed_content = Column(String, nullable=True)  # Raw markdown from LlamaParse
    table_metadata = Column(JSONB, nullable=True)    # Detected table preview info
    created_at = Column(DateTime, default=datetime.utcnow)

    project = relationship("Project", back_populates="files")

class Sheet(Base):
    __tablename__ = "sheets"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    file_id = Column(UUID(as_uuid=True), ForeignKey("files.id"), index=True)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id"))
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    name = Column(String, nullable=True)
    # Legacy whole-document blob. NULL for storage_mode="base_file" sheets —
    # that path never builds a whole-workbook JSON (it is what made 100k-row
    # imports die). Kept for existing "blob" sheets, which are untouched.
    sheet_data = Column(JSONB, nullable=True) # entire Univer state (blob mode only)
    row_count = Column(Integer, nullable=True)
    col_count = Column(Integer, nullable=True)

    # ── Base-file storage (the columnar truth model) ──────────────────────
    # "blob"      = legacy: the whole Univer document lives in sheet_data.
    # "base_file" = new: values live in a columnar Parquet base file keyed by
    #               a stable __rowid; DuckDB reads it; Univer renders a window.
    # Every read path branches on this, so both modes coexist and no existing
    # sheet changes behavior.
    storage_mode = Column(String, nullable=False, server_default="blob")
    base_file_url = Column(String, nullable=True)   # opaque; see files/base_store.py
    base_row_count = Column(Integer, nullable=True) # declared grid height for the renderer
    # Ordered user columns: [{name, source_index}] — excludes __rowid. Lets the
    # client declare headers/rowCount without opening the base file.
    base_col_schema = Column(JSONB, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    project = relationship("Project", back_populates="sheets")

class ChatSession(Base):
    __tablename__ = "chat_sessions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id = Column(UUID(as_uuid=True), ForeignKey("projects.id"), index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    sheet_id = Column(UUID(as_uuid=True), ForeignKey("sheets.id"), nullable=True)
    type = Column(String, default="sheet") # sheet | analytics
    title = Column(String, nullable=True)
    # Snapshot of sheet headers/row_count at session creation time.
    # Costs nothing now — enables RAG context filtering later.
    sheet_context_snapshot = Column(JSONB, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    messages = relationship("ChatMessage", back_populates="session")

class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id = Column(UUID(as_uuid=True), ForeignKey("chat_sessions.id"), index=True)
    role = Column(String, nullable=False) # user | assistant
    content = Column(String, nullable=True)
    actions_json = Column(JSONB, nullable=True)
    file_references = Column(JSONB, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    session = relationship("ChatSession", back_populates="messages")
    version = relationship("SheetVersion", back_populates="message", uselist=False)


class SheetVersion(Base):
    """Point-in-time snapshot of sheet_data taken BEFORE an AI action executes.
    Used for the 'Undo to this point' feature.
    Max 50 versions per sheet are kept; older ones are cleaned up by a background job.
    """
    __tablename__ = "sheet_versions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sheet_id = Column(UUID(as_uuid=True), ForeignKey("sheets.id"), index=True)
    # Which AI message triggered this snapshot (the assistant message that followed)
    message_id = Column(UUID(as_uuid=True), ForeignKey("chat_messages.id"), nullable=True)
    # The state BEFORE the action ran. Either the full Univer sheet_data
    # JSON (legacy rows + every ~10th checkpoint) or a delta payload marked
    # {"__kind": "delta", ...} — see app/db/sheet_delta.py. Always read it
    # through version_utils.materialize_version, never directly.
    sheet_data = Column(JSONB, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    message = relationship("ChatMessage", back_populates="version")

class SheetDelta(Base):
    """Append-only change log for base-file sheets — the writable half of the
    truth model. The base Parquet is immutable; every edit is one delta appended
    here, and truth = base + deltas replayed in `seq` order.

    Undo is trivial and needs no stored "before" state: the base never changes,
    so reverting = dropping the last delta(s) and replaying base + the rest.

    `batch_id` groups deltas produced by ONE operation (and, later, one agentic
    cleaning run) so undo reverts the whole operation as a unit while individual
    steps stay inspectable.
    """
    __tablename__ = "sheet_deltas"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sheet_id = Column(UUID(as_uuid=True), ForeignKey("sheets.id"), index=True, nullable=False)
    # Per-sheet monotonic order. Defines the replay sequence.
    seq = Column(Integer, nullable=False)
    # Groups deltas from one operation; undo operates on a batch.
    batch_id = Column(UUID(as_uuid=True), nullable=False)
    op = Column(String, nullable=False)  # update | delete | insert
    # Forward change only (base is immutable, so no "before" needed):
    #   delete: {"rowids": [..]}
    #   update: {"column": <raw base col>, "rowids": [..], "values": [..]}
    #   insert: {"columns": [..], "rows": [[rowid, ..], ..]}
    payload = Column(JSONB, nullable=False)
    # Human-readable, shown to the user (e.g. "Set Priority = 'X' on 4,000 rows").
    summary = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Export(Base):
    __tablename__ = "exports"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sheet_id = Column(UUID(as_uuid=True), ForeignKey("sheets.id"))
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    format = Column(String, nullable=False) # xlsx | csv
    storage_url = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

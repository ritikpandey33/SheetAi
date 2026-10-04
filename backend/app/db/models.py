import uuid
from datetime import datetime
from sqlalchemy import Boolean, Column, String, DateTime, ForeignKey, Integer, JSON, UniqueConstraint, text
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
    row_count = Column(Integer, nullable=True)
    col_count = Column(Integer, nullable=True)

    # ── Base-file storage (the columnar truth model) ──────────────────────
    # Values live in a columnar Parquet base file keyed by a stable __rowid;
    # DuckDB reads it, Univer renders a window, and every change is an appended
    # delta. This is the ONLY storage model — the legacy whole-document JSONB
    # blob (`sheet_data` + `storage_mode`) was deleted on 2026-08-26 (D22).
    base_file_url = Column(String, nullable=True)   # opaque; see files/base_store.py
    base_row_count = Column(Integer, nullable=True) # declared grid height for the renderer
    # Ordered user columns: [{name, source_index}] — excludes __rowid. Lets the
    # client declare headers/rowCount without opening the base file.
    base_col_schema = Column(JSONB, nullable=True)

    # Presentation, as RULES rather than per-cell styling: [{action, params}].
    # Formatting is not in the data, and the grid repaints a ~50-row band as you
    # scroll — so a rule is re-evaluated against whatever is on screen, while a
    # per-cell format would have to be stored for all 100k rows and would vanish
    # on the next repaint. Same principle as a delta storing the statement
    # instead of the values it produces.
    format_rules = Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))

    # A workflow run's STAGING sheet: the incoming file, held as an ordinary
    # sheet so cleaning, checking and undo need no second engine. Hidden from
    # the project's sheet list, but openable by id — it is where the user fixes
    # the rows a rule held back.
    hidden = Column(Boolean, nullable=False, server_default=text("false"))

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
    op = Column(String, nullable=False)  # update | delete | insert | sql | insert_file | ...
    # Forward change only (base is immutable, so no "before" needed):
    #   delete: {"rowids": [..]}
    #   update: {"column": <raw base col>, "rowids": [..], "values": [..]}
    #   insert: {"columns": [..], "rows": [[rowid, ..], ..]}
    #   sql: {"sql": <one UPDATE/DELETE/INSERT/ALTER on base_raw>}
    #   insert_file: {"url": <Parquet of rows in this sheet's columns>, "rows": n}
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


class SheetAttachment(Base):
    """A SECOND table attached to a sheet, for lookups and joins.

    "Add this vendor list to my sheet" is not one job but two: sometimes it
    means append rows, and sometimes it means *bring another table alongside*
    so the AI can match against it. The second is what this is for — the
    attachment becomes a queryable table in the same DuckDB connection as
    `sheet`, so the model can JOIN it without any new machinery.

    Deliberately READ-ONLY: there is no delta log here. The sheet is the thing
    being edited; an attachment is reference data. A user who wants to edit one
    uploads it as its own sheet, which is a workflow that already exists.
    """
    __tablename__ = "sheet_attachments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sheet_id = Column(UUID(as_uuid=True), ForeignKey("sheets.id"), index=True, nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    # The identifier the MODEL writes in SQL. Derived from the filename and
    # deduplicated per sheet, because a name collision would silently shadow
    # one table with another.
    table_name = Column(String, nullable=False)
    original_filename = Column(String, nullable=False)
    base_file_url = Column(String, nullable=False)   # Parquet, same store as sheets
    col_schema = Column(JSONB, nullable=True)
    row_count = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Workflow(Base):
    """A saved cleaning sequence, replayable on next month's file.

    Just the SQL statements from a sheet's delta log, in order. That is the
    whole idea and the reason it is cheap: since D22 every data change is
    already a stored statement, so a workflow is a NAME for a slice of the log
    rather than a new kind of thing.

    Not linked to the sheet it came from by foreign key on purpose — deleting
    the sheet you built a workflow from must not delete the workflow. The
    source id is kept for provenance only.

    Two kinds share this table. `replay` is the original: the steps, run on a
    sheet the user picks. `pipeline` adds what happens around them — a file
    arrives, is staged, cleaned by the same steps, checked against `rules`, and
    landed in the `targets` in their own column layout.
    """
    __tablename__ = "workflows"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), index=True)
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    # [{sql, purpose, columns}, ...] in execution order.
    steps = Column(JSONB, nullable=False)
    # Provenance, not a relationship. May point at a deleted sheet.
    source_sheet_id = Column(UUID(as_uuid=True), nullable=True)
    source_sheet_name = Column(String, nullable=True)
    run_count = Column(Integer, nullable=False, server_default=text("0"))

    kind = Column(String, nullable=False, server_default=text("'replay'"))  # replay | pipeline
    # [{id, name, text, predicate_sql, severity: block|warn}]. `text` is what
    # the user asked for; `predicate_sql` is what runs, with no model in the loop.
    rules = Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    # [{sheet_id, mapping: {target col: SQL over `staging s`}, route_where,
    #   dedupe_key: [target cols]}]
    targets = Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    # False = every run waits for the user to look at the counts and land it.
    auto_land = Column(Boolean, nullable=False, server_default=text("false"))
    # What the workflow is told about the files it receives. Today
    # {instructions}: free text handed to the model when a DOCUMENT (PDF,
    # image) has to be read into the target's columns.
    source = Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class WorkflowRun(Base):
    """One file going through a pipeline workflow.

    `staging_sheet_id` is provenance, not a foreign key, for the same reason as
    `Workflow.source_sheet_id`: the staging sheet lives in a project and is
    purged with it, and that must not be blocked by, or cascade into, the run's
    history.
    """
    __tablename__ = "workflow_runs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workflow_id = Column(UUID(as_uuid=True), ForeignKey("workflows.id"), index=True, nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), index=True)
    # staged -> ready -> landed | needs_review ; failed ; undone
    status = Column(String, nullable=False)
    source_filename = Column(String, nullable=True)
    staging_sheet_id = Column(UUID(as_uuid=True), nullable=True)
    # Measured, never estimated: rows in, per-step counts, per-rule failures,
    # and per target what was routed / held / skipped as duplicate / landed.
    report = Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    # [{sheet_id, batch_id, url, rows}] — what undo has to take back.
    landed = Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    error = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)
    # Set when the file arrived as an email attachment. Provenance only.
    inbound_message_id = Column(UUID(as_uuid=True), nullable=True)


class InboundMessage(Base):
    """An email that arrived at a workflow's address, kept BEFORE anything is
    done with it.

    Every message is recorded — including one from a sender nobody allowed,
    or one with nothing usable attached — because "the email never showed up"
    is otherwise impossible to answer. Each attachment's bytes are stored too,
    so one that was held or skipped can be processed later without asking the
    sender to send it again.
    """
    __tablename__ = "inbound_messages"
    # One record per workflow that received the email: a sender can be on
    # several workflows, in several accounts, and each gets its own copy.
    __table_args__ = (
        UniqueConstraint("message_id", "workflow_id", name="uq_inbound_message_per_workflow"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), index=True, nullable=True)
    # Provenance, not a foreign key: deleting a workflow deletes its messages
    # explicitly (api/workflows.py), and an unknown address has no workflow.
    workflow_id = Column(UUID(as_uuid=True), index=True, nullable=True)
    # The email's own Message-ID. Unique together with the workflow, so polling
    # the same message twice (a crash between processing and labelling it)
    # cannot run it twice in the same workflow.
    message_id = Column(String, nullable=False, index=True)
    from_addr = Column(String, nullable=True)
    to_addr = Column(String, nullable=True)
    subject = Column(String, nullable=True)
    body_text = Column(String, nullable=True)
    received_at = Column(DateTime, nullable=True)
    # processed | unknown_sender | no_workflow | no_attachments | failed
    status = Column(String, nullable=False)
    # [{index, filename, content_type, size, sha256, url, outcome, reason, run_id}]
    #   outcome: run | skipped | unsure | duplicate | ignored | failed
    attachments = Column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    error = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

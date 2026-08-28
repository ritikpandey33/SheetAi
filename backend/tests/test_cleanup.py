"""Deleting a file / project has to take everything with it.

Two failure modes, both silent, both tested here:

  * a child table is forgotten, so deltas and chat rows outlive their sheet and
    the base Parquet leaks disk forever
  * the DuckDB caches still hold the Parquet open when we remove it — which on
    Windows is not a leak, it's a PermissionError

The second one is exercised for real (open connection, then delete). The first
is checked STRUCTURALLY against the model metadata, so adding a new table that
references sheets/files/projects fails this test until the purge is updated —
which is the only way this stays correct as the schema grows.
"""
import os

import pytest

import app.ai.projection as P
import app.files.base_reader as BR
from app.db import cleanup
from app.db.models import Base
from app.files.base_store import get_base_file_store
from app.files.ingest import ingest_rows_to_base


# ── The cache/handle problem (exercised for real) ────────────────────────────

@pytest.fixture
def base_url(tmp_path, monkeypatch):
    store = get_base_file_store()
    monkeypatch.setattr(store, "root", str(tmp_path))
    dest = tmp_path / "b.parquet"
    ingest_rows_to_base(["City"], [["paris"], ["london"]], str(dest))
    url = store.put(str(dest), "b.parquet")
    P._base_cache.clear()
    BR._cache.clear()
    yield url
    P._base_cache.clear()
    BR._cache.clear()


def test_base_file_is_removed_while_duckdb_holds_it_open(base_url):
    """The whole point of evicting first.

    Both caches are warmed — which is the normal state for any sheet the user
    has actually looked at — and the file is deleted anyway. Remove the
    eviction and this fails outright on Windows rather than leaking quietly.
    """
    P.get_base_projection(base_url, ["City"], "S", [])
    BR.read_window(base_url, [], 0, 10)
    assert base_url in P._base_cache and base_url in BR._cache

    path = get_base_file_store().readable_path(base_url)
    assert os.path.exists(path)

    cleanup.release_base_file(base_url)

    assert not os.path.exists(path)
    assert base_url not in P._base_cache
    assert base_url not in BR._cache


def test_releasing_twice_is_not_an_error(base_url):
    """Delete is retried after a partial failure often enough that the second
    call must be a no-op, not a crash."""
    cleanup.release_base_file(base_url)
    cleanup.release_base_file(base_url)
    cleanup.release_base_file(None)


def test_a_stale_url_does_not_raise(tmp_path, monkeypatch):
    """A base file already gone (manual cleanup, a failed upload) must not stop
    the user deleting the row that points at it."""
    monkeypatch.setattr(get_base_file_store(), "root", str(tmp_path))
    cleanup.release_base_file("local://never-existed.parquet")


def test_missing_upload_does_not_raise(tmp_path):
    cleanup.release_upload(str(tmp_path / "gone.csv"))
    cleanup.release_upload(None)


def test_upload_is_removed(tmp_path):
    f = tmp_path / "raw.csv"
    f.write_text("a,b\n1,2\n", encoding="utf-8")
    cleanup.release_upload(str(f))
    assert not f.exists()


# ── The forgotten-table problem (checked structurally) ───────────────────────

def _tables_referencing(target: str) -> set[str]:
    """Tables with a foreign key pointing at `target`."""
    out = set()
    for table in Base.metadata.tables.values():
        for fk in table.foreign_keys:
            if fk.column.table.name == target:
                out.add(table.name)
    return out


def _deleted_tables(func) -> set[str]:
    """Table names appearing in a `delete(Model)` inside `func`'s source."""
    import ast
    import inspect
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    models = {
        cls.__name__: cls.__tablename__
        for cls in Base.registry._class_registry.values()
        if hasattr(cls, "__tablename__")
    }
    out = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "delete"
            and node.args
            and isinstance(node.args[0], ast.Name)
        ):
            name = models.get(node.args[0].id)
            if name:
                out.add(name)
    return out


def test_every_child_of_sheets_is_deleted_with_the_sheet():
    """Add a table that references sheets and this fails until purge_sheets
    handles it — which is the point. A forgotten child is invisible: the rows
    just accumulate where no query will ever reach them again."""
    children = _tables_referencing("sheets")
    handled = _deleted_tables(cleanup.purge_sheets)
    # chat_sessions is reached through sheet_id, and its messages with it.
    assert children <= handled, f"purge_sheets ignores {sorted(children - handled)}"
    assert "chat_messages" in handled, "chat messages would outlive their session"


def test_every_child_of_projects_is_deleted_with_the_project():
    children = _tables_referencing("projects")
    handled = _deleted_tables(cleanup.purge_project) | _deleted_tables(cleanup.purge_sheets)
    assert children <= handled, f"purge_project ignores {sorted(children - handled)}"


def test_sheets_are_purged_before_the_file_row():
    """Order is not cosmetic — the sheet's foreign key would reject it."""
    import inspect

    src = inspect.getsource(cleanup.purge_file)
    assert src.index("purge_sheets") < src.index("delete(File)")


def test_purge_does_not_use_orm_cascade():
    """`db.delete(obj)` makes SQLAlchemy lazy-load children to cascade, which
    raises MissingGreenlet in an async session. Bulk DELETE statements never
    load anything."""
    import inspect

    for func in (cleanup.purge_sheets, cleanup.purge_file, cleanup.purge_project):
        assert "db.delete(" not in inspect.getsource(func)

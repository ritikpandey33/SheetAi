"""Every `Sheet(...)` construction in the API must match the model.

This exists because of a real bug: `storage_mode="base_file"` was added to all
five creation sites, the column was later dropped from the model, and the kwarg
was left behind. Nothing caught it — the unit tests never construct a Sheet, and
the endpoints have no coverage — so every upload died with
`TypeError: 'storage_mode' is an invalid keyword argument for Sheet`
the first time the app was actually run.

The guard is deliberately static: it reads the keyword arguments out of the
source of every `Sheet(...)` call and checks them against the mapped columns.
That catches the whole class (a kwarg outliving its column, or a typo) without
needing a database, a request, or a fixture per endpoint.
"""
import ast
import pathlib

import pytest

from app.db.models import Sheet

API_DIR = pathlib.Path(__file__).resolve().parents[1] / "app" / "api"


def _sheet_constructions():
    """(file, lineno, {kwarg names}) for every `Sheet(...)` call under app/api."""
    out = []
    for path in sorted(API_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "Sheet"
            ):
                names = {kw.arg for kw in node.keywords if kw.arg is not None}
                out.append((path.name, node.lineno, names))
    return out


def test_the_creation_sites_are_actually_found():
    """A guard that silently matches nothing is worse than no guard."""
    found = _sheet_constructions()
    assert len(found) >= 5, f"expected every creation site, found {found}"


@pytest.mark.parametrize(
    "filename,lineno,kwargs",
    [pytest.param(*c, id=f"{c[0]}:{c[1]}") for c in _sheet_constructions()],
)
def test_sheet_construction_kwargs_exist_on_the_model(filename, lineno, kwargs):
    valid = set(Sheet.__mapper__.attrs.keys())
    unknown = kwargs - valid
    assert not unknown, (
        f"{filename}:{lineno} passes {sorted(unknown)} to Sheet(), which the "
        f"model does not define. Valid: {sorted(valid)}"
    )


def test_the_blob_columns_are_really_gone():
    """If either comes back, the storage model has regressed to two modes."""
    attrs = set(Sheet.__mapper__.attrs.keys())
    assert "sheet_data" not in attrs
    assert "storage_mode" not in attrs


def test_a_sheet_still_needs_a_base_file_url():
    """The one field the whole read path depends on."""
    assert "base_file_url" in Sheet.__mapper__.attrs.keys()

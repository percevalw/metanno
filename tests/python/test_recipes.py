import asyncio
from types import SimpleNamespace

import pytest

from metanno.viewer.config import ViewConfig
from metanno.viewer.explorer_kernel import create_source_view
from metanno.viewer.query_worker import SourceQueryWorker
from metanno.viewer.recipes import load_recipes, load_views
from metanno.viewer.source_provider import SourceDataFrameProvider


def test_view_opener_renders_plain_store_with_explicit_recipe(tmp_path, monkeypatch):
    from pret import DataFrame, create_store

    from metanno import view_opener
    from metanno.viewer.view_opener import MIMETYPE, rendered_views

    recipes = tmp_path / "metanno-home" / "recipes"
    recipes.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    (recipes / "summary.py").write_text(
        "from pret import component\nfrom pret.react import div\n\n"
        "@component\ndef main(store):\n"
        "    return div(store['title'])\n"
    )
    store = create_store({"title": "Planner summary"}, sync=True)
    with pytest.raises(ValueError, match="requires view"):
        view_opener(store)
    output = view_opener(store, view="summary")
    assert output._repr_mimebundle_()[MIMETYPE]["choices"] == ["summary"]
    rendered = output.render("summary", {}, {})
    assert rendered["read_only"]
    assert rendered_views.pop(rendered["view_ref"]) is not None

    rows = create_store({"rows": DataFrame([{"id": 1}]), "tags": DataFrame([{"id": 2}]), "title": "Two"}, sync=True)
    opener = view_opener(rows)
    assert opener.view == "table"
    # The table view and the project recipes are offered, the table view for any Store with a DataFrame
    assert opener.choices() == ["table", "summary"]
    # The table view renders a Store with several DataFrames, each in its own tab
    assert rendered_views.pop(opener.render("table", {}, {})["view_ref"]) is not None


def test_cell_rerun_releases_openers_without_open_tabs(tmp_path, monkeypatch):
    import IPython
    from pret import DataFrame, create_store

    from metanno import view_opener
    from metanno.viewer.view_opener import view_openers

    shell = SimpleNamespace(parent_header={})
    monkeypatch.setattr(IPython, "get_ipython", lambda: shell)
    monkeypatch.chdir(tmp_path)
    store = create_store({"rows": DataFrame([{"id": 1}])}, sync=True)

    def run_cell(execution):
        shell.parent_header = {"header": {"msg_id": execution}, "metadata": {"cellId": "cell"}}
        opener = view_opener(store)
        opener._repr_mimebundle_()
        return opener

    first = run_cell("run-1")
    view_ref = first.render("table", {}, {})["view_ref"]
    run_cell("run-2")
    assert first.id in view_openers
    first.views.discard(view_ref)
    run_cell("run-3")
    assert first.id not in view_openers


def test_confit_recipe_and_saved_view_discovery(tmp_path):
    # Recipes are in the recipes folder and saved views in the views folder
    views_path = tmp_path / "views"
    views_path.mkdir()
    (tmp_path / "recipes").mkdir()
    (tmp_path / "recipes" / "documents.py").write_text(
        "def main(store, title: str = 'Documents'):\n    return store, title\n",
        encoding="utf-8",
    )
    (views_path / "review.yml").write_text(
        "recipe: documents\n"
        "tables:\n"
        "  todos:\n"
        "    source: planner\n"
        "    table: todos\n"
        "parameters:\n"
        "  title: Review todos\n"
        "root: todos\n",
        encoding="utf-8",
    )

    # A metanno-home made before the recipes folder keeps recipes in views, the recipes folder wins on a name clash
    (views_path / "documents.py").write_text("def main(store):\n    return 'old'\n", encoding="utf-8")
    (views_path / "older.py").write_text("def main(store):\n    return 'older'\n", encoding="utf-8")
    recipes = load_recipes(tmp_path)
    store = object()
    assert recipes["older"](store=store) == "older"

    assert recipes["documents"](store=store, title="Todos") == (
        store,
        "Todos",
    )
    assert [view.model_dump(exclude_defaults=True) for view in load_views(views_path)] == [
        {
            "name": "review",
            "tables": {"todos": {"source": "planner", "table": "todos"}},
            "recipe": "documents",
            "parameters": {"title": "Review todos"},
            "root": "todos",
        }
    ]
    # A recipe entrypoint receives the Store
    (tmp_path / "recipes" / "related.py").write_text("def main(table):\n    return table\n", encoding="utf-8")
    assert "main(store" in load_recipes(tmp_path).errors["related"]


def test_recipe_failing_to_load_keeps_the_others(tmp_path):
    """
    A recipe needing a module of another version only loses that recipe, and opening it gives the reason
    """
    from pret import create_store

    from metanno.viewer.recipes import render_recipe

    (tmp_path / "recipes").mkdir()
    (tmp_path / "recipes" / "broken.py").write_text("import not_installed\n", encoding="utf-8")
    (tmp_path / "recipes" / "working.py").write_text("def main(store):\n    return store\n", encoding="utf-8")
    recipes = load_recipes(tmp_path)
    assert sorted(recipes) == ["table", "working"]
    assert recipes.errors == {"broken": "broken.py: No module named 'not_installed'"}
    with pytest.raises(ValueError, match="broken recipe failed to load, broken.py: No module named"):
        render_recipe(create_store({}), "broken", {}, recipes)


def test_recipe_max_rows_bound_tables_without_their_own(tmp_path):
    """
    The RecipeTable max_rows bounds a table of the view unless the view sets max_rows, other tables load preview.rows
    """
    service = SimpleNamespace(config=SimpleNamespace(preview=SimpleNamespace(rows=500)))
    (tmp_path / "recipes").mkdir()
    # Postponed annotations are resolved in the recipe module
    (tmp_path / "recipes" / "patients.py").write_text(
        "from __future__ import annotations\n\n"
        "from typing import Annotated, TypedDict\n\n"
        "from pret import DataFrame\n\n"
        "from metanno import RecipeTable\n\n\n"
        "class Tables(TypedDict):\n"
        "    person: Annotated[DataFrame, RecipeTable(max_rows=50)]\n"
        "    visit: Annotated[DataFrame, RecipeTable(max_rows=20000)]\n"
        "    note: DataFrame\n\n\n"
        "def main(store: Tables):\n    return store\n"
    )
    tables = {key: {"source": "omop", "table": key} for key in ("person", "visit", "note")}
    tables["visit"]["max_rows"] = 100
    _, store, _ = create_source_view(
        service, None, "view", ViewConfig(recipe="patients", tables=tables), load_recipes(tmp_path)
    )
    assert {key: store[key].provider.max_rows for key in tables} == {"person": 50, "visit": 100, "note": 500}


def test_source_relations_follow_derived_parent_views_before_paging(tmp_path):
    """
    Query related tags through a derived todos view without collecting parent IDs
    """
    from metanno.viewer.sources import SourceCatalog

    ibis = pytest.importorskip("ibis")
    service = SourceCatalog()
    service.config = SimpleNamespace(directory=tmp_path, preview=SimpleNamespace(max_bytes=100_000, rows=500))
    service.table = lambda source, name, connection=None: backend.table(name)
    service.source = lambda name: SimpleNamespace(connection="local")
    recipes = tmp_path / "recipes"
    recipes.mkdir()
    (recipes / "todos.py").write_text(
        'def main(store):\n    store["todos"] = store["todos"].with_columns(done=False)\n    return store\n'
    )
    queries = SourceQueryWorker(lambda event: None)
    queries.requests_by_view["view"] = set()
    with queries.executor("local") as executor:
        backend = executor.submit(ibis.sqlite.connect, tmp_path / "source.sqlite").result()
        executor.submit(backend.raw_sql, "CREATE TABLE lists(list_id INTEGER, selected INTEGER)").result()
        executor.submit(backend.raw_sql, "INSERT INTO lists VALUES (1,0),(2,1),(2,1)").result()
        executor.submit(backend.raw_sql, "CREATE TABLE todos(todo_id INTEGER, list_id INTEGER)").result()
        executor.submit(backend.raw_sql, "INSERT INTO todos VALUES (10,1),(20,2),(21,2),(30,3)").result()
        executor.submit(backend.raw_sql, "CREATE TABLE tags(tag_id INTEGER, todo_id INTEGER)").result()
        executor.submit(backend.raw_sql, "INSERT INTO tags VALUES (1,10),(2,20),(3,21),(4,30)").result()
        _, store, _ = create_source_view(
            service,
            queries,
            "view",
            ViewConfig(
                recipe="todos",
                tables={
                    name: {"source": "planner", "table": name, "paging": True} for name in ("lists", "todos", "tags")
                },
            ),
            load_recipes(tmp_path),
        )
        # Recipes read the column names without awaiting, the added done column comes last
        assert store["todos"].columns == ["todo_id", "list_id", "done"]
        parent_filter = {
            "kind": "relation",
            "column": "list_id",
            "parent_column": "list_id",
            "resource_id": store["lists"].resource_id,
            "filter": {"kind": "predicate", "column": "selected", "operator": "eq", "value": 1},
        }
        result = asyncio.run(
            asyncio.wait_for(
                store["tags"].call_provider(
                    "query",
                    {
                        "filter": {
                            "kind": "relation",
                            "column": "todo_id",
                            "parent_column": "todo_id",
                            "resource_id": store["todos"].resource_id,
                            "filter": parent_filter,
                        },
                        "sort": [{"column": "tag_id", "direction": "desc"}],
                        "limit": 1,
                    },
                ),
                timeout=5,
            )
        )
        assert result["total_count"] == 2
        assert result["table"].drop(["__pret_row_id"]).to_pylist() == [{"tag_id": 3, "todo_id": 21}]
        from unittest.mock import patch

        with patch.object(ibis.expr.types.Table, "count", side_effect=AssertionError("Page recounted rows")):
            page = asyncio.run(
                asyncio.wait_for(
                    store["tags"].call_provider(
                        "query",
                        {
                            "sort": [{"column": "tag_id", "direction": "desc"}],
                            "offset": 1,
                            "limit": 1,
                            "include_count": False,
                        },
                    ),
                    timeout=5,
                )
            )
        assert page["total_count"] is None
        assert page["table"].drop(["__pret_row_id"]).to_pylist() == [{"tag_id": 3, "todo_id": 21}]
        # Both limited tables share the full parent filter, not the parent's displayed row cap
        for name in ("todos", "tags"):
            source = store[name].provider.parent if name == "todos" else store[name]
            source.provider.paging = False
            source.provider.max_rows = 1
        from contextlib import ExitStack

        with ExitStack() as patches:
            for method in ("count", "order_by"):
                patches.enter_context(patch.object(ibis.expr.types.Table, method, side_effect=AssertionError(method)))
            limited = asyncio.run(
                asyncio.wait_for(
                    store["tags"].call_provider(
                        "query",
                        {
                            "filter": {
                                "kind": "relation",
                                "column": "todo_id",
                                "parent_column": "todo_id",
                                "resource_id": store["todos"].resource_id,
                                "filter": parent_filter,
                            },
                            "limit": 500,
                        },
                    ),
                    timeout=5,
                )
            )
        assert limited["total_count"] is None
        assert limited["table"].num_rows == 1
        assert limited["table"]["todo_id"][0].as_py() in (20, 21)
        executor.submit(backend.disconnect).result()


def test_export_view_code_and_notebook_display(tmp_path, monkeypatch):
    """
    Execute copied parent and child queries, then reopen the resulting named SQLite tables
    """
    import sqlite3
    from pathlib import Path

    from pret import DataFrame, create_store, load_store, load_store_snapshot

    import metanno
    from metanno.viewer.code_export import export_view_code
    from metanno.viewer.view_opener import MIMETYPE, ViewOpener

    ibis = pytest.importorskip("ibis")
    # Autocommit so the connection of the copied code sees each change
    backend = sqlite3.connect(tmp_path / "source.sqlite", isolation_level=None)
    backend.execute("CREATE TABLE todos(todo_id INTEGER, selected INTEGER, title TEXT, text TEXT, due_date TEXT)")
    backend.execute(
        "INSERT INTO todos VALUES (1,0,'One','First todo','2026-01-01'),"
        "(2,1,'Two','Second todo','2026-01-02'),(3,1,'Three','Third todo','2026-01-03')"
    )
    backend.execute("CREATE TABLE tags(todo_id INTEGER, label TEXT, start INTEGER, end INTEGER, word TEXT)")
    backend.execute("INSERT INTO tags VALUES (1,'a',0,5,'First'),(2,'b',0,6,'Second'),(3,'c',0,5,'Third')")
    home = tmp_path / "metanno-home"
    recipes = home / "recipes"
    recipes.mkdir(parents=True)
    (recipes / "todo_tags.py").write_text((Path(__file__).parents[1] / "jupyter/related_recipe.py").read_text())
    frames = {
        name: DataFrame(provider=SourceDataFrameProvider(None, None, "source", name, "view"))
        for name in ("todos", "tags")
    }
    frames["todos"].provider.last_query = {
        "limit": 1,
        "filter": {"kind": "predicate", "column": "selected", "operator": "eq", "value": 1},
    }
    frames["tags"].provider.last_query = {
        "limit": 500,
        "filter": {
            "kind": "predicate",
            "column": "todo_id",
            "operator": "in",
            "value": [2],
            "source_relation": {
                "resource_id": frames["todos"].resource_id,
                "parent_column": "todo_id",
                "filter": frames["todos"].provider.last_query["filter"],
            },
        },
    }
    (home / "metanno.yaml").write_text(
        f"connections:\n  local:\n    url: sqlite:///{tmp_path / 'source.sqlite'}\n"
        "sources:\n  source:\n    connection: local\n"
    )
    from metanno.viewer.sources import SourceCatalog

    catalog = SourceCatalog(home)
    for frame in frames.values():
        frame.provider.sources = catalog
    # Openers and generated annotation code find metanno-home from the current folder
    monkeypatch.chdir(tmp_path)
    # Keep the notebook display object while running the generated saving code
    monkeypatch.setattr(
        metanno,
        "view_opener",
        lambda store, **kwargs: ViewOpener(
            store,
            kwargs.get("view"),
            kwargs.get("parameters"),
            None,
            kwargs.get("read_only"),
        ),
    )
    with_defaults = {**frames, "todos": frames["todos"].with_columns(done=False)}
    frames["tags"].provider.last_query["filter"]["source_relation"]["resource_id"] = with_defaults["todos"].resource_id
    view = ViewConfig(recipe="todo_tags", tables={name: {"source": "source", "table": name} for name in frames})
    code = export_view_code(with_defaults, view)
    assert "ANNOTATION_NAME = \n" in code and ".limit(1)" in code
    query_code = export_view_code(
        with_defaults,
        view.model_copy(update={"parameters": {"tag_key": "__pret_row_id"}}),
        "query",
    )
    assert "save_store" not in query_code
    assert ".limit(" not in query_code and "sys.path" not in query_code
    # Copied queries only need Ibis and Metanno, typed literals follow the recorded source schema
    assert "apply_ibis_filter" not in query_code and ".filter(_['selected'] == 1)" in query_code
    query_namespace = {}
    exec(query_code, query_namespace)
    assert query_namespace["tags"].execute()["todo_id"].tolist() == [2, 3]
    assert set(query_namespace["store"]) == {"todos", "tags"}
    assert query_namespace["parameters"] == {"tag_key": "__pret_row_id"}
    assert "read_only=True" in query_code
    # The notebook view loads each source group before filtering its related rows by parent keys
    from unittest.mock import patch

    async def query_notebook_group():
        todos = query_namespace["store"]["todos"]
        tags = query_namespace["store"]["tags"]
        assert (await todos.describe())["row_limit"] == 500
        assert (await tags.describe())["internal_id_col"] == "__pret_row_id"
        parent = await todos.call_provider("query", {"limit": 500})
        child = await tags.call_provider(
            "query",
            {
                "limit": 500,
                "filter": {
                    "kind": "predicate",
                    "column": "todo_id",
                    "operator": "in",
                    "value": parent["table"]["todo_id"].to_pylist(),
                },
            },
        )
        assert parent["total_count"] is None
        assert child["table"]["todo_id"].to_pylist() == [2, 3]
        assert child["table"]["__pret_row_id"].to_pylist() == [0, 1]

    with patch.object(ibis.expr.types.Table, "count", side_effect=AssertionError("Preview counted rows")):
        asyncio.run(query_notebook_group())
    materialize = DataFrame.materialize

    def collect_then_change_source(frame, *args, **kwargs):
        # Move the source selection after collection to check that children use the collected parent IDs
        result = materialize(frame, *args, **kwargs)
        if hasattr(frame.provider, "expression") and "text" in result.column_names:
            backend.execute("UPDATE todos SET selected=0 WHERE todo_id=2")
        return result

    namespace = {}
    with monkeypatch.context() as patch:
        patch.setattr(DataFrame, "materialize", collect_then_change_source)
        exec(code.replace("ANNOTATION_NAME = \n", "ANNOTATION_NAME = 'annotation'\n"), namespace)
    backend.execute("UPDATE todos SET selected=1 WHERE todo_id=2")
    path = namespace["destination"]
    # Annotation copies open in full mode and record it for reopening
    assert namespace["store"].doc.dataframe_sync == "full"
    assert load_store_snapshot(path, metadata=True)["dataframe_sync"] == "full"
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT todo_id, done FROM todos").fetchall() == [(2, 0)]
        assert connection.execute("SELECT todo_id, label FROM tags").fetchall() == [(2, "b")]
        tag_id = connection.execute("SELECT tag_id FROM tags").fetchone()[0]
        assert tag_id
    store = load_store(path)
    # The reopened Store gives its view and parameters, its recipes come from the metanno-home of the current folder
    output = ViewOpener(store, None, None, None, None)
    assert output.view == "todo_tags"
    assert output.parameters == {"tag_key": "tag_id"}
    assert output.config_dir == home
    assert not output._repr_mimebundle_()[MIMETYPE]["read_only"]
    reply = output.render("todo_tags", {}, {"notebook": "planner.ipynb", "cell": "prepare", "kernelspec": "py311"})
    assert reply["path"] == str(path)
    assert load_store(path).metadata["kernelspec"] == "py311"
    assert "config_path" not in load_store(path).metadata
    assert store["tags"].materialize()["tag_id"][0].as_py() == tag_id
    single = export_view_code({"todos": frames["todos"]}, None)
    exec(single.replace("ANNOTATION_NAME = \n", "ANNOTATION_NAME = 'single'\n"), {})
    assert load_store(home / "annotations/single.pret")["todos"].materialize().num_rows == 1
    tag_filter = {"kind": "predicate", "column": "label", "operator": "eq", "value": "b"}
    parent_filter = {
        "kind": "predicate",
        "column": "todo_id",
        "operator": "in",
        "value": [2],
        "source_relation": {
            "resource_id": frames["tags"].resource_id,
            "parent_column": "todo_id",
            "filter": tag_filter,
        },
    }
    frames["todos"].provider.last_query["filter"] = parent_filter
    frames["tags"].provider.last_query["filter"] = {
        "kind": "and",
        "children": [
            tag_filter,
            {
                "kind": "predicate",
                "column": "todo_id",
                "operator": "in",
                "value": [2],
                "source_relation": {
                    "resource_id": frames["todos"].resource_id,
                    "parent_column": "todo_id",
                    "filter": parent_filter,
                },
            },
        ],
    }
    from_child = export_view_code(frames, view)
    exec(from_child.replace("ANNOTATION_NAME = \n", "ANNOTATION_NAME = 'from_tags'\n"), {})
    with sqlite3.connect(home / "annotations/from_tags.pret") as connection:
        assert connection.execute("SELECT todo_id FROM todos").fetchall() == [(2,)]
        assert connection.execute("SELECT todo_id FROM tags").fetchall() == [(2,)]
    transient = create_store({"todos": DataFrame([{"todo_id": 1}])})
    assert ViewOpener(transient, None, {}, None, None).read_only
    with pytest.raises(ValueError, match="file backed"):
        ViewOpener(transient, None, {}, None, False)


def test_export_view_code_writes_typed_ibis_filters(tmp_path, monkeypatch):
    """
    Copy nested filters on date and decimal columns as plain Ibis code and run it without importing PRET
    """
    import datetime
    import sys
    from decimal import Decimal

    import pyarrow as pa
    import yaml
    from pret import DataFrame

    from metanno.viewer.code_export import export_view_code

    ibis = pytest.importorskip("ibis")
    duckdb = pytest.importorskip("duckdb")
    todos = pa.table(
        {
            "todo_id": [1, 2, 3],
            "due_date": [datetime.date(2026, 1, day) for day in (1, 2, 3)],
            "score": pa.array([Decimal("0.5"), Decimal("1.5"), None], pa.decimal128(4, 2)),
            "stay_id": pa.array([Decimal(42), Decimal(1234567890123456789), Decimal(43)], pa.decimal128(38, 0)),
            "title": ["One", "Two", "Three"],
        }
    )
    with duckdb.connect(str(tmp_path / "source.duckdb")) as connection:
        connection.execute("CREATE TABLE todos AS SELECT * FROM todos")
    # A context manager factory beside metanno.yaml, imported by the copied code from the project directory
    (tmp_path / "typed_filter_connections.py").write_text(
        "from contextlib import contextmanager\n"
        "import ibis\n\n\n"
        "@contextmanager\n"
        "def connect(path):\n"
        "    backend = ibis.duckdb.connect(path)\n"
        "    try:\n"
        "        yield backend\n"
        "    finally:\n"
        "        backend.disconnect()\n"
    )
    (tmp_path / "metanno.yaml").write_text(
        yaml.safe_dump(
            {
                "connections": {
                    "warehouse": {
                        "factory": "typed_filter_connections:connect",
                        "kwargs": {"path": str(tmp_path / "source.duckdb")},
                    }
                },
                "sources": {"source": {"connection": "warehouse"}},
            }
        )
    )
    from metanno.viewer.sources import SourceCatalog

    frame = DataFrame(provider=SourceDataFrameProvider(SourceCatalog(tmp_path), None, "source", "todos", "view"))
    frame.provider.last_schema = ibis.Schema.from_pyarrow(todos.schema)
    title_filter = {"kind": "predicate", "column": "title", "operator": "ends_with", "value": "e"}
    frame.provider.last_query = {
        "limit": 10,
        "filter": {
            "kind": "or",
            "children": [
                {"kind": "predicate", "column": "due_date", "operator": "gte", "value": "2026-01-03"},
                {
                    "kind": "and",
                    "children": [
                        {"kind": "predicate", "column": "score", "operator": "gt", "value": "1"},
                        {"kind": "predicate", "column": "stay_id", "operator": "in", "value": ["1234567890123456789"]},
                        {"kind": "not", "child": title_filter},
                        # Bare text in a filter cell ignores case, it matches Two
                        {"kind": "predicate", "column": "title", "operator": "icontains", "value": "tw"},
                    ],
                },
            ],
        },
    }
    imports, code = export_view_code({"todos": frame}, None, "query").split("\n\n\n", 1)
    # The connections and queries stop before the Store and view opening, which use PRET and Metanno
    query = code[: code.index("# Tables maps")]
    assert "_['due_date'] >= datetime.date(2026, 1, 3)" in query
    assert "_['score'] > ibis.literal(Decimal('1'), type='decimal(38, 2)')" in query
    assert "warehouse = connections.enter_context(connect(path=" in query
    assert f"sys.path.insert(0, {str(tmp_path)!r})\nfrom typed_filter_connections import connect\n" in query
    imports = [line for line in imports.splitlines() if "pret" not in line and "metanno" not in line]
    namespace = {}
    # The copied code imports the connection module without the import path and modules of the explorer kernel
    monkeypatch.setattr(sys, "path", [path for path in sys.path if path != str(tmp_path)])
    monkeypatch.delitem(sys.modules, "typed_filter_connections")
    exec("\n".join(imports) + "\n" + query, namespace)
    assert sorted(namespace["todos"].execute()["todo_id"]) == [2, 3]
    namespace["connections"].close()


def test_source_provider_queries_and_materializes_on_the_worker(config_path):
    """
    Query pages and complete copies through PRET while preserving source limits and progress
    """
    import ibis
    from pret import DataFrame

    from metanno.viewer.sources import SourceCatalog

    events = []
    sources = SourceCatalog(config_path)
    queries = SourceQueryWorker(events.append)
    queries.requests_by_view["lists"] = set()
    try:
        queries.submit(
            "setup",
            lambda: sources.connection("local").create_table(
                "lists",
                ibis.memtable({"id": [1, 2, 3], "name": ["Home", "Work", "Errands"]}),
            ),
            connection="local",
        ).result()
        frame = DataFrame(
            provider=SourceDataFrameProvider(
                sources,
                queries,
                "planner",
                "lists",
                "lists",
                paging=True,
            )
        )
        description = asyncio.run(frame.call_provider("describe"))
        assert description["internal_id_col"] == "__pret_row_id"
        assert frame.columns == ["id", "name"]
        result = asyncio.run(
            frame.call_provider(
                "query",
                {
                    "filter": {
                        "kind": "predicate",
                        "column": "id",
                        "operator": "gte",
                        "value": "2",
                    },
                    "sort": [{"column": "id", "direction": "desc"}],
                    "limit": 1,
                },
            )
        )
        assert result["table"]["name"].to_pylist() == ["Errands"]
        assert result["total_count"] == 2
        assert frame.materialize().num_rows == 3
        with pytest.raises(ValueError, match="rows"):
            frame.materialize({"max_rows": 2})
        with pytest.raises(ValueError, match="bytes"):
            frame.materialize({"max_bytes": 1})
        assert not queries.on_thread("local")
        assert {event["view_ref"] for event in events} == {"lists"}
        queries.close_view("lists")
        with pytest.raises(ValueError, match="closed"):
            asyncio.run(frame.call_provider("query", {}))
    finally:
        queries.close([sources])


def test_closing_view_cancels_queued_and_running_work():
    """
    Cancel the backend attached to the view while a different catalogue becomes current
    """
    from threading import Event

    started, stopped = Event(), Event()
    events = []
    queries = SourceQueryWorker(events.append)
    queries.requests_by_view.update(old=set(), new=set())
    backend = SimpleNamespace(name="duckdb", con=SimpleNamespace(interrupt=stopped.set))

    def slow_query():
        from metanno.viewer.ibis_cancellation import CancellableQuery

        with queries.cancellable_query(CancellableQuery(backend, "running")):
            started.set()
            assert stopped.wait(5)
        return "cancelled result"

    try:
        running = queries.submit("running", slow_query, view_id="old")
        assert started.wait(5)
        # Another connection runs on its own thread while this one is busy
        assert queries.submit("other", lambda: "other result", connection="other").result(timeout=5) == "other result"
        queued = queries.submit("queued", lambda: pytest.fail("Closed view executed"), view_id="old")
        next_view = queries.submit("next", lambda: "new result", view_id="new")
        queries.close_view("old")
        with pytest.raises(ValueError, match="cancelled"):
            running.result(timeout=5)
        assert queued.cancelled()
        assert next_view.result(timeout=5) == "new result"
        assert queries.pending_requests == {}
    finally:
        queries.close([])


def test_recipe_reports_missing_tables_before_running(tmp_path):
    """
    A recipe that declares its tables fails with the missing Store keys instead of an error raised inside main
    """
    from pret import DataFrame, create_store

    from metanno.viewer.recipes import load_recipes, render_recipe

    (tmp_path / "recipes").mkdir()
    (tmp_path / "recipes" / "todo_tags.py").write_text(
        "from typing import TypedDict\n\n"
        "from pret import DataFrame\n\n\n"
        "class Tables(TypedDict):\n    todos: DataFrame\n    tags: DataFrame\n\n\n"
        'def main(store: Tables):\n    return store["tags"]\n'
    )
    store = create_store({"todos": DataFrame([{"id": 1}])}, sync=True)
    with pytest.raises(ValueError, match="reads the tables tags, missing from this Store which has todos"):
        render_recipe(store, "todo_tags", {}, load_recipes(tmp_path))


def test_recipe_parameters_describe_fields_and_check_values():
    """
    The parameters of a recipe give the fields of the table pickers, from their types, defaults and docstring, and
    their values are checked with pydantic before the recipe runs
    """
    from typing import Annotated, Literal, Optional

    from metanno import Column
    from metanno.recipes.data_widget_factory import FieldSpec
    from metanno.viewer.recipes import check_parameters, recipe_parameters

    def main(
        store,
        mode: Literal["todo", "done"],
        limit: int = 10,
        title: Optional[str] = None,
        todo_key: Annotated[str, Column("todos")] = "todo_id",
        show_done: bool = True,
        tags: list = [],
        read_only=False,
    ):
        """
        Show todos

        Parameters
        ----------
        store
            Store with the todos
        mode : str
            Todos to show
        limit
            Number of todos,
            at most
        """

    def nested(store, fields: list[FieldSpec] | None = None):
        pass

    def columns(
        store,
        shown: Annotated[list[str], Column("todos")] = [],
        fields: Annotated[list[FieldSpec] | None, Column("todos")] = None,
    ):
        pass

    fields = {field["name"]: field for field in recipe_parameters(main)}
    assert list(fields) == ["mode", "limit", "title", "todo_key", "show_done", "tags"]
    assert fields["mode"] == {
        "name": "mode",
        "kind": "choice",
        "required": True,
        "default": None,
        "choices": ["todo", "done"],
        "table": None,
        "schema": None,
        "description": "Todos to show",
    }
    assert fields["limit"]["kind"] == "integer" and fields["limit"]["description"] == "Number of todos, at most"
    assert fields["title"]["kind"] == "text" and not fields["title"]["required"]
    assert fields["todo_key"]["kind"] == "column" and fields["todo_key"]["table"] == "todos"
    assert fields["show_done"]["kind"] == "boolean" and fields["tags"]["kind"] == "json"
    # A nested parameter gives its JSON schema to the nested fields of the form, a callable part being left empty
    assert fields["tags"]["schema"] == {"items": {}, "type": "array"}
    fields = {field["name"]: field for field in recipe_parameters(nested)}
    # FieldSpec has a text and a choice variant told apart by their kind, only the choice one taking options
    items = fields["fields"]["schema"]["items"]
    assert items["discriminator"]["propertyName"] == "kind"
    assert items["oneOf"] == [{"$ref": "#/$defs/TextFieldSpec"}, {"$ref": "#/$defs/ChoiceFieldSpec"}]
    defs = fields["fields"]["schema"]["$defs"]
    assert "options" not in defs["TextFieldSpec"]["properties"]
    assert defs["ChoiceFieldSpec"]["properties"]["options"]["anyOf"][1] == {}
    # Column on a list marks the texts naming a column of the table, and a list of FieldSpec as the fields of the table
    fields = {field["name"]: field for field in recipe_parameters(columns)}
    assert fields["shown"]["kind"] == "json" and fields["shown"]["table"] == "todos"
    assert fields["shown"]["schema"]["items"] == {"type": "string", "column_of": "todos"}
    assert fields["fields"]["schema"]["column_fields"] == "todos"
    for variant in ("TextFieldSpec", "ChoiceFieldSpec"):
        assert fields["fields"]["schema"]["$defs"][variant]["properties"]["key"]["column_of"] == "todos"
    assert check_parameters(columns, {"shown": ["title"], "fields": [{"key": "title", "kind": "text"}]}) == {}
    # An error in a nested value says where it is, eg the card of a FieldSpec without kind
    assert check_parameters(columns, {"fields": [{"key": "title", "kind": "text"}, {"key": "done"}]}) == {
        "fields": "item 2, kind: Field required"
    }
    # Text values cast like the recipe call, a missing required value and a wrong type are reported by parameter
    assert check_parameters(main, {"mode": "todo", "limit": "5"}) == {}
    assert check_parameters(main, {"limit": "many"}) == {
        "mode": "Required",
        "limit": "Input should be a valid integer, unable to parse string as an integer",
    }


def test_string_list_columns_edit_as_tags():
    from metanno.recipes.data_widget_factory.fields import column_kind, infer_fields

    kinds = {
        "list<item: string>": "multi-text",
        "!array<!string>": "multi-text",
        "large_list<item: large_string>": "multi-text",
        "List<Utf8>": "multi-text",
        "list<item: int64>": "text",
        "list<item: struct<name: string>>": "text",
        "bool": "boolean",
        "string": "text",
    }
    assert {column_type: column_kind(column_type) for column_type in kinds} == kinds
    rows = [{"id": 1, "labels": ["urgent", "later"]}, {"id": 2, "labels": []}]
    # A list of categorical strings chooses several of the strings found in the rows
    assert [(f["kind"], f["options"]) for f in infer_fields(rows, categorical_keys=["labels"])] == [
        ("text", None),
        ("multi-radio", ["urgent", "later"]),
    ]
    assert infer_fields(rows, hidden_keys=["id"])[0]["kind"] == "multi-text"

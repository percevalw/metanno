"""
Read connections and table locations from metanno.yaml for the explorer and Copy code
"""

from __future__ import annotations

import pkgutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from ibis.common.exceptions import TableNotFound

from .config import ConnectionConfig, SourceConfig, config_file, load_config
from .ibis_cancellation import CancellableQuery

if TYPE_CHECKING:
    from ibis.expr.types import Table as IbisTable


class QueryError(RuntimeError):
    """
    A source could not be opened or queried
    """


def read_early_trino_timestamps():
    """
    Read the Trino timestamps before year 1 as numpy datetime64, since a Python datetime cannot hold them and the trino
    driver then fails the whole query, eg on `0000-12-31 23:51:39` in a column of times of day. Arrow keeps them in
    the timestamp column of the page
    """
    import numpy as np
    from trino.mapper import TimestampValueMapper

    read = TimestampValueMapper.map
    if read.__name__ == "read_early":
        return

    def read_early(mapper, value):
        try:
            return read(mapper, value)
        except ValueError:
            return np.datetime64(value.replace(" ", "T"))

    TimestampValueMapper.map = read_early


def is_remote(uri):
    """
    Say whether a location is listed through the connection, eg hdfs://, s3a:// or gs://, rather than a local path
    """
    from urllib.parse import urlparse

    return urlparse(uri).scheme not in ("", "file")


def resolve_uri(config, uri):
    """
    Return the location of a file source folder, a local path starts from the metanno.yaml directory when relative,
    a file:// uri becomes a path
    """
    from urllib.parse import urlparse

    # A bare scheme such as s3a:// stays whole, its folders are the buckets
    uri = uri if uri.endswith("://") else uri.rstrip("/")
    if is_remote(uri):
        return uri
    path = Path(urlparse(uri).path if uri.startswith("file:") else uri).expanduser()
    return str(path if path.is_absolute() else config.directory / path)


def join_uri(uri, path):
    return f"{uri}{path}" if uri.endswith("/") else f"{uri}/{path}"


def storage_entries(backend, uri):
    """
    List a folder of a file source as (name, is_folder) pairs, for SourceCatalog.file_entries and file_table

    Remote folders, eg on HDFS or S3, are listed by the connection, with its list_storage method or the Hadoop
    filesystem of a Spark connection, local ones with pathlib. A connection with only list_folders gives the subfolders
    """
    if not is_remote(uri):
        return [(path.name, path.is_dir()) for path in Path(uri).iterdir()]
    if hasattr(backend, "list_storage"):
        return backend.list_storage(uri)
    if hasattr(backend, "list_folders"):
        return [(name, True) for name in backend.list_folders(uri)]
    if backend.name != "pyspark":
        raise QueryError(f"Listing {uri} needs a Spark connection or a connection with a list_storage method")
    spark = backend._session
    path = spark._jvm.org.apache.hadoop.fs.Path(uri)
    filesystem = path.getFileSystem(spark._jsc.hadoopConfiguration())
    return [(status.getPath().getName(), status.isDirectory()) for status in filesystem.listStatus(path)]


def is_dataset(entries):
    """
    Say whether a folder, from its storage_entries, is itself one dataset rather than a folder of datasets and folders

    A Delta log, a Spark _SUCCESS marker or hive partition folders, eg year=2024, make a dataset, and so do data files,
    eg part-00000.parquet or 000000_0, without subfolders. Next to subfolders, .parquet and .csv files are tables of
    their own, see SourceCatalog.file_entries
    """
    if any(name in ("_delta_log", "_SUCCESS") or (folder and "=" in name) for name, folder in entries):
        return True
    if any(folder and visible(name) for name, folder in entries):
        return False
    return any(not folder and visible(name) for name, folder in entries)


def file_format(name):
    """
    Format of a data file from its extension, eg "csv" for part-00000.csv.gz, None for a file without a known one
    """
    for suffixes, format in (((".parquet",), "parquet"), ((".csv", ".csv.gz"), "csv")):
        if name.endswith(suffixes):
            return format
    return None


def opens_as_table(backend, uri):
    """
    Say whether a location is a dataset or a .parquet or .csv file of its own, for SourceCatalog.resolve_path
    """
    parent, name = uri.rsplit("/", 1)
    if file_format(name) and (name, False) in storage_entries(backend, parent):
        return True
    return is_dataset(storage_entries(backend, uri))


def visible(name):
    return not name.startswith(("_", "."))


def place(uri):
    """
    Key to compare locations, an HDFS uri without its host, eg hdfs://namenode/user/me is hdfs:///user/me
    """
    from urllib.parse import urlparse

    parsed = urlparse(uri)
    return f"hdfs://{parsed.path.rstrip('/')}" if parsed.scheme == "hdfs" else uri


def checked_path(path):
    """
    Return a table or folder path of a file source, refusing paths that leave the source folder, eg `../other`
    """
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise QueryError(f"Invalid path {path!r} in a file source")
    return path


# Longest listing of the databases of a catalog, long enough for a large Hive catalog on Trino, while a catalog whose
# driver hangs gives an error instead of blocking the sidebar
LISTING_LIMIT = 60


def catalog_databases(backend, catalog):
    """
    List the databases of a catalog that hold at least one table the user can see, for SourceCatalog.list_databases

    One information_schema query is much faster than a list_tables per database. A backend without
    information_schema, e.g. Spark, lists all the databases of the catalog. The query is cancelled after LISTING_LIMIT
    seconds, so a catalog that hangs gives an error instead of holding the query thread of its connection
    """
    query = CancellableQuery(backend, f"databases of {catalog}")
    timer = threading.Timer(LISTING_LIMIT, query.cancel)
    timer.start()
    try:
        with query:
            for location in ((catalog, "information_schema"), "information_schema"):
                try:
                    tables = backend.table("tables", database=location)
                    names = tables.filter(tables.table_catalog == catalog).select("table_schema").distinct()
                    names = names.to_pyarrow()["table_schema"].to_pylist()
                    return [(catalog, name) for name in names if name != "information_schema"]
                except Exception:
                    if query.cancelled:
                        raise
            return [(catalog, database) for database in backend.list_databases(catalog=catalog)]
    except Exception as exc:
        if query.cancelled:
            raise QueryError(f"Listing the databases of {catalog} took more than {LISTING_LIMIT} s") from exc
        raise
    finally:
        timer.cancel()


def annotation_tables(path):
    """
    Return the DataFrame references saved at the top of an annotation file by Store key, without reading their rows,
    for the tables of the annotations source
    """
    from pret.store import StoreDatabase, is_marker

    database = StoreDatabase(path, readonly=True)
    try:
        state, _ = database.read_state()
    finally:
        database.close()
    data = state["data"] if isinstance(state["data"], dict) else {}
    return {key: value for key, value in data.items() if is_marker(value)}


def read_annotation_table(path, key):
    """
    Read the rows of a DataFrame of an annotation file as an Arrow table, copied into DuckDB by SourceCatalog.table
    """
    # TODO put in eds-relai later ?
    from pret.dataframe_sqlite import SQLiteDataFrameProvider
    from pret.store import DATAFRAME_REF_KEY, StoreDatabase

    database = StoreDatabase(path, readonly=True)
    try:
        state, _ = database.read_state()
        return SQLiteDataFrameProvider(database, state["data"][key][DATAFRAME_REF_KEY]).materialize()
    finally:
        database.close()


def annotation_entries(root, folder):
    """
    Map the groups, files and tables under a folder of the annotations source to "folder" or "table"

    A group folder, eg doc_classif, and an annotation file, eg doc_classif/doctor1 for doc_classif/doctor1.pret, are
    folders, and the DataFrames saved at the top of a file are its tables, eg doc_classif/doctor1/docs
    """
    path = root / checked_path(folder) if folder else root
    if folder and path.with_suffix(".pret").is_file():
        return {f"{folder}/{key}": "table" for key in annotation_tables(path.with_suffix(".pret"))}
    prefix = f"{folder}/" if folder else ""
    entries = {}
    for child in sorted(path.iterdir()) if path.is_dir() else []:
        if child.suffix == ".pret" and child.is_file():
            entries[prefix + child.stem] = "folder"
        elif child.is_dir() and any(child.rglob("*.pret")):
            entries[prefix + child.name] = "folder"
    return entries


class SourceCatalog:
    """
    Share lazily opened Ibis connections across the sources listed in metanno.yaml
    """

    def __init__(self, config_path=None):
        self.config_path = config_file(config_path)
        self.config = load_config(config_path)
        # Connection factories and recipes import the modules of the config folder, e.g. metanno-home/my_connections.py
        if str(self.config.directory) not in sys.path:
            sys.path.insert(0, str(self.config.directory))
        # Unless metanno.yaml defines its own annotations source, we add one for the annotation files, read only and
        # copied into default_connection so views can relate them with the tables of other sources (or into an
        # in-memory DuckDB without one)
        if "annotations" not in self.config.sources:
            connection = self.config.default_connection or "annotations"
            if connection == "annotations":
                self.config.connections.setdefault("annotations", ConnectionConfig(url="duckdb://"))
            self.config.sources["annotations"] = SourceConfig(
                name="annotations", kind="annotations", connection=connection
            )
        self.connections = {}
        self.resources = {}
        self.connection_locks = {}
        # Tables by (source, table, connection), the same table can be open on DuckDB and on Spark
        self.tables = {}
        # Databases found by list_databases, by the name shown in the sidebar, e.g. my_catalog.my_database
        self.listed = {}
        # Entries of each list_tables call by (source, folder), the tables the recipe table pickers start from
        self.listings = {}

    def connection(self, name):
        """
        Open a connection from metanno.yaml once, with cleanup controlled by its factory or this catalogue

        A Spark session stopped by the cluster, e.g. when YARN client mode loses its connection after the
        2 hour TCP limit, is closed and opened again with its tables
        """
        # Each connection opens on its own query thread, a slow one, e.g. Spark, does not block the others
        with self.connection_locks.setdefault(name, threading.Lock()):
            backend = self.connections.get(name)
            if backend is not None and backend.name == "pyspark":
                context = backend._session.sparkContext
                if context._jsc is None or context._jsc.sc().isStopped():
                    self.resources.pop(name).close()
                    del self.connections[name]
                    self.tables = {key: table for key, table in self.tables.items() if key[2] != name}
            if name in self.connections:
                return self.connections[name]
            import ibis

            config = self.config.connections[name]
            resources = self.resources[name] = ExitStack()
            try:
                if config.factory:
                    backend = pkgutil.resolve_name(config.factory)(**config.kwargs)
                    if hasattr(backend, "__enter__"):
                        backend = resources.enter_context(backend)
                else:
                    backend = ibis.connect(config.url, **config.kwargs)
                    resources.callback(backend.disconnect)
            except ImportError as exc:
                raise QueryError(
                    f"Connection {name} could not import a module ({exc}), install its Ibis backend driver in the "
                    "Metanno data explorer kernel environment, a factory module must be beside metanno.yaml or "
                    "installed in that environment"
                ) from exc
            if backend.name == "trino":
                read_early_trino_timestamps()
            self.connections[name] = backend
            return backend

    def close(self):
        """
        Close the connections opened by this catalog, a factory backend is closed only when it is a context manager
        """
        for resources in self.resources.values():
            resources.close()
        self.resources.clear()
        self.connections.clear()
        self.tables.clear()

    def list_sources(self):
        """
        Describe each source for the sidebar: its default connection, the ones it can switch to, and whether it is a
        `databases` source that the sidebar expands with list_databases. An annotations source shows once its folder
        holds an annotation file
        """
        return [
            {
                "name": source.name,
                "kind": source.kind,
                "connection": source.connection,
                "connections": source.allowed_connections,
            }
            for source in self.config.sources.values()
            if source.kind != "annotations" or any(self.annotation_folder(source).rglob("*.pret"))
        ]

    def source(self, name):
        """
        Return the SourceConfig of a source of metanno.yaml or of a database found by list_databases
        """
        source = self.config.sources.get(name) or self.listed.get(name)
        # A folder made a source by resolve_path, eg in a fullscreen link, is made again after a kernel restart
        if source is None and "://" in name and self.config.default_connection:
            source = SourceConfig(name=name, connection=self.config.default_connection, kind="files", uri=name)
            self.listed[name] = source
        if source is None:
            raise QueryError(f"Unknown data source {name!r}")
        return source

    def resolve_path(self, uri, connection=None):
        """
        Find the source and table of a dataset given by its location, eg opened from an HDFS file browser extension

        The dataset is a table of the deepest file source of metanno.yaml that contains it and can use the connection.
        Otherwise the folder of the dataset becomes a source, read with the connection or default_connection

        Returns
        -------
        tuple[str, str, str]
            Source name, table name and connection, eg ("hdfs:///user/me", "runs/notes", "duckdb")
        """
        uri = resolve_uri(self.config, uri)
        key = place(uri)
        found = None
        for source in self.config.sources.values():
            root = resolve_uri(self.config, source.uri) if source.kind == "files" else None
            if root is None or (connection and connection not in source.allowed_connections):
                continue
            if (key == place(root) or key.startswith(join_uri(place(root), ""))) and (
                found is None or len(place(root)) > len(place(found[1]))
            ):
                found = source, root
        if found:
            source, root = found
            backend = self.connection(connection or source.connection)
            if key == place(root):
                if not is_dataset(storage_entries(backend, root)):
                    raise QueryError(f"{uri} is a folder, open one of its datasets")
                return source.name, root.rsplit("/", 1)[-1], connection or source.connection
            table = key[len(join_uri(place(root), "")) :]
            if not opens_as_table(backend, join_uri(root, table)):
                raise QueryError(f"{uri} is a folder, open one of its datasets")
            return source.name, table, connection or source.connection
        connection = connection or self.config.default_connection
        if connection is None:
            raise QueryError(f"No source contains {uri}, pass a connection or set default_connection in metanno.yaml")
        if connection not in self.config.connections:
            raise QueryError(f"Unknown connection {connection!r}")
        if not opens_as_table(self.connection(connection), uri):
            raise QueryError(f"{uri} is a folder, open one of its datasets")
        parent, table = uri.rsplit("/", 1)
        self.listed[parent] = SourceConfig(name=parent, connection=connection, kind="files", uri=parent)
        return parent, table, connection

    def list_databases(self, source_name, catalog=None):
        """
        List the databases of a `databases` source, each becoming a source the sidebar shows under it

        When the backend has catalogs, e.g. Trino, this lists the catalogs as `{"name": catalog, "kind": "catalog"}`
        entries, then with `catalog` the databases of that catalog, named `catalog.database`. Only those with a table
        the user can see are kept. The sidebar lists the databases of a catalog once it is opened, since listing them
        for every catalog at once can take minutes
        """
        source = self.source(source_name)
        if source.kind != "databases":
            raise QueryError(f"Source {source_name!r} is not a databases source")
        backend = self.connection(source.connection)
        summary = {"connection": source.connection, "connections": [source.connection]}
        if catalog is None and hasattr(backend, "list_catalogs"):
            return [{"name": name, "kind": "catalog", **summary} for name in sorted(backend.list_catalogs())]
        if catalog is None:
            found = [(None, database) for database in backend.list_databases()]
        else:
            found = catalog_databases(backend, catalog)
        databases = []
        for catalog, database in sorted(found, key=lambda pair: (pair[0] or "", pair[1])):
            name = f"{catalog}.{database}" if catalog else database
            if name in self.config.sources:
                continue
            self.listed[name] = SourceConfig(
                name=name, connection=source.connection, catalog=catalog, database=database
            )
            databases.append({"name": name, "kind": "catalogue", **summary})
        return databases

    def set_connection(self, source_name, connection):
        """
        Make connection the default of a source, in memory and in metanno.yaml, keeping the comments of the file
        """
        from ruamel.yaml import YAML

        source = self.source(source_name)
        if source_name not in self.config.sources:
            raise QueryError(f"Source {source_name!r} comes from a databases source and has a single connection")
        if connection not in source.allowed_connections:
            raise QueryError(f"Source {source_name!r} cannot use connection {connection!r}")
        yaml = YAML()
        yaml.preserve_quotes = True
        yaml.width = 4096
        document = yaml.load(self.config_path.read_text())
        document["sources"][source_name]["connection"] = connection
        with self.config_path.open("w") as file:
            yaml.dump(document, file)
        self.config.sources[source_name] = source.model_copy(update={"connection": connection})

    def database_name(self, source):
        return (source.catalog, source.database) if source.catalog else source.database

    def list_tables(self, source_name, folder=""):
        """
        List the tables of a catalogue source, or the datasets and subfolders of a folder of a file source

        Each entry is a table or a folder named by its path under the source uri, eg `runs/notes`, which the sidebar
        passes back as folder to list that folder. A file source whose uri is one dataset has a single table named
        after its folder
        """
        source = self.source(source_name)
        if source.kind == "databases":
            raise QueryError(f"Source {source_name!r} lists databases, not tables, see list_databases")
        if source.kind == "annotations":
            entries = annotation_entries(self.annotation_folder(source), folder)
        elif source.kind == "catalogue":
            backend = self.connection(source.connection)
            entries = {name: "table" for name in backend.list_tables(database=self.database_name(source))}
        else:
            entries = self.file_entries(source, self.connection(source.connection), folder)
        listing = [{"name": name, "source": source_name, "kind": kind} for name, kind in sorted(entries.items())]
        self.listings[source_name, folder] = listing
        return listing

    def file_entries(self, source, backend, folder):
        """
        Map the datasets and subfolders of a folder of a file source to "table" or "folder", eg {"runs/notes": "table"}

        Each subfolder is listed to tell a dataset from a folder of datasets, in parallel since listings do not query
        the connection. A connection with only list_folders gives no files, so its subfolders are tables
        """
        root = resolve_uri(self.config, source.uri)
        uri = join_uri(root, checked_path(folder)) if folder else root
        entries = storage_entries(backend, uri)
        if not folder and is_dataset(entries):
            return {root.rsplit("/", 1)[-1]: "table"}
        prefix = f"{folder}/" if folder else ""
        subfolders = [name for name, is_folder in entries if is_folder and visible(name) and "=" not in name]
        if is_remote(uri) and not hasattr(backend, "list_storage") and hasattr(backend, "list_folders"):
            return {prefix + name: "table" for name in subfolders}
        with ThreadPoolExecutor(16) as pool:
            datasets = list(
                pool.map(lambda name: is_dataset(storage_entries(backend, join_uri(uri, name))), subfolders)
            )
        found = {prefix + name: "table" if dataset else "folder" for name, dataset in zip(subfolders, datasets)}
        # Next to subfolders, .parquet and .csv files are tables of their own
        found.update(
            {
                prefix + name: "table"
                for name, is_folder in entries
                if not is_folder and visible(name) and file_format(name)
            }
        )
        return found

    def annotation_folder(self, source):
        """
        Return the folder of the annotation files, the uri of the source or metanno-home/annotations
        """
        return Path(source.uri).expanduser() if source.uri else self.config.directory / "annotations"

    def annotation_file(self, source, table_name):
        """
        Split a table of the annotations source, eg doc_classif/doctor1/docs, into its file and Store key
        """
        folder, _, store_key = table_name.rpartition("/")
        path = self.annotation_folder(source) / f"{checked_path(folder)}.pret"
        if not folder or not path.is_file():
            raise QueryError(f"Unknown annotation table {table_name}")
        return path, store_key

    def file_table(self, source_name, table_name, connection=None):
        """
        Return the location and format of a table of a file source, for table and Copy code

        table_name is the path of the dataset under the source uri, or the name of the source folder when it is one
        dataset. A dataset is read as Delta when its folder has a _delta_log, as CSV when its data files are .csv files,
        as Parquet otherwise, unless metanno.yaml gives the format
        """
        source = self.source(source_name)
        backend = self.connection(connection or source.connection)
        root = resolve_uri(self.config, source.uri)
        uri = join_uri(root, checked_path(table_name))
        try:
            if table_name == root.rsplit("/", 1)[-1] and is_dataset(storage_entries(backend, root)):
                uri = root
            # A .parquet or .csv file next to subfolders is a table of its own
            elif file_format(table_name):
                parent, name = uri.rsplit("/", 1)
                if (name, False) in storage_entries(backend, parent):
                    return uri, file_format(name)
            entries = storage_entries(backend, uri)
        except (OSError, QueryError) as exc:
            label = join_uri(source_name, table_name) if "/" in source_name else f"{source_name}.{table_name}"
            raise QueryError(f"Unknown file table {label}") from exc
        if source.format or ("_delta_log", True) in entries:
            return uri, source.format or "delta"
        # Spark writes the data files of a CSV dataset as part-00000-....csv, or .csv.gz when compressed
        formats = {file_format(name) for name, folder in entries if not folder and visible(name)}
        return uri, "csv" if formats == {"csv"} else "parquet"

    def table(self, source_name: str, table_name: str, connection: str | None = None) -> IbisTable:
        """
        Return an Ibis Table from the source definition, reusing file registrations between queries

        connection is one of the source connections, its default one when None
        """
        source = self.source(source_name)
        connection = connection or source.connection
        if connection not in source.allowed_connections:
            raise QueryError(f"Source {source_name!r} cannot use connection {connection!r}")
        key = source_name, table_name, connection
        # Checks the connection before reusing a table, see connection
        backend = self.connection(connection)
        if key not in self.tables:
            if source.kind == "catalogue":
                try:
                    table = backend.table(table_name, database=self.database_name(source))
                except TableNotFound as exc:
                    raise QueryError(
                        f"Table {table_name!r} of source {source_name!r} cannot be read on connection "
                        f"{connection!r}, it may not exist anymore or you may not be allowed to read its columns"
                    ) from exc
            elif source.kind == "annotations":
                if backend.name != "duckdb":
                    raise QueryError(
                        f"The annotations source copies its tables into DuckDB, but its connection {connection!r} "
                        "is not a DuckDB one, set default_connection to a DuckDB connection in metanno.yaml"
                    )
                path, store_key = self.annotation_file(source, table_name)
                # We copy the rows, which the explorer kernel reads again at each view open. Since Ibis 12
                # create_table fails on DuckDB 1.5, we register the rows and copy them with SQL
                # TODO move to Ibis create_table later, so Spark connections can hold annotation tables too
                name = "annotations_" + "".join(char if char.isalnum() else "_" for char in table_name)
                backend.con.register(f"{name}_rows", read_annotation_table(path, store_key))
                try:
                    backend.raw_sql(f'CREATE OR REPLACE TABLE "{name}" AS SELECT * FROM "{name}_rows"')
                finally:
                    backend.con.unregister(f"{name}_rows")
                table = backend.table(name)
            else:
                uri, format = self.file_table(source_name, table_name, connection)
                table = getattr(backend, f"read_{format}")(uri)
            self.tables[key] = table
        return self.tables[key]

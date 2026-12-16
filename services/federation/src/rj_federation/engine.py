"""Each request owns its in-memory DB and private spill directory."""

from contextlib import contextmanager
from tempfile import TemporaryDirectory
from threading import Timer

import duckdb
import pyarrow as pa

from .plan import compile_query, quote, require
from .sources import batches

TYPES = {
    "string": pa.string(),
    "int64": pa.int64(),
    "decimal(18,2)": pa.decimal128(18, 2),
    "date": pa.date32(),
    "bool": pa.bool_(),
}


def schema(source):
    return pa.schema([(field, TYPES[dtype]) for field, dtype in source["columns"].items()])


def checked(reader, expected, limit):
    remaining = limit
    for batch in reader:
        remaining -= batch.num_rows
        require(remaining >= 0, "input row limit exceeded")
        require(batch.schema.names == expected.names, "source schema mismatch")
        for column, field in zip(batch.columns, expected):
            if pa.types.is_decimal(field.type):
                require(not pa.types.is_floating(column.type), "decimal source must be exact")
        yield batch.cast(expected, safe=True)


@contextmanager
def database(limits, scratch):
    with TemporaryDirectory(dir=scratch, prefix="rj-join-") as directory:
        config = {
            "threads": 2,
            "enable_external_access": False,
            "preserve_insertion_order": False,
            "memory_limit": f"{limits['memory_mb']}MB",
            "temp_directory": directory,
        }
        with duckdb.connect(":memory:", config=config) as db:
            # DuckDB 1.5.2 reports the configured value at connect time but only
            # enforces it on its buffer manager when set on the open database.
            db.execute(f"SET max_temp_directory_size = '{limits['spill_mb']}MB'")
            timer = Timer(120, db.interrupt)
            timer.start()
            try:
                yield db
            finally:
                timer.cancel()
                timer.join()


def result_schema(plan):
    query = compile_query(plan)
    with database(plan["limits"], None) as db:
        for name, source in plan["sources"].items():
            db.register(name, schema(source).empty_table())
        return db.execute(query).to_arrow_reader().schema


def execute(plan, read=batches, *, scratch=None):
    query = compile_query(plan)
    limits = plan["limits"]
    with database(limits, scratch) as db:
        for name, source in plan["sources"].items():
            fields = schema(source)
            stream = checked(read(name, plan), fields, limits["input_rows"])
            # Exhaust each source before the join. An empty build side or an early LIMIT
            # must never hide an interrupted stream or a source beyond the row cap.
            with pa.RecordBatchReader.from_batches(fields, stream) as reader:
                db.register("_input", reader)
                db.execute(f"CREATE TEMP TABLE {quote(name)} AS SELECT * FROM _input")
                db.unregister("_input")
        output = []
        rows = size = 0
        with db.execute(query).to_arrow_reader(8192) as reader:
            for batch in reader:
                rows += batch.num_rows
                size += batch.nbytes
                require(rows <= limits["output_rows"], "result row limit exceeded")
                require(size <= limits["output_mb"] * 1_000_000, "result byte limit exceeded")
                output.append(batch)
            return pa.Table.from_batches(output, schema=reader.schema)

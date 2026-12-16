"""Read projected, tenant-filtered Arrow batches from the configured sources."""

import http.client
import os
from urllib.parse import urlsplit

import adbc_driver_postgresql.dbapi as postgres
import pyarrow as pa
import pyarrow.dataset as ds

from .plan import require, source_query


class ArrowResponse:
    """Arrow accepts EOF between batches. Require ClickHouse's explicit end marker too."""

    def __init__(self, response):
        self.response = response
        self.tail = b""
        self.closed = False

    def read(self, size):
        data = self.response.read(size)
        if size and not data:
            raise OSError("incomplete ClickHouse stream")
        self.tail = (self.tail + data[-8:])[-8:]
        return data

    def finish(self):
        if self.response.read(1) or self.tail != b"\xff\xff\xff\xff\x00\x00\x00\x00":
            raise OSError("incomplete ClickHouse stream")


def clickhouse(url, prefix, query):
    target = urlsplit(url)
    require(
        target.hostname
        and not (target.username is not None or target.query or target.fragment or target.path.strip("/"))
    )
    if target.scheme == "https":
        client = http.client.HTTPSConnection
    else:
        require(target.scheme == "http" and target.hostname in ("127.0.0.1", "::1"), "HTTPS required")
        client = http.client.HTTPConnection
    headers = {
        "X-ClickHouse-User": os.environ[prefix + "_USER"],
        "X-ClickHouse-Key": os.environ[prefix + "_PASSWORD"],
    }
    conn = client(target.hostname, target.port, timeout=30)
    try:
        conn.request(
            "POST", "/?max_execution_time=60&max_block_size=65536", query + " FORMAT ArrowStream", headers
        )
        with conn.getresponse() as response:
            if response.status != 200:
                raise OSError("ClickHouse query failed")
            stream = ArrowResponse(response)
            with pa.ipc.open_stream(stream) as reader:
                yield from reader
                stream.finish()
    finally:
        conn.close()


def batches(name, plan):
    source = plan["sources"][name]
    prefix = source["connection"]
    location = os.environ[prefix]
    workspace = plan["workspace"]
    if source["kind"] == "parquet":
        # One operator-selected local file or S3 object. Arrow uses its normal AWS credential chain.
        require(
            location.endswith(".parquet") and (location.startswith("/") or location.startswith("s3://"))
        )
        yield from ds.dataset(location, format="parquet").to_batches(
            columns=list(source["columns"]),
            filter=ds.field("tenant_id") == workspace,
            batch_size=65536,
            batch_readahead=1,
            fragment_readahead=1,
        )
        return
    query = source_query(source, workspace, plan["limits"]["input_rows"])
    if source["kind"] == "clickhouse":
        yield from clickhouse(location, prefix, query)
    else:
        with postgres.connect(location) as conn, conn.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '60s'")
            cursor.execute(query)
            with cursor.fetch_record_batch() as reader:
                yield from reader

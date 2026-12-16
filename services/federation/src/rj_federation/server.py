"""One dataset and one trust boundary per loopback Flight server."""

import argparse
import json
import logging
import os
import secrets
from pathlib import Path
from threading import Lock

import pyarrow as pa
import pyarrow.flight as flight

from .engine import execute, result_schema
from .plan import load, require


class Lease(flight.ServerMiddleware):
    def __init__(self, lock):
        self.lock = lock

    def call_completed(self, exception):
        self.lock.release()


class Access(flight.ServerMiddlewareFactory):
    def __init__(self, token):
        if token is not None:
            require(
                len(token) >= 32 and token.isascii(), "use a random Flight token of at least 32 characters"
            )
        self.token = token
        self.busy = Lock()

    def start_call(self, info, headers):
        if self.token is not None:
            values = headers.get("authorization", [])
            if len(values) != 1 or not secrets.compare_digest(
                values[0].encode(), f"Bearer {self.token}".encode()
            ):
                raise flight.FlightUnauthenticatedError("invalid credentials")
        if info.method == flight.FlightMethod.DO_GET:
            # Hold the slot through the final byte, even for slow readers.
            if not self.busy.acquire(blocking=False):
                raise flight.FlightUnavailableError("dataset is busy")
            return Lease(self.busy)


class JoinServer(flight.FlightServerBase):
    def __init__(self, plan, *, port=0, token=None, trust_local_clickhouse=False):
        require((token is None) == trust_local_clickhouse, "supply a token or opt in to local ClickHouse")
        self.plan = plan
        self.name = plan["name"].encode()
        self.schema = result_schema(plan)
        super().__init__(f"grpc://127.0.0.1:{port}", middleware={"access": Access(token)})

    def columns(self, ticket):
        if ticket == self.name:
            return self.schema.names
        # ClickHouse arrowflight() sends a JSON path with a projection on GetFlightInfo.
        if len(ticket) <= 4096:
            try:
                request = json.loads(ticket)
                fields = request["columns"]
                if (
                    request["dataset"] == self.plan["name"]
                    and set(request) == {"dataset", "columns"}
                    and isinstance(fields, list)
                    and fields
                    and len(set(fields)) == len(fields)
                    and set(fields) <= set(self.schema.names)
                ):
                    return fields
            except (TypeError, KeyError, ValueError, RecursionError):
                pass
        raise flight.FlightUnauthorizedError("unknown dataset or projection")

    def describe(self, descriptor):
        if not descriptor.path or len(descriptor.path) != 1:
            raise flight.FlightUnauthorizedError("expected a dataset path")
        fields = self.columns(descriptor.path[0])
        return pa.schema([self.schema.field(field) for field in fields])

    def get_schema(self, context, descriptor):
        return flight.SchemaResult(self.describe(descriptor))

    def get_flight_info(self, context, descriptor):
        schema = self.describe(descriptor)
        endpoint = flight.FlightEndpoint(descriptor.path[0], [])
        return flight.FlightInfo(schema, descriptor, [endpoint], -1, -1)

    def do_get(self, context, ticket):
        fields = self.columns(ticket.ticket)
        try:
            result = execute(self.plan).select(fields)
        except Exception as exc:
            # Driver errors can contain credentials, SQL, row values or private paths.
            logging.error("Join failed (%s)", type(exc).__name__)
            raise flight.FlightServerError("join failed, check source availability and limits") from None
        return flight.RecordBatchStream(result)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("plan", type=Path)
    cli.add_argument("--port", type=int, default=8815)
    cli.add_argument(
        "--trust-local-clickhouse",
        action="store_true",
        help="Allow unauthenticated loopback clients in a dedicated workspace network namespace",
    )
    args = cli.parse_args()
    token = None if args.trust_local_clickhouse else os.environ["RJ_FLIGHT_TOKEN"]
    with JoinServer(
        load(args.plan), port=args.port, token=token, trust_local_clickhouse=args.trust_local_clickhouse
    ) as server:
        print(f"Serving {args.plan.name} on 127.0.0.1:{server.port}", flush=True)
        server.serve()

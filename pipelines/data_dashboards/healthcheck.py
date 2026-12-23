"""The pipelines container's healthcheck (compose.yaml): asks the code server to list its
definitions, so it fails when the code can't be served, not only when no process listens.

    python -m data_dashboards.healthcheck            # Docker's healthcheck
    python -m data_dashboards.healthcheck --alive    # scripts/watchdog.sh's probe

`dagster api grpc-health-check` only asks gRPC's health service, which Dagster sets to
SERVING once the server starts and never changes; behind `dagster code-server start` it kept
passing while the worker that holds the code was gone. The server runs with
--lazy-load-user-code, so a definitions error is served (and reported here) instead of
ending the process."""

import sys

# Dagster internals: no public API lists a code server's definitions. Pinned by
# tests/test_healthcheck.py::test_dagster_internals_it_uses_still_exist.
from dagster._grpc.client import DagsterGrpcClient
from dagster._serdes import deserialize_value
from dagster._utils.error import SerializableErrorInfo

PORT = 4000


def problem(client) -> str | None:
    """None when the code location lists at least one set of definitions, else why not."""
    try:
        raw = client.list_repositories()
    except Exception as exc:  # noqa: BLE001
        return f"code location unreachable: {exc}"
    value = deserialize_value(raw)
    if isinstance(value, SerializableErrorInfo):
        # Dagster wraps the error the definitions raised; name that one.
        root = value
        while root.cause is not None:
            root = root.cause
        return f"code location failed to load: {root.message.strip()}"
    if not getattr(value, "repository_symbols", None):
        return "code location has no definitions"
    return None


def alive(client) -> str | None:
    """None when the code server answers at all, a load error included, else why not. The
    watchdog's probe (`--alive`): restarting the server doesn't fix a definitions error."""
    try:
        client.list_repositories()
    except Exception as exc:  # noqa: BLE001
        return f"code location unreachable: {exc}"
    return None


def main(argv: list[str]) -> int:
    check = alive if "--alive" in argv else problem
    reason = check(DagsterGrpcClient(host="localhost", port=PORT))
    if reason:
        print(f"unhealthy: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

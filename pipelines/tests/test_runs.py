import pytest

from data_dashboards.framework.runs import collection_run


class Conn:
    def __init__(self) -> None:
        self.executed: list = []

    def cursor(self):
        conn = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                conn.executed.append((sql, params))

        return Cur()

    def commit(self):
        pass

    def rollback(self):
        pass


def final_update(conn):
    sql, params = conn.executed[-1]
    assert "UPDATE ops.collection_runs" in sql
    return params


def test_success_by_default():
    conn = Conn()
    with collection_run(conn, "r", "hackerone", "reports"):
        pass
    params = final_update(conn)
    assert params[0] == "success" and params[7] is None


def test_status_override_is_recorded():
    conn = Conn()
    with collection_run(conn, "r", "hackerone", "weaknesses") as run:
        run.status_override = "skipped"
        run.error_class = "not_entitled"
    params = final_update(conn)
    assert params[0] == "skipped" and params[7] == "not_entitled"


class Interrupted(BaseException):
    """Stands in for Dagster's run cancellation / max-runtime interrupt."""


def test_interrupt_records_failure_and_rolls_back():
    conn = Conn()
    rolled_back = []
    conn.rollback = lambda: rolled_back.append(True)
    with pytest.raises(Interrupted):
        with collection_run(conn, "r", "hackerone", "reports"):
            raise Interrupted()
    params = final_update(conn)
    assert params[0] == "failure" and params[7] == "Interrupted"
    assert rolled_back == [True]


def test_exception_records_failure_and_reraises():
    conn = Conn()
    with pytest.raises(RuntimeError):
        with collection_run(conn, "r", "hackerone", "reports"):
            raise RuntimeError("boom")
    params = final_update(conn)
    assert params[0] == "failure" and params[7] == "RuntimeError"


def test_exception_may_name_its_own_error_class():
    class ProgramsFailed(RuntimeError):
        error_class = "failed_programs:2"

    conn = Conn()
    with pytest.raises(ProgramsFailed):
        with collection_run(conn, "r", "hackerone", "activities"):
            raise ProgramsFailed()
    params = final_update(conn)
    assert params[0] == "failure" and params[7] == "failed_programs:2"

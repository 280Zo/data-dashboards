"""devtools.schema_diff (template plan, Task 2.2): a normalized pg_dump --schema-only, and a
catalog description of tables that the integration test compares with golden/schema_public.txt."""

from pathlib import Path

import pytest

from data_dashboards.devtools import schema_diff as sd

DUMP = """--
-- PostgreSQL database dump
--
\\restrict AbCdEf123

SET statement_timeout = 0;
SET client_encoding = 'UTF8';
SELECT pg_catalog.set_config('search_path', '', false);

CREATE SCHEMA raw_github;


ALTER SCHEMA raw_github OWNER TO etl;

--
-- Name: commits; Type: TABLE; Schema: raw_github; Owner: etl
--

CREATE TABLE raw_github.commits (
    content_hash text NOT NULL,
    natural_id text NOT NULL
);


ALTER TABLE raw_github.commits OWNER TO etl;

CREATE INDEX commits_natural_id_idx ON raw_github.commits USING btree (natural_id);

ALTER TABLE ONLY raw_github.commits
    ADD CONSTRAINT commits_pkey PRIMARY KEY (content_hash);

GRANT USAGE ON SCHEMA raw_github TO reader;
REVOKE ALL ON TABLE raw_github.commits FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE etl IN SCHEMA raw_github GRANT SELECT ON TABLES TO reader;
COMMENT ON SCHEMA raw_github IS 'x';

\\unrestrict AbCdEf123
"""


def test_normalize_drops_comments_settings_ownership_and_privileges():
    text = sd.normalize_schema_dump(DUMP)
    for gone in ("--", "SET ", "set_config", "OWNER TO", "GRANT", "REVOKE", "DEFAULT PRIVILEGES",
                 "\\restrict", "\\unrestrict", "COMMENT ON"):
        assert gone not in text, gone
    assert "CREATE SCHEMA raw_github;" in text
    assert "CREATE TABLE raw_github.commits (\n    content_hash text NOT NULL,\n" in text


def test_normalize_sorts_statements_so_dump_order_does_not_matter():
    a = sd.normalize_schema_dump(DUMP)
    swapped = DUMP.replace(
        "CREATE INDEX commits_natural_id_idx ON raw_github.commits USING btree (natural_id);\n",
        "").replace("GRANT USAGE", "CREATE INDEX commits_natural_id_idx ON raw_github.commits "
                                   "USING btree (natural_id);\nGRANT USAGE")
    assert sd.normalize_schema_dump(swapped) == a


def test_normalize_keeps_column_order():
    other = DUMP.replace("    content_hash text NOT NULL,\n    natural_id text NOT NULL\n",
                         "    natural_id text NOT NULL,\n    content_hash text NOT NULL\n")
    assert sd.normalize_schema_dump(other) != sd.normalize_schema_dump(DUMP)


def test_normalize_is_stable_across_restrict_keys():
    assert sd.normalize_schema_dump(DUMP) == sd.normalize_schema_dump(
        DUMP.replace("AbCdEf123", "ZzZz999"))


class FakeQuery:
    def __init__(self):
        self.sql = []

    def __call__(self, sql):
        self.sql.append(sql)
        if "pg_attribute" in sql:
            return [("ops", "t", 1, "id", "bigint", True, "nextval('ops.t_id_seq'::regclass)"),
                    ("ops", "t", 2, "note", "text", False, None),
                    ("ops", "alpha_discovery", 1, "id", "bigint", True, None),
                    ("marts", "findings", 1, "x", "text", False, None),
                    ("marts", "forecast_ranges", 1, "series_id", "text", True, None)]
        if "pg_constraint" in sql:
            return [("ops", "t", "t_pkey", "PRIMARY KEY (id)")]
        if "pg_indexes" in sql:
            return [("ops", "t", "t_pkey", "CREATE UNIQUE INDEX t_pkey ON ops.t USING btree (id)")]
        if "pg_sequence" in sql:
            return [("ops", "t_id_seq", "bigint", 1, 1, "t"),
                    ("ops", "alpha_discovery_id_seq", "bigint", 1, 1, "alpha_discovery")]
        raise AssertionError(sql)


def test_describe_lists_columns_constraints_indexes_and_sequences():
    text = sd.describe(FakeQuery(), sd.custom_scope("marts,ops", "marts.forecast_ranges,ops.t"))
    assert text == (
        "table marts.forecast_ranges\n"
        "  column 1 series_id text not null\n"
        "table ops.t\n"
        "  column 1 id bigint not null default nextval('ops.t_id_seq'::regclass)\n"
        "  column 2 note text\n"
        "  constraint t_pkey PRIMARY KEY (id)\n"
        "  index t_pkey CREATE UNIQUE INDEX t_pkey ON ops.t USING btree (id)\n"
        "sequence ops.t_id_seq bigint start 1 increment 1\n")


def test_public_scope_keeps_only_the_platforms_tables():
    assert sd.PUBLIC_SCOPE.keeps("ops", "refresh_runs")
    assert not sd.PUBLIC_SCOPE.keeps("ops", "alpha_discovery")  # an instance source's
    assert not sd.PUBLIC_SCOPE.keeps("raw_alpha", "issues")
    assert sd.PUBLIC_SCOPE.keeps("marts", "forecast_backtests")
    assert not sd.PUBLIC_SCOPE.keeps("marts", "findings")  # dbt's, not a migration's


def test_golden_ops_tables_are_the_public_scopes():
    golden = (Path(__file__).parent / "golden" / "schema_public.txt").read_text()
    tables = {line.split(".", 1)[1] for line in golden.splitlines()
              if line.startswith("table ops.")}
    assert tables == set(sd.PUBLIC_SCOPE.only["ops"])


def test_custom_scope():
    scope = sd.custom_scope("ops, raw_alpha", "ops.alpha_discovery")
    assert scope.keeps("raw_alpha", "issues") and scope.keeps("ops", "alpha_discovery")
    assert not scope.keeps("ops", "refresh_runs")
    for bad in ("ops.x;y", "opsx", "ops.\"x\""):
        with pytest.raises(ValueError):
            sd.custom_scope("ops", bad)
    with pytest.raises(ValueError):
        sd.custom_scope("ops;drop")


def test_describe_queries_only_select_and_named_schemas():
    q = FakeQuery()
    sd.describe(q, sd.PUBLIC_SCOPE)
    assert all(s.lstrip().upper().startswith("SELECT") and ";" not in s for s in q.sql)


@pytest.mark.parametrize("bad", ["ops; drop", "Ops", "a'b"])
def test_scope_schema_names_are_checked(bad):
    with pytest.raises(ValueError):
        sd.Scope((bad,))

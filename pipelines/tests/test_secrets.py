import pathlib

import pytest

from data_dashboards.framework.secrets import SecretError, read_secret, read_source_secret


def test_reads_and_strips(tmp_path, monkeypatch):
    (tmp_path / "etl_db_password").write_text("value\n")
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    assert read_secret("etl_db_password") == "value"


@pytest.mark.parametrize("name", ["../etc/passwd", "a/b", "UPPER", "", "x" * 65])
@pytest.mark.parametrize("reader", [read_secret, read_source_secret])
def test_rejects_unsafe_names(name, reader, tmp_path, monkeypatch):
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    with pytest.raises(SecretError):
        reader(name)


def test_missing_and_empty_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    with pytest.raises(SecretError):
        read_secret("absent")
    (tmp_path / "blank").write_text("  \n")
    with pytest.raises(SecretError):
        read_secret("blank")


def test_source_secrets_are_read_only_from_the_sources_folder(tmp_path, monkeypatch):
    # Separate namespaces: a source credential never comes from the core folder (where a
    # same-named file could be picked up), and the reader takes nothing else.
    core, sources = tmp_path / "core", tmp_path / "sources"
    core.mkdir()
    sources.mkdir()
    monkeypatch.setenv("SECRETS_DIR", str(core))
    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(sources))
    (core / "scanner_client_id").write_text("flat\n")
    with pytest.raises(SecretError, match="not mounted"):
        read_source_secret("scanner_client_id")
    (sources / "scanner_client_id").write_text("new\n")
    assert read_source_secret("scanner_client_id") == "new"
    (sources / "scanner_client_id").write_text("")
    with pytest.raises(SecretError, match="empty"):
        read_source_secret("scanner_client_id")


def test_core_secrets_are_read_only_from_the_top_folder(tmp_path, monkeypatch):
    core, sources = tmp_path / "core", tmp_path / "sources"
    core.mkdir()
    sources.mkdir()
    monkeypatch.setenv("SECRETS_DIR", str(core))
    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(sources))
    (sources / "etl_db_password").write_text("planted\n")
    with pytest.raises(SecretError, match="not mounted"):
        read_secret("etl_db_password")
    (core / "etl_db_password").write_text("pw\n")
    assert read_secret("etl_db_password") == "pw"


def test_folders_default_to_the_mounts():
    from data_dashboards.framework import secrets

    assert secrets.source_secrets_dir({}) == pathlib.Path("/run/secrets/sources")
    assert secrets.secrets_dir({}) == pathlib.Path("/run/secrets")


@pytest.mark.parametrize("reader", [read_secret, read_source_secret])
def test_unreadable_file_fails_closed(reader, tmp_path, monkeypatch):
    # Also a folder the process may not enter (secrets/sources at 700 for another uid).
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path))
    (tmp_path / "scanner_client_id").write_text("x")

    def deny(self, *a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(pathlib.Path, "read_text", deny)
    with pytest.raises(SecretError, match="can't be read"):
        reader("scanner_client_id")


def test_missing_secret_is_not_configured(tmp_path, monkeypatch):
    # Review Focus 3: an enabled source whose secret files don't exist (a fresh clone, or no
    # secrets/sources/ yet) is not configured; it never fails the code location.
    from data_dashboards import discovery

    monkeypatch.setenv("SOURCE_SECRETS_DIR", str(tmp_path / "nothing-here"))
    monkeypatch.setenv("GITHUB_ORG", "example")
    with_secrets = [m for m in discovery.load_sources([discovery.PLATFORM_ROOT], None)
                    if m.secrets]
    assert {m.name for m in with_secrets} == {"hackerone", "github"}
    for m in with_secrets:
        _, configured = discovery.import_assets(m)
        assert configured() is False, m.name


def test_sources_read_their_credentials_with_the_source_reader():
    # Every platform source module reads credentials through read_source_secret only.
    root = pathlib.Path(__file__).resolve().parent.parent / "data_dashboards" / "sources"
    for path in root.rglob("*.py"):
        text = path.read_text()
        assert "read_secret(" not in text.replace("read_source_secret(", ""), path


def test_error_never_contains_the_value(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    with pytest.raises(SecretError) as err:
        read_secret("absent")
    assert str(tmp_path) not in str(err.value)

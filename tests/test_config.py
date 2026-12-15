from __future__ import annotations

from pathlib import Path

from rekordboxaz import config


def test_root_prefers_cli_then_env_then_cwd(tmp_path, monkeypatch):
    cli_root = tmp_path / "cli"
    env_root = tmp_path / "env"
    cwd_root = tmp_path / "cwd"
    for path in (cli_root, env_root, cwd_root):
        path.mkdir()

    monkeypatch.setenv(config.ROOT_ENV, str(env_root))
    monkeypatch.chdir(cwd_root)

    assert config.resolve_root(cli_root) == cli_root.resolve()
    assert config.resolve_root(None) == env_root.resolve()

    monkeypatch.delenv(config.ROOT_ENV)
    assert config.resolve_root(None) == cwd_root.resolve()


def test_root_is_absolute_even_for_a_relative_argument(tmp_path, monkeypatch):
    monkeypatch.delenv(config.ROOT_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "library").mkdir()
    assert config.resolve_root("library") == (tmp_path / "library").resolve()


def test_candidates_dir_is_none_until_set(tmp_path, monkeypatch):
    monkeypatch.delenv(config.CANDIDATES_DIR_ENV, raising=False)
    assert config.resolve_candidates_dir(None) is None

    monkeypatch.setenv(config.CANDIDATES_DIR_ENV, str(tmp_path))
    assert config.resolve_candidates_dir(None) == tmp_path.resolve()
    assert config.resolve_candidates_dir(tmp_path / "other") == (tmp_path / "other").resolve()


def test_load_env_reads_the_given_file(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("REKORDBOXAZ_TEST_VALUE=from-dotenv\n", encoding="utf-8")
    monkeypatch.delenv("REKORDBOXAZ_TEST_VALUE", raising=False)

    config.load_env(env_file)

    import os

    assert os.environ["REKORDBOXAZ_TEST_VALUE"] == "from-dotenv"
    monkeypatch.delenv("REKORDBOXAZ_TEST_VALUE")


def test_load_env_ignores_a_missing_file(tmp_path):
    config.load_env(tmp_path / "does-not-exist.env")  # must not raise


def test_no_path_is_derived_from_the_installed_package():
    package_dir = Path(config.__file__).parent
    assert package_dir not in config.resolve_root(None).parents

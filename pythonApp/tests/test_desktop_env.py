import os

from services.desktop_env import load_desktop_env


def test_reads_legacy_windows_config_without_rewriting_it(tmp_path, monkeypatch):
    config = tmp_path / ".env"
    contents = "GYM_TEST_CITY=La Marsa à Tunis\n".encode("cp1252")
    config.write_bytes(contents)
    monkeypatch.delenv("GYM_TEST_CITY", raising=False)

    assert load_desktop_env(config)
    assert os.environ["GYM_TEST_CITY"] == "La Marsa à Tunis"
    assert config.read_bytes() == contents


def test_reads_utf8_bom_and_keeps_existing_environment(tmp_path, monkeypatch):
    config = tmp_path / ".env"
    config.write_bytes("\ufeffGYM_TEST_CITY=Café\n".encode("utf-8"))
    monkeypatch.setenv("GYM_TEST_CITY", "existant")

    assert load_desktop_env(config)
    assert os.environ["GYM_TEST_CITY"] == "existant"

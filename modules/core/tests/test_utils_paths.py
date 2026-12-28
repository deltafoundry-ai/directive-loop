from app.core.utils import resolve_blueprints_dir, resolve_project_root


def test_project_root_env_and_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    assert resolve_project_root() == tmp_path
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
    monkeypatch.chdir(tmp_path)
    assert resolve_project_root().resolve() == tmp_path.resolve()
    monkeypatch.delenv("DELTA_PROJECT_ROOT")
    assert resolve_project_root().resolve() == tmp_path.resolve()


def test_blueprints_dir_env_and_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path / "bp"))
    assert resolve_blueprints_dir() == tmp_path / "bp"
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    assert resolve_blueprints_dir() == tmp_path / "blueprints"
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path / "other"))
    assert resolve_blueprints_dir() == tmp_path / "other" / "blueprints"

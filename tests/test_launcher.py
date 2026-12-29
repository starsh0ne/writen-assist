"""PyInstaller launcher entry point contract tests."""
from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest


def test_launcher_absolute_import_exposes_main():
    launcher = importlib.import_module("app.launcher")
    assert callable(launcher.main)
    from app.main import main as app_main

    assert launcher.main is app_main


def test_app_main_has_package_context():
    app_main = importlib.import_module("app.main")
    assert app_main.__package__ == "app"


def _spec_tree() -> ast.Module:
    return ast.parse((ROOT / "deploy" / "client.spec").read_text(encoding="utf-8"))


def test_spec_analysis_entry_is_launcher_not_main():
    calls = [
        node for node in ast.walk(_spec_tree())
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "Analysis"
    ]
    assert len(calls) == 1
    entry = calls[0].args[0]
    assert isinstance(entry, (ast.List, ast.Tuple))
    literals = [n.value for n in ast.walk(entry)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert any(item.endswith("/app/launcher.py") for item in literals)
    assert not any(item.endswith("/app/main.py") for item in literals)


def test_spec_hiddenimports_include_launcher_and_main():
    spec = _spec_tree()
    hidden = None
    for node in spec.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "hiddenimports":
                    hidden = node.value
    assert hidden is not None
    names = {n.value for n in ast.walk(hidden)
             if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert {"app.launcher", "app.main"} <= names


def test_top_level_main_reproduces_relative_import_error():
    """PyInstaller compiles app/main.py as top-level module `main` (__package__ == '')."""
    main_py = ROOT / "app" / "main.py"
    code = compile(main_py.read_text(encoding="utf-8"), str(main_py), "exec")
    namespace = {
        "__name__": "main",
        "__package__": "",
        "__file__": str(main_py),
    }
    with pytest.raises(ImportError, match="attempted relative import with no known parent package"):
        exec(code, namespace)

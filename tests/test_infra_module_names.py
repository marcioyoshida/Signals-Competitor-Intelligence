"""#433: a module in infra/ must not shadow a top-level package. Tests that put infra/ first on
sys.path made `import qa_pipeline` find infra/qa_pipeline.py instead of the qa_pipeline/ package."""
import importlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_infra_module_has_the_name_of_a_top_level_package():
    packages = {p.name for p in ROOT.iterdir() if p.is_dir() and (p / "__init__.py").exists()}
    shadows = sorted(m.stem for m in (ROOT / "infra").glob("*.py") if m.stem in packages)
    assert shadows == []


def test_the_qa_package_imports_with_infra_first_on_the_path():
    code = ("import sys; sys.path[:0] = [%r, %r]; import qa_pipeline.lib.config"
            % (str(ROOT / "infra"), str(ROOT)))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT / "infra")
    assert r.returncode == 0, r.stderr[-400:]


def test_the_stack_module_still_defines_the_stack():
    sys.path.insert(0, str(ROOT / "infra"))
    try:
        assert hasattr(importlib.import_module("qa_pipeline_stack"), "OncaQaPipelineStack")
    finally:
        sys.path.remove(str(ROOT / "infra"))

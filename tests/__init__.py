import sys
import types
from pathlib import Path

if "workkit" not in sys.modules:
    source = Path(__file__).resolve().parents[1] / "src"
    package = types.ModuleType("workkit")
    package.__file__ = str(source / "__init__.py")
    package.__path__ = [str(source)]
    sys.modules["workkit"] = package
    exec(compile((source / "__init__.py").read_text(encoding="utf-8"), package.__file__, "exec"), package.__dict__)

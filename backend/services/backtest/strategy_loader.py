import importlib.util
import inspect
from pathlib import Path

from services.backtest.strategy_base import Strategy


def load_strategy_from_file(filepath: Path) -> list[type]:
    filepath = Path(filepath)
    if not str(filepath) or str(filepath) == "." or not filepath.is_file():
        raise FileNotFoundError(f"Strategy file not found: {filepath}")

    spec = importlib.util.spec_from_file_location(filepath.stem, filepath)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load module from: {filepath}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    strategies = []
    for _, obj in inspect.getmembers(module, inspect.isclass):
        if (
            issubclass(obj, Strategy)
            and obj is not Strategy
            and obj.__module__ == module.__name__
        ):
            strategies.append(obj)
    return strategies


def resolve_strategy_class(filepath, class_name: str, *, not_found_exc=None) -> type:
    """加载策略文件并按类名取策略类(R5-W(b):三处拷贝收拢)。

    未命中类名时:传 ``not_found_exc``(如 router 预构造的 HTTPException)
    则抛该异常,否则抛 ValueError。"""
    cls = next(
        (c for c in load_strategy_from_file(filepath) if c.__name__ == class_name),
        None,
    )
    if cls is None:
        if not_found_exc is not None:
            raise not_found_exc
        raise ValueError(f"Strategy class {class_name} not found in {filepath}")
    return cls


def scan_strategies(directory: Path) -> list[dict]:
    directory = Path(directory)
    results = []
    for filepath in sorted(directory.rglob("*.py")):
        if filepath.name.startswith("_"):
            continue
        try:
            classes = load_strategy_from_file(filepath)
        except Exception:
            continue
        for cls in classes:
            info = {
                "name": cls.name,
                "description": cls.description,
                "strategy_type": cls.strategy_type,
                "params": cls.params,
                "filepath": str(filepath),
                "class_name": cls.__name__,
                "frequency_overridable": getattr(cls, "frequency_overridable", False),
            }
            if hasattr(cls, "frequency"):
                info["frequency"] = cls.frequency
            results.append(info)
    return results

import ast
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "class_name",
    [
        "Account",
        "AccountRole",
        "Asset",
        "Sensor",
        "Source",
        "User",
    ],
)
def test_class_imports(class_name: str):
    """Make sure that plugins can import these classes as `from flexmeasures import <class_name>`."""
    import flexmeasures as fm

    assert hasattr(fm, class_name)


def test_no_import_of_six():
    """Make sure that FlexMeasures does not import the ``six`` package, which is not one of its dependencies.

    A fresh ``pip install flexmeasures`` no longer brings ``six`` along, since python-dateutil stopped requiring it.
    The lock file still pins it, so an import of it would only fail outside of our test environment.
    """
    import flexmeasures as fm

    package_dir = Path(fm.__file__).parent
    modules_importing_six = []
    for path in package_dir.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                imported = [node.module]
            else:
                continue
            if any(name.split(".")[0] == "six" for name in imported):
                modules_importing_six.append(str(path.relative_to(package_dir)))
    assert modules_importing_six == []

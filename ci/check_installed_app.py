"""Create the FlexMeasures app from an installed distribution, to check that what it imports is installed along with it.

Run it with the interpreter of a fresh environment, into which FlexMeasures was installed from a wheel or from PyPI without our lockfile,
so that dependencies resolve as they do for someone running `pip install flexmeasures`.
A dependency we use but do not declare is then missing, unless another package still happens to pull it in.
Importing `flexmeasures` alone does not reach most modules: creating the app does, as it registers every blueprint and CLI command.
(Do not check with `flexmeasures --help`: Flask's CLI reports a failed app import and still exits with 0.)

Usage: python ci/check_installed_app.py [expected version]
"""

import os
import sys
import tempfile


def main():
    # Run from an empty directory, so that a source tree in the current directory cannot shadow the installed package.
    os.chdir(tempfile.mkdtemp())
    sys.path = [
        p for p in sys.path if p not in ("", os.path.dirname(os.path.abspath(__file__)))
    ]

    import flexmeasures
    from flexmeasures.app import create

    print(
        f"flexmeasures {flexmeasures.__version__} imported from {os.path.dirname(flexmeasures.__file__)}"
    )
    if "site-packages" not in flexmeasures.__file__:
        sys.exit("flexmeasures was not imported from an installed distribution")

    if len(sys.argv) > 1 and flexmeasures.__version__ != sys.argv[1]:
        sys.exit(f"expected flexmeasures {sys.argv[1]}, got {flexmeasures.__version__}")

    # The documentation environment needs no database, Redis or secrets, as on Read the Docs.
    app = create(env="documentation")
    print(
        f"OK: created the app, with {len(list(app.url_map.iter_rules()))} routes and {len(app.cli.commands)} CLI groups"
    )


# Only when run as a script: pytest imports every module for its doctests (--doctest-modules), and this one must not act on import.
if __name__ == "__main__":
    main()

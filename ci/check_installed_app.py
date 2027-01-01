"""Create the FlexMeasures app from an installed distribution, to check that what it imports is installed along with it.

Run it with the interpreter of a fresh environment, into which FlexMeasures was installed from a wheel or from PyPI without our lockfile,
so that dependencies resolve as they do for someone running `pip install flexmeasures`.
A dependency we use but do not declare is then missing, unless another package still happens to pull it in.
Importing `flexmeasures` alone does not reach most modules: creating the app does, as it registers every blueprint and CLI command.
(Do not check with `flexmeasures --help`: Flask's CLI reports a failed app import and still exits with 0.)

With --production, create it as a production server that sends its errors to Sentry does.
That needs no database, Redis or Sentry either, but it does reach what the documentation environment skips, such as setting up Sentry:
sentry-sdk 3 broke only hosts with a SENTRY_DSN.

Usage: python ci/check_installed_app.py [--production] [expected version]
"""

import argparse
import os
import sys
import tempfile

# What a production server needs to start. Nothing listens at these addresses: the app is created anyway, and logs that it cannot reach its database.
PRODUCTION_SETTINGS = {
    "SECRET_KEY": "not-a-secret",
    "SECURITY_TOTP_SECRETS": '{"1": "not-a-secret-either"}',
    "SQLALCHEMY_DATABASE_URI": "postgresql://nobody:nothing@127.0.0.1:9/nowhere",
    "SENTRY_DSN": "http://nobody@127.0.0.1:9/1",
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("version", nargs="?", help="the version to expect")
    parser.add_argument("--production", action="store_true")
    args = parser.parse_args()

    # Run from an empty directory, so that a source tree in the current directory cannot shadow the installed package.
    # It is the home directory, too, so that a config file of the user cannot play a part.
    os.chdir(tempfile.mkdtemp())
    os.environ["HOME"] = os.getcwd()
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

    if args.version and flexmeasures.__version__ != args.version:
        sys.exit(
            f"expected flexmeasures {args.version}, got {flexmeasures.__version__}"
        )

    # The documentation environment needs no database, Redis or secrets, as on Read the Docs.
    env = "documentation"
    if args.production:
        env = "production"
        os.environ.update(PRODUCTION_SETTINGS)
    app = create(env=env)
    if args.production:
        import sentry_sdk

        if not sentry_sdk.is_initialized():
            sys.exit("the app was created, but without setting up Sentry")
    print(
        f"OK: created the app ({env}), with {len(list(app.url_map.iter_rules()))} routes and {len(app.cli.commands)} CLI groups"
    )


# Only when run as a script: pytest imports every module for its doctests (--doctest-modules), and this one must not act on import.
if __name__ == "__main__":
    main()

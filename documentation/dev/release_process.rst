.. _release_process:

Release process
================

This page describes how FlexMeasures releases are done, and which parts are automated versus manual.
The canonical, most detailed checklist still lives in `FlexMeasures/tsc RELEASE.md <https://github.com/FlexMeasures/tsc/blob/main/RELEASE.md>`_.
This page summarizes that flow and points out where CI now does the mechanical work.

Versioning is derived entirely from git tags via ``hatch-vcs`` (see ``pyproject.toml``'s ``[tool.hatch.version]``), so there is no file where a version string needs to be bumped by hand.

1. Prepare and test (manual)
-----------------------------

* Ensure the corresponding GitHub milestone is complete and the version number choice matches the changes made.
* ``uv sync --group dev --group test`` and ``uv run poe test``.
* For MINOR/MAJOR releases, do QA using the Docker Compose stack, and write the accompanying blog post.

  Tutorials 1-5 and the HEMS walkthrough are run by the ``QA (release)`` GitHub Actions workflow (``.github/workflows/docker-qa.yml``). It spins up the local docker compose stack and runs the tutorial runner scripts from ``documentation/tut/scripts`` and the HEMS example from `FlexMeasures/flexmeasures-client <https://github.com/FlexMeasures/flexmeasures-client/tree/main/examples/HEMS>`_ (kept in its own repo, not duplicated here). It also runs by itself: every night on ``main`` against the client's ``main``, on every pushed ``v*`` tag, and on every version tag of the client (whose release workflow calls it). You can still start it by hand from the Actions tab, for instance on a release branch before tagging, or with a released client (``flexmeasures-client-ref``). This does not replace manual UI login/graph checks or exploratory QA.

2. Assemble the changelog (semi-automated)
-------------------------------------------

Run:

.. code-block:: bash

    uv run poe changelog-check

This lists merged PRs since the last tag that aren't yet mentioned in a changelog file (via ``ci/list-merged-prs-since-tag.sh``, which cross-references PR numbers already linked in ``documentation/changelog.rst`` / ``cli/change_log.rst`` / ``api/change_log.rst``), pre-formatted as changelog bullets.
It is read-only: it does not edit or commit anything.
Review, categorize each entry into *New features* / *Infrastructure / Support* / *Bugfixes*,
and paste them into ``documentation/changelog.rst`` (and ``documentation/cli/change_log.rst`` / ``documentation/api/change_log.rst`` where relevant).

3. Commit, tag, and release (manual — requires GPG signing)
--------------------------------------------------------------

.. code-block:: bash

    git commit -S -sam "changelog updates for v<version>"
    git push
    git tag -s -a v<version> -m ""
    git push --tags

Then create the GitHub Release from the new tag. This step is intentionally manual: GPG signing requires the maintainer's personal key, which cannot be delegated to CI without exporting private key material into repository secrets.

4. Automated publishing (CI)
-------------------------------

Publishing the GitHub Release (step 3) triggers two workflows:

* ``.github/workflows/pypi-publish.yml`` builds the package and publishes it to PyPI via trusted (OIDC) publishing, after a maintainer approves the ``pypi`` environment. Before it asks for approval, its ``release-checklist`` job waits for the ``QA (release)`` run on the tag, and shows its result and what else to check at the top of the run page, where the approval starts. It then runs a ``pypi-smoke-test`` job that installs the just-published version into a fresh virtual environment and verifies ``flexmeasures.__version__`` matches.
* ``.github/workflows/docker-publish.yml`` builds and pushes the Docker image to Docker Hub, tagged ``lfenergy/flexmeasures:v<version>``, and additionally as ``lfenergy/flexmeasures:latest`` for stable (non-pre-release) releases.

Once ``pypi-publish.yml`` succeeds for a stable release, ``.github/workflows/test-plugin-template.yml`` runs the CI of `flexmeasures-plugin-template <https://github.com/FlexMeasures/flexmeasures-plugin-template>`_, which generates plugins and runs their tests against the latest release on PyPI. If it fails, newly generated plugins are broken: fix the template, or FlexMeasures in a patch release.

Check the Actions tab for all three workflow runs to confirm they succeeded; also spot-check that the new version shows up on `PyPI <https://pypi.org/project/flexmeasures>`_, `Docker Hub <https://hub.docker.com/r/lfenergy/flexmeasures>`_, and that the ReadTheDocs build for the new tag completed.

.. note::
   The ``docker-publish.yml`` workflow can also be run manually (``workflow_dispatch``, with a ``tag`` input) if a run needs to be retried, or to build an image from a tag that has no GitHub Release (e.g. a pre-release image for a downstream plugin).
   A manual run only pushes ``lfenergy/flexmeasures:<tag>``; it claims ``latest`` solely when you tick the ``latest`` input, which you should do only when re-running a *stable* release.
   Note that ``workflow_dispatch`` reads the workflow file from the ref you pick in the "Use workflow from" dropdown, whereas the ``tag`` input determines which ref is checked out and built.

5. Announce (manual)
----------------------

Publish the blog post (MINOR/MAJOR only), and announce on Mastodon, the mailing list, and the LF Energy Slack.

6. Post-release (manual)
--------------------------

After each stable release, also a PATCH release:

* Update the releases that CI upgrades a database from (see :ref:`ci_upgrade`), if they changed: ``RELEASES`` in ``tests/e2e/test_upgrade.py`` lists the latest release and the last patch release of the previous minor version, each with a date that cannot be before the day the release came out.

After a MINOR/MAJOR release only:

* Start the next development cycle: an empty, signed commit ``Start v<next-version>`` and tag ``v<next-version>.dev0``.
* Update the milestone on GitHub, and add changelog placeholders for upcoming releases.
* Open a dependency-upgrade PR tagged ``dependency-hygiene``.

The steps after a MINOR/MAJOR release are infrequent, low-risk manual steps and involve a judgment call (what the next version number should be), so they are not automated.

7. Between releases: keep released lines working (automated check)
---------------------------------------------------------------------

A new release of one of our dependencies can break FlexMeasures releases that are already on PyPI, as ``pip install flexmeasures`` does not use our lockfile (our Docker images do, so they keep working).
Every Monday, the ``Released lines`` workflow (``.github/workflows/released-lines.yml``) therefore installs the latest release of each supported line (1.0.x and newer) from PyPI, on the oldest and the newest Python that release supports.
It then creates the app, both without settings and as a production server with Sentry. You can also start it by hand from the Actions tab.

**A red run means that the line needs a patch release.** The workflow opens an issue for each line that fails, with the error and the packages that changed since the line last passed. It updates that issue weekly, and closes it once the line passes again.
On the line's release branch, work with the new version of the dependency or put an upper bound on it in ``pyproject.toml``, and release as described above.
Check whether ``main`` has the same problem: the ``Fresh install`` workflow creates the app from a fresh install of the code on ``main``.

To check a release on your own computer, run for instance ``python ci/check_released_lines.py check 1.2.1 /tmp/results``.
When we stop supporting a line, raise ``OLDEST_SUPPORTED_LINE`` in ``ci/check_released_lines.py``.

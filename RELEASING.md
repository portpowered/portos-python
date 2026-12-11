# Releasing portos (PyPI)

Releases publish to PyPI from GitHub Actions with PyPI trusted publishing (OIDC): there is no PyPI token anywhere,
and `pypa/gh-action-pypi-publish` uploads digital attestations with each file.

## How a release happens

1. Contract updates arrive as pull requests from the daily **Contract update** workflow
   (`.github/workflows/contract-update.yml`). It reads `next` on `@portpowered/reference-data`; when that is newer
   than `contract.json`'s `referenceData`, it runs `scripts/generate.sh update`, then mypy and pytest, pushes
   `contract/reference-data-<version>` and opens a pull request whose title starts with `feat!:`, `feat:` or `fix:`
   (from `portos-sdkgen diff`). Run it by hand from the Actions tab with any dist-tag or exact version.
   - A pull request opened with `GITHUB_TOKEN` does not start CI; the workflow already ran the same checks.
     Push an empty commit to the branch (or close and reopen) if you want CI on it.
   - If the repository does not let GitHub Actions create pull requests, the workflow opens an issue linking the
     branch instead. To allow pull requests: Settings > Actions > General > Workflow permissions >
     "Allow GitHub Actions to create and approve pull requests".
2. Pick the version from the commits since the last tag (while at 0.x: `feat!:` and `feat:` bump the minor, `fix:` the
   patch). Set `__version__` in `src/portos/_version.py` in a pull request and merge it.
3. Tag `main` with `v` + `__version__` exactly and push the tag:

   ```sh
   git tag v0.1.0 && git push origin v0.1.0
   ```

4. **Release** (`.github/workflows/release.yml`) runs CI on the tag (tests on 3.10/3.12/3.14, `python -m build`,
   `twine check --strict`), checks the tag, publishes the wheel and sdist CI built to PyPI from the `pypi`
   environment, and creates the GitHub release with the files attached.

Rollback is fix-forward: release a patch, then yank the bad version on PyPI (project > Manage > Releases).

## One-time setup: PyPI trusted publisher

1. GitHub: the `pypi` environment on `portpowered/portos-python` (created on the first release run if missing, or
   `gh api -X PUT repos/portpowered/portos-python/environments/pypi`). Optionally add required reviewers to it.
2. PyPI: the project does not exist yet, so add a **pending** publisher at
   https://pypi.org/manage/account/publishing/ (once the project exists: project > Manage > Publishing):

| Field | Value |
| --- | --- |
| PyPI Project Name | `portos` |
| Owner | `portpowered` |
| Repository name | `portos-python` |
| Workflow name | `release.yml` |
| Environment name | `pypi` |

## Generator and contract pins

`contract.json` pins both inputs of `src/portos/_generated`:

- `referenceData`: the `@portpowered/reference-data` version. The contract-update workflow moves it.
- `sdkgen`: the `portos-sdkgen` commit (or tag) to run. Move it by hand in a pull request, run
  `scripts/generate.sh`, and commit the result; CI fails if the generated code differs from what the pins produce.

# Contributing to rikdom

Thanks for contributing to `rikdom`.

This guide explains how to propose changes, set up a local environment, and submit high-quality pull requests.

## Ways to contribute

- Fix bugs.
- Propose or implement features.
- Improve docs and examples.
- Add or improve plugins in `plugins/`.
- Improve tests and developer tooling.

## Before you start

- Check existing issues and pull requests to avoid duplicate work.
- For large changes, open an issue first to align on scope and design.
- Keep changes focused. Smaller PRs are reviewed and merged faster.

## Choose the right scope

Read [product scope and extension ownership](docs/explanation/product-scope.md)
before proposing a feature. Core changes should improve durable records,
validation, shared deterministic calculations, or reliable local evidence access.
Keep independently changing provider, regional, strategy, presentation, AI, and
service behavior in plugins, extension libraries, or separate repositories.

Prefer existing files and Python/CLI contracts over a new hook or service.
A plugin taxonomy label is not a commitment to implement a runtime stage.
Preserve supported APIs and calculations when introducing an extension.

## Development setup

Prerequisites:

- Python 3.10+
- `uv`: <https://docs.astral.sh/uv/getting-started/installation/>

Dependency freshness guard:

- This repository enforces `exclude-newer = "7 days"` via `uv.toml`.
- `uv add`, `uv lock`, and `uv sync` will reject package versions published in the last 7 days.

Install dependencies:

```bash
uv sync --extra schema --extra dev
```

Run a quick sanity check:

```bash
uv run rikdom validate --portfolio tests/fixtures/portfolio.json
```

Run a focused test module relevant to your change, for example:

```bash
uv run python -m unittest tests.test_cli_reconcile -v
```

Run lint checks:

```bash
make lint
```

## Development workflow

1. Create a branch from `main`.
2. Make focused commits with clear messages.
3. Add or update tests for behavioral changes.
4. Run focused validation and tests locally.
5. Open a pull request with context and rationale, then monitor its CI run for full-suite results.

Recommended branch naming:

- `fix/<short-description>`
- `feat/<short-description>`
- `docs/<short-description>`
- `refactor/<short-description>`

## Pull request guidelines

A good PR includes:

- Problem statement and why the change is needed.
- Summary of the approach and key tradeoffs.
- Linked issue(s), if applicable.
- Test evidence (commands run and results).
- Notes on backward compatibility and migration impact, if any.

PR checklist:

- [ ] Change is scoped and self-contained.
- [ ] Tests added/updated for new behavior.
- [ ] `make lint` passes.
- [ ] `uv run rikdom validate --portfolio tests/fixtures/portfolio.json` passes.
- [ ] Focused tests pass locally and the pull request's full CI run passes.
- [ ] Docs updated when behavior, schema, or CLI changes.
- [ ] Added/updated fixtures are sanitized (no real PII or real statement exports).

## Coding standards

- Follow existing project style and module patterns.
- Prefer small, composable functions and explicit types/structures.
- Avoid unrelated refactors in the same PR.
- Keep public behavior deterministic and local-first.
- Add comments only where intent is not obvious from code.

## Testing expectations

- Run only relevant test modules locally; the [CI workflow](.github/workflows/ci.yml) runs the full unit and plugin-contract suites on pull requests and pushes to `main`.
- Monitor the remote CI run before treating the full suite as verified. `make test` and `make check` include the full local suite and are not the routine local verification path.
- Every bug fix should include a regression test when possible.
- New features should include unit tests for happy path and edge cases.
- Prefer deterministic tests without network access.
- Keep test fixtures minimal and representative.
- Never commit fixtures containing PII; use synthetic names, randomized account IDs, and randomized numeric values.

## Schema and storage changes

Changes under `schema/`, storage behavior, or activity/projection semantics must:

- Preserve backward compatibility when feasible.
- Document incompatibilities and migration steps when not.
- Update relevant docs:
  - `docs/explanation/schema-design.md`
  - `docs/reference/storage-layout.md`
- Include validation/tests that cover the new constraints.

## Plugin contributions

### Choose a contract

Check the [plugin catalog](plugins/README.md#plugin-catalog) for an existing
plugin that covers the provider, format, or capability. Use the
[extension ownership guide](docs/explanation/product-scope.md#where-additional-value-belongs)
to decide whether the work fits a bundled plugin or an independent extension
that uses Rikdom's files or Python APIs.

- For statement imports, start with `rikdom plugin init NAME` and the
  [first plugin tutorial](docs/tutorials/first-plugin.md).
- For normalized local price or FX series, start with
  `rikdom plugin init NAME --type enrichment` and the
  [enrichment contract](docs/reference/enrichment.md#contract-fixtures-and-sdk).
- For explicit read-only REST or MCP queries, use `external/connector` with API
  `1.1` or `1.2`. Keep transport, provider rules, and authentication in the
  plugin. Start with the [connector hooks](docs/reference/plugin-hooks.md#connector-hooks)
  and the [brapi example](plugins/brapi/README.md).
- For other supported hooks, start with the
  [hooks reference](docs/reference/plugin-hooks.md) and an example from the catalog.

Check the [manifest reference](docs/reference/plugin-manifest.md) and
[stability policy](docs/explanation/plugin-compatibility.md#stability-tiers-per-hook)
for the API version and stability of the hooks you use.

### Organize and document the plugin

- Put new bundled plugins directly under `plugins/<name>/`. Use a unique
  lowercase hyphen-separated slug for the directory and the `name` in
  `plugin.json`. Keep existing slugs stable because CLI commands refer to them.
- Keep hook entry points, provider-specific code, and fixtures in the plugin
  directory. Load optional dependencies and read credentials when the selected
  operation needs them. Keep module import, construction, and connector
  descriptions free of network calls and writes.
- Make results deterministic for the same local inputs and make writes
  idempotent. Report data gaps and degraded results using the hook's documented
  result or error shape.
- In the plugin's `README.md`, document supported inputs and coverage limits,
  outputs and side effects, prerequisites, and configuration. Include a runnable
  example using tracked synthetic data. Describe how users supply credentials
  when needed and keep secrets out of files committed to the repository.
- Add a short entry to the [plugin catalog](plugins/README.md#plugin-catalog)
  under each implemented plugin type. Describe the specific provider, format,
  or capability so readers can find the right plugin.

### Verify the plugin

- Add an offline [contract fixture](docs/reference/plugin-hooks.md#contract-test-fixtures)
  under `fixtures/<case>/` for each implemented data hook. Include `case.json`
  and the expected result or error. The default importer scaffold provides a
  smoke-test CSV. Add a contract case before submitting the plugin.
- Add a successful case and representative failure coverage. For source plugins,
  include [history-coverage and unsupported-event diagnostics](docs/reference/import-diagnostics.md)
  in successful results. For connectors, mock external I/O in transport tests
  and keep contract cases independent of credentials and live services.
- Check discovery with `uv run rikdom plugins list --plugins-dir plugins`.
  Run the plugin through its normal entry point with synthetic inputs, then run
  `uv run python -m unittest tests.test_plugin_contracts -v` and any focused tests
  for the behavior you changed. The contract suite loads plugins through the
  runtime and compares successful results across repeat runs.

## Reporting bugs and requesting features

- Use GitHub issue templates:
  - `.github/ISSUE_TEMPLATE/bug_report.md`
  - `.github/ISSUE_TEMPLATE/feature_request.md`
- Include reproduction steps, expected behavior, and actual behavior.
- For parser/import issues, include a minimal sample input when possible.

## Security

Do not publish sensitive vulnerabilities in a public issue.

Report security concerns privately through GitHub security reporting if available for this repository. If it is not available, open a minimal issue requesting a private contact channel.

## Communication and review etiquette

- Be respectful, specific, and technical in feedback.
- Assume good intent; discuss tradeoffs with evidence.
- Resolve review comments with code or clear reasoning.

## License

By contributing, you agree that your contributions are licensed under the MIT License used by this project.

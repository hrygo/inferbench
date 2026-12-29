# Contributing to InferBench

Thanks for helping improve InferBench. Please open an issue (or a draft PR) early for substantial changes so the design can be discussed first.

## Development setup

```bash
git clone https://github.com/hrygo/inferbench.git
cd inferbench
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
ruff check .
pytest -q
```

`tests/inferbench/` runs fully offline: no GPU/NPU, no fixed port bindings, and no external network. Keep new tests in that tree (they may use `tmp_path`, loopback ephemeral ports, and fakes).

## Ground rules

- **Never commit server configuration.** No real hostnames, IP addresses, accounts, passwords, tokens, or environment values. Use placeholder-only fixtures (documentation ranges such as `203.0.113.0/24`, `example.invalid`, or `127.0.0.1`).
- **Keep the layers clean.** `domain` does not import frameworks or I/O; `application` depends on `domain` and `ports`; `adapters` implement ports; `interfaces` wire outward. See [docs/architecture.md](docs/architecture.md) and the boundary test.
- **Respect the confirmation gate.** Planning must never start a load test. `confirm` requires `If-Match` and `Idempotency-Key`.
- **No raw prompt/response bodies.** Use the existing trace allowlist; do not add body capture.
- **Preserve the single distribution boundary.** Root `pyproject.toml` is the only package manifest. Declare capability dependencies in the correct extra (`control`, `agent`, `analysis`, `dev`).
- **Behaviour changes need tests and docs.** Update `inferbench/EGM.md` when you change a package-level invariant.
- Keep existing user changes intact; do not use destructive git commands.

## Checks before submitting

```bash
ruff check .
pytest -q
bash -n deploy/bootstrap-agent.sh deploy/install-control.sh deploy/k8s/verify-k8s.sh
for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done
python -m build --sdist --wheel --outdir dist .
git diff --check
```

CI runs Python 3.12 and 3.13, then builds the sdist and wheel and smoke-installs each capability extra in a clean environment outside the checkout. Testing the real Kubernetes simulation (`deploy/k8s/verify-k8s.sh`) is optional and writes to a local cluster — only run it on a cluster you own.

## Publishing a release

1. Update `inferbench.__version__`, move `## Unreleased` entries in `CHANGELOG.md` into a dated `## <version> — YYYY-MM-DD` section in Chinese following Keep a Changelog 1.1.0 categories (`新增` / `变更` / `修复`), and prepare the release notes on `main` using `.github/RELEASE_NOTES_TEMPLATE.md` for the human-authored sections (you can run `python .github/scripts/verify_changelog.py --version <version> --extract` to pull the validated changelog body as a draft). Both PR CI (`tests/inferbench/test_verify_changelog.py`) and the `Release distributions` workflow (`Validate release` job) run `.github/scripts/verify_changelog.py` and fail closed on missing, empty, duplicate, out-of-order, or non-UTF-8-LF entries.
2. Create and push a canonical tag `v<version>` that exactly matches `inferbench.__version__`.
3. Publish the GitHub Release for that tag. The `Release distributions` workflow builds the sdist, wheel, both self-contained offline kits, the `installer`/`control`/`agent` role `.tar.gz` archives for `x86_64` and `aarch64`, and the Apple Silicon macOS ARM64 offline-analysis bundle; verifies the exact artifacts, checksums, and build provenance; then attaches them to the Release. Standalone `.run` installers are not built or published.

After uploading, the publish job merges a generated `发行包平台与用途` table into the Release body. The table has one row per attached file with its supported platform/architecture and purpose, and retries replace that marked block in place without changing human-authored notes.

The macOS ARM64 bundle (`inferbench-analysis-macos-arm64-<date>.tar.gz`) is built and smoke-tested on a `macos-15` ARM64 runner via `inferbench build-analysis-bundle`. It is an offline-analysis and local Kubernetes simulation host only: it carries a native Python runtime, analysis dependencies and `bin/inferbench`, but no native control plane or systemd/launchd unit. Do not run the local Kubernetes simulation on a cluster you do not own; it rewrites resources in its namespace.

The workflow runs only on a published Release. It refuses a tag that does not match the package version, checks that the released commit is still the tag target before upload, and never overwrites an existing asset. On a retry, byte-identical assets are skipped and differing content fails closed.

Because assets are attached after the `published` event, this flow requires GitHub immutable releases to remain disabled. If immutable releases are enabled later, move the build to a draft-release flow and attach every asset before publishing.

## Pull requests

- use a short-lived branch (`feat/...`, `fix/...`, `docs/...`, `chore/...`);
- state the problem, the change, the tests you actually ran, and any untested risks;
- link the related issue when there is one;
- keep commits focused and use clear messages such as `fix: reject an expired node lease during planning`.

Squash merges are preferred to keep `main` readable.

# Release guide

## npm package

The package is `styx-harness`. It contains a Node wrapper
(`bin/styx.js`), the standard-library-only Python core
(`src/**/*.py`), docs, examples, README, CHANGELOG, SECURITY,
THIRD_PARTY_NOTICES, and LICENSE. The `files` field in
`package.json` is the allowlist; data directories, tests, desktop
assets, and environment files are never bundled.

The wrapper finds Python 3.10 or newer (`STYX_PYTHON` override;
Windows: `py -3`, then `python`, then `python3`; elsewhere
`python3`, then `python`), spawns `python -m styx_harness.cli`
with the bundled `src/` on `PYTHONPATH`, inherits stdio, forwards
SIGINT, SIGTERM, SIGHUP, and SIGQUIT, passes arguments through
unchanged, and reproduces the child exit code or terminating
signal. Missing or too-old Python exits 127 with the tried
interpreters listed.

Verify a tarball before any publish:

```
npm pack
mkdir /tmp/styx-clean && cd /tmp/styx-clean
npm init -y
npm install /path/to/styx-harness-0.2.0.tgz
./node_modules/.bin/styx --help
./node_modules/.bin/styx demo --workspace ./ws --data-dir ./data
printf '/status\n/exit\n' | ./node_modules/.bin/styx repl --provider mock --workspace ./ws --data-dir ./data
```

Publish steps (maintainer only, needs an npm account with publish
rights for `styx-harness` and an `NPM_TOKEN` secret; nothing is
published until the maintainer says so explicitly):

1. Bump the version in `package.json`, `pyproject.toml`,
   `desktop/package.json`, and `src/styx_harness/__init__.py`.
2. Update CHANGELOG.md.
3. Run the full test suite and the tarball verification above.
4. `npm publish --access public` (or the equivalent CI job with
   the token secret). Confirm the published version installs and
   `styx --version` matches.

## Desktop builds

```
cd desktop
npm install
npm run vendor     # copy Monaco and xterm assets into vendor/
npm start          # run from source
npm run pack:linux # dist/linux-unpacked
npm run pack:mac   # dist/mac*/Styx.app (dir target)
npm run pack:win   # Windows x64 zip (NSIS config also present)
```

The packaged app bundles the renderer files plus the Python core
as extra resources (`resources/src`), and spawns the system Python
the same way the npm wrapper does (Windows: `py -3` first,
`STYX_PYTHON` override). Delete `desktop/dist` before rebuilding
so a stale build can never be mistaken for current source; the
build output directory is gitignored.

Windows x64 status: the electron-builder configuration targets
x64 zip and NSIS, and the npm wrapper path (Node plus the `py`
launcher) is the supported Windows CLI route. A Windows desktop
binary must be built and smoke-tested on Windows (or a Windows CI
runner) before it is claimed as verified; building it from Linux
is not treated as verification here.

Zero-Python option (later): freeze the Python core per platform
(for example with PyInstaller) and ship it as an extra resource,
with the wrapper and Electron main preferring the frozen binary
when present. That removes the system Python requirement at the
cost of larger downloads and per-platform build machines.

## CI gate

`.github/workflows/ci.yml` runs on Linux and macOS: the unit
suite, JavaScript syntax checks, `npm pack`, a clean-install
smoke from the tarball (help, demo, REPL), a headless mock run,
and approval and replay checks. The browser surface stays out of
scope until this gate is green on both operating systems.

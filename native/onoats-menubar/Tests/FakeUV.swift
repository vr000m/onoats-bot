// A `uv` for the harnesses: it builds a small runtime and records how it was called.
// `<home>/control/<step>.sh` can change or fail a step.
import Foundation

private let fakeUV = #"""
#!/bin/bash
control="$HOME/control"
n=$(ls "$control/calls" | grep -c argv)
call="$control/calls/$n"
printf '%s\n' "$@" > "$call.argv"
env > "$call.env"
pwd > "$call.cwd"
last="${@: -1}"
case "$1" in
  --version) step=probe ;;
  venv) step=venv; venv="$last" ;;
  pip) venv="$(dirname "$(dirname "$4")")"
    case "$last" in onoats==*) step=onoats ;; *) step=packages ;; esac ;;
esac
if [ -f "$control/$step.sh" ]; then . "$control/$step.sh"; fi
case "$step" in
  probe) echo "uv 0.14.0" ;;
  venv)
    mkdir -p "$venv/bin" "$UV_PYTHON_INSTALL_DIR/py"
    echo interpreter > "$UV_PYTHON_INSTALL_DIR/py/python3"
    ln -s "$UV_PYTHON_INSTALL_DIR/py/python3" "$venv/bin/python"
    ln -s "$HOME/sentinel" "$venv/outside" ;;
  packages) mkdir -p "$UV_CACHE_DIR"; echo cached >> "$UV_CACHE_DIR/hits" ;;
  onoats)
    cat > "$venv/bin/onoats" <<CLI
#!/bin/bash
env > "$control/version.env"
pwd > "$control/version.cwd"
if [ -f "$control/version.sh" ]; then . "$control/version.sh"; exit; fi
echo "onoats ${last#onoats==}"
CLI
    chmod +x "$venv/bin/onoats" ;;
esac
"""#

/// The files that the app bundle brings, with the fake `uv`, in `home`. `native` is the
/// repository's folder with the real resource files.
func makeFakeBundle(in home: URL, native: URL) throws -> RuntimeBundle {
    let bundle = RuntimeBundle(
        uv: home.appendingPathComponent("App/Helpers/uv"),
        resources: home.appendingPathComponent("App/Resources"))
    for name in ["control/calls", "App/Helpers", "App/Resources", "Library/Application Support"] {
        try FileManager.default.createDirectory(
            at: home.appendingPathComponent(name), withIntermediateDirectories: true)
    }
    try Data("keep me".utf8).write(to: home.appendingPathComponent("sentinel"))
    try Data(fakeUV.utf8).write(to: bundle.uv)
    chmod(bundle.uv.path, 0o755)
    for name in ["requirements-runtime.txt", "requirements-whisper.txt",
                 "runtime-build-constraints.txt", "runtime-sdist-allow.txt"] {
        try FileManager.default.copyItem(
            at: native.appendingPathComponent(name),
            to: bundle.resources.appendingPathComponent(name))
    }
    return bundle
}

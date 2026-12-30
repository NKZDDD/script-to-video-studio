"""Create an allowlisted deployment zip, never package databases or local secrets."""
import argparse
import ast
import hashlib
from pathlib import Path
import zipfile


ROOT = Path(__file__).resolve().parents[1]
TOP = {"README.md", "API.md", "ADMIN-UPGRADE.md", "KEY-USAGE-UPGRADE.md", "KEY-LIBRARY-UPGRADE.md", "CLIENT-UPDATE-UPGRADE.md", "VERSION-CHECK-PAUSE.md", "TEST-BUILD-UPGRADE.md", "VERSION-UI-UPGRADE.md", "VALIDATION.md", "requirements.txt", "requirements-test.txt", "pytest.ini"}
TOP.add("VERSION-STATS-UPGRADE.md")
TOP.add("R2-UPGRADE.md")
TOP.add("PROVIDER-ADAPTER-UPGRADE.md")
TOP.add("REQUEST-LOGS-UPGRADE.md")
TOP.add("LLM-CONFIG-UPGRADE.md")
TOP.add("BATCH-CLIENT-UPGRADE.md")
TOP.add("APPLICATION-UPDATE-UPGRADE.md")
TOP.add("PROVIDER-MONITOR-UPGRADE.md")
TOP.add("CLIENT-REPORTS-UPGRADE.md")
TOP.add("MODEL-STATISTICS-UPGRADE.md")
TOP.add("KEY-MODEL-STATISTICS-UPGRADE.md")
TOP.add("BATCH-DIAGNOSTICS-UPGRADE.md")
TOP.add("INCREMENTAL-DIAGNOSTICS-UPGRADE.md")
TOP.add("REFRESH-DIAGNOSTICS-UPGRADE.md")
TOP.add("ACCOUNT-ROLES-UPGRADE.md")
TOP.add("TASK-CENTER-UPGRADE.md")
TOP.add("LOGIN-DIAGNOSTICS-UPGRADE.md")
TOP.add("APPLICATION-ACCESS-UPGRADE.md")
TOP.add("USAGE-FAILURES-UPGRADE.md")
TOP.add("QUOTA-UPGRADE.md")
TOP.add("PROVIDER-RELAY-UPGRADE.md")
TOP.add("REFERENCE-ROUTING-UPGRADE.md")
TOP.add("RECONCILIATION-UPGRADE.md")
TOP.add("GIT-DEPLOY.md")
TREES = {"studio_auth", "deploy", "examples", "tests", "tools"}
SUFFIXES = {".py", ".sh", ".service", ".timer", ".conf", ".html", ".css", ".js"}


def build(destination):
    files = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(ROOT)
        if len(relative.parts) == 1 and path.name in TOP:
            files.append((relative.as_posix(), path.read_bytes()))
        elif relative.parts[0] in TREES and path.suffix in SUFFIXES and "__pycache__" not in relative.parts:
            files.append((relative.as_posix(), path.read_bytes()))
    # Server relay imports only operator-installed implementations. Local config,
    # managed Key caches and client databases never belong to the runtime.
    core = ROOT / 'relay_runtime/core'
    if not core.is_dir():
        core = ROOT.parent / 'core'
    helpers = ('apiutil.py', 'reference_images.py', 'accounts.py',
               'model_catalog.py', 'store.py', 'local_timing.py')
    runtime_files = [core / name for name in helpers]
    registry = core / 'providers/__init__.py'
    if registry.exists():
        tree = ast.parse(registry.read_text('utf-8-sig'))
        names = next(
            ast.literal_eval(node.value) for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == '_BUILTIN_ORDER' for t in node.targets)
        )
        runtime_files.extend(core / 'providers' / (name + '.py') for name in ['base', *names])
    else:
        # Rebuilding an extracted deployment uses the operator's original manifest.
        for entry in (ROOT / 'SHA256SUMS').read_text('utf-8').splitlines():
            _, _, name = entry.partition('  relay_runtime/core/providers/')
            if name.endswith('.py') and name[:-3].isidentifier():
                runtime_files.append(core / 'providers' / name)
    for path in runtime_files:
        files.append(('relay_runtime/core/' + path.relative_to(core).as_posix(), path.read_bytes()))
    manifest = "".join(hashlib.sha256(data).hexdigest()+"  "+name+"\n" for name, data in files)
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files:
            entry = zipfile.ZipInfo("respect-studio-auth/"+name)
            entry.external_attr = (0o100755 if name.endswith(".sh") else 0o100644) << 16
            archive.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED)
        archive.writestr("respect-studio-auth/SHA256SUMS", manifest, compress_type=zipfile.ZIP_DEFLATED)
    return {"file": str(destination), "files": len(files)+1, "bytes": Path(destination).stat().st_size,
            "sha256": hashlib.sha256(Path(destination).read_bytes()).hexdigest()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    print(build(args.destination))

"""Run one installed adapter in a fresh process. No web-submitted Python is loaded."""

import base64
import importlib
import importlib.util
import ipaddress
import json
import os
import shutil
import socket
import sys
import types
from pathlib import Path


def package(name, directory):
    module = types.ModuleType(name)
    module.__path__ = [str(directory)]
    sys.modules[name] = module
    return module


def module(name, **members):
    obj = types.ModuleType(name)
    obj.__dict__.update(members)
    sys.modules[name] = obj
    return obj


def upstream_only(event, args):
    if event == "socket.connect":
        sock, addr = args
        if sock.family not in (socket.AF_INET, socket.AF_INET6):
            raise PermissionError("relay network")
        try:
            ip = ipaddress.ip_address(addr[0])
        except ValueError:
            raise PermissionError("relay unresolved address") from None
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise PermissionError("relay local address")


def adapter_for(body, root, folder, trace=None, uploads=None):
    package("core", root)
    providers = package("core.providers", root / "providers")
    module("core.paths")
    module("core.uploader", _upload_slot=uploads.reference if uploads else None)
    module(
        "core.probe",
        find_ffprobe=lambda: shutil.which("ffprobe"),
        find_ffmpeg=lambda: shutil.which("ffmpeg"),
    )

    def remember(task_id, **fields):
        if trace:
            trace.submitted = True
        (folder / "upstream.tmp").write_text(
            json.dumps({"task_id": str(task_id), "resume": fields}), encoding="utf-8"
        )
        (folder / "upstream.tmp").replace(folder / "upstream.json")

    module(
        "core.submitted",
        submitting=lambda: not (folder / "upstream.json").is_file(),
        remember=remember,
        discard=lambda: (folder / "upstream.json").unlink(missing_ok=True),
    )
    module(
        "core.request_trace",
        request_call=trace.wrapped if trace else lambda f: f,
        download_call=(lambda f: trace.wrapped(f, download=True)) if trace else lambda f: f,
        observe_request=lambda *a: None,
        observe_response=lambda *a: None,
    )
    from core.providers.base import Provider

    row = body["entry"]
    adapter = importlib.import_module("core.providers." + row["module"])
    cls = getattr(adapter, row["class"])
    if (
        not isinstance(cls, type)
        or not issubclass(cls, Provider)
        or cls.__module__ != adapter.__name__
        or cls.id != row["id"]
    ):
        raise ValueError("provider mismatch")
    providers.REGISTRY = {cls.id: cls}
    providers.resolve_id = lambda pid: pid
    credential = body["credential"]
    if cls.per_account_serial:
        from core.accounts import parse_accounts

        accounts = parse_accounts(credential)
        if not accounts:
            raise ValueError("account missing")
        index = int(folder.name.replace("-", ""), 16) if body["kind"] in ("image", "video") else 0
        credential = accounts[index % len(accounts)].api_key
    return cls(api_key=credential, base_url=body["base"], proxy="direct", timeout=900)


def execute(body, root, folder):
    if body["kind"] == "catalog":
        return run_adapter(body, root, folder)
    # The isolated interpreter excludes the script directory from sys.path.
    def adjacent(name):
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
        implementation = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(implementation)
        return implementation

    uploads = adjacent("relay_uploads").UploadQueue(folder)
    trace = adjacent("relay_trace").UpstreamTrace(folder, clock=uploads.network_clock)
    with uploads.transport(), trace.transport():
        try:
            return run_adapter(body, root, folder, trace, uploads)
        except Exception as exc:
            trace.adapter_error(exc)
            raise


def run_adapter(body, root, folder, trace=None, uploads=None):
    provider = adapter_for(body, root, folder, trace, uploads)
    from core import model_catalog, providers
    from core.providers.base import ImageTask, VideoTask

    cls = type(provider)
    if body["kind"] == "catalog":
        if cls.id in ("hvtald", "xmd"):
            cap = provider.capabilities()
            return {
                "rows": [
                    {"id": name, "type": kind}
                    for kind in cls.supports
                    for name in cap.get(kind, {}).get("models", ())
                ]
            }
        module("core.cloud_adapters", module=lambda pid: sys.modules[cls.__module__])
        providers.build = lambda *args: provider
        result = model_catalog.fetch_direct(
            cls.id, {"api_key": provider.session.api_key, "base_url": body["base"], "proxy": "direct"}
        )
        if not result.get("ok"):
            raise ValueError("catalog unavailable")
        return {"rows": result["rows"], "strict": result.get("strict", False)}
    payload = json.loads((folder / "payload").read_bytes())
    kind = body["kind"]
    if provider.needs_bytes(payload["model"]):
        refs = []
        for index, ref in enumerate(payload.get("refs", [])):
            if ref.startswith("data:image/"):
                header, encoded = ref.split(",", 1)
                extension = header.partition("/")[2].partition(";")[0]
                path = folder / f"ref-{index}.{extension}"
                path.write_bytes(base64.b64decode(encoded, validate=True))
                ref = str(path)
            refs.append(ref)
        payload["refs"] = refs
    task = (ImageTask if kind == "image" else VideoTask)(**payload)
    dest = folder / ("result.png" if kind == "image" else "result.mp4")
    generate = provider.generate_image if kind == "image" else provider.generate_video
    generate(task, str(dest), log=lambda *args: None, poll_timeout=2400)
    from core.apiutil import _check_saved

    if trace:
        trace.last_stage = "download"
    _check_saved(str(dest), "relay")
    return {"state": "ready"}


if __name__ == "__main__":
    spec = json.load(sys.stdin)
    directory = Path.cwd()
    try:
        sys.addaudithook(upstream_only)
        result = execute(spec, Path(sys.argv[1]), directory)
    except Exception as exc:  # noqa: BLE001 - adapter failures cross a process boundary
        # No raw provider exceptions: some include signed URLs, keys or prompts.
        status = getattr(exc, "status", 0)
        definite = getattr(exc, "provider_task_failed", False) or (
            status in (400, 401, 403, 404, 413, 415, 422) and not (directory / "upstream.json").exists()
        )
        result = {
            "state": "failed" if definite else "unknown",
            "status": status if isinstance(status, int) else 0,
        }
    (directory / "reply.tmp").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    os.replace(directory / "reply.tmp", directory / "reply.json")

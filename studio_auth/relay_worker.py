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
    if cls.per_account_serial and body["kind"] != "reference_capability":
        from core.accounts import parse_accounts

        accounts = parse_accounts(credential)
        if not accounts:
            raise ValueError("account missing")
        index = int(folder.name.replace("-", ""), 16) if body["kind"] in ("image", "video") else 0
        credential = accounts[index % len(accounts)].api_key
    return cls(api_key=credential, base_url=body["base"], proxy="direct", timeout=900)


def execute(body, root, folder):
    if body["kind"] in ("catalog", "reference_ticket", "reference_capability"):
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


def prepare_references(body, payload, provider, folder=None):
    kind = body["kind"]
    mode = body.get("reference_mode", "auto")
    prepared = body.get("prepared", {})
    if mode.endswith("_r2") and payload.get("refs") and not provider.accepts_url(payload["model"], kind):
        raise ValueError("Model cannot accept storage URLs")
    if mode != "auto":
        import requests
        for slot, ticket in enumerate(body.get("video_tickets", [])):
            with (folder / f"ref-video-{slot}").open("rb") as stream:
                with requests.put(ticket["upload_url"], headers=ticket["headers"], data=stream,
                                  timeout=(180, 180), allow_redirects=False) as response:
                    if not 200 <= response.status_code < 300:
                        raise ValueError(f"R2 video upload returned HTTP {response.status_code}")
            payload["extra"]["video_refs"][slot] = ticket["url"]
        for i, ref in enumerate(payload.get("refs", [])):
            item = prepared.get(str(i))
            if item:
                if mode == "server_r2":
                    data = base64.b64decode(ref.split(",", 1)[1], validate=True)
                    with requests.put(item["upload_url"], headers=item["headers"], data=data,
                                      timeout=(180, 180), allow_redirects=False) as response:
                        if not 200 <= response.status_code < 300:
                            response.raise_for_status()
                            raise ValueError("R2 upload rejected")
                payload["refs"][i] = item["url"]
        if mode == "client_native":
            # Only values issued and retained by this server for this exact job.
            allowed = {item["url"] for item in prepared.values()}
            if any(ref not in allowed for ref in payload.get("refs", [])):
                raise ValueError("Unknown native reference")
            provider._native_reference_urls = lambda refs, log, cancel: list(refs)


def run_adapter(body, root, folder, trace=None, uploads=None):
    provider = adapter_for(body, root, folder, trace, uploads)
    from core import model_catalog, providers
    from core.providers.base import ImageTask, VideoTask

    cls = type(provider)
    if body["kind"] == "reference_capability":
        try:
            caps = provider.capabilities()
        except NotImplementedError:
            caps = {}
        media_types = [k for k in cls.supports if body["model"] in (caps.get(k) or {}).get("models", ())]
        return {"url_supported": all(provider.accepts_url(body["model"], k) for k in (media_types or cls.supports))}
    if body["kind"] == "reference_ticket":
        ticket = provider.session.request("POST", "/v1/images/uploads", json_body=body["metadata"],
                                          timeout=25, retries=0, submit=False)
        return {k: ticket[k] for k in ("url", "upload_url", "headers")}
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
    try:
        prepare_references(body, payload, provider, folder)
    except Exception as exc:
        # No generation request has been issued during ticket resolution or the R2 PUT.
        exc.provider_task_failed = True
        raise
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

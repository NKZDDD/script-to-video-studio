"""Exercise the shipped admin page against local API fixtures."""
from pathlib import Path
from urllib.parse import urlparse

import pytest


def test_provider_page_layout_and_routes():
    pw = pytest.importorskip("playwright.sync_api")
    web = Path(__file__).resolve().parents[1] / "studio_auth/web"
    root = "http://localhost:9723/admin/"
    providers = [{"id": pid, "name": name} for pid, name in
                 [("julun", "巨轮"), ("cangyuan", "沧元算力"), ("other", "其他服务商")]]
    bundle = dict(sha256="a"*64, version="test", providers=providers, created_at=0)
    data = dict(active=bundle["sha256"], bundles=[bundle], reference_routes=[],
                routes=[dict(application="batch", provider="cangyuan")])
    def serve(route):
        path = urlparse(route.request.url).path.removeprefix("/admin/")
        if not path.startswith("api/"):
            file = web / (path or "index.html")
            route.fulfill(path=file)
        elif path == "api/me":
            route.fulfill(json=dict(role="admin", username="admin", csrf_token="fixture"))
        elif path == "api/adapters/reference-route":
            body = dict(route.request.post_data_json)
            assert body.pop("sha256") == data["active"]
            data["reference_routes"] = [body]
            route.fulfill(json=dict(ok=True))
        elif path == "api/adapters":
            route.fulfill(json=data)
        else:
            route.fulfill(json=dict(users=[], total=0, application="", server_time=1))

    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport=dict(width=1354, height=784))
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route(root+"**", serve)
        page.goto(root)
        page.locator("#adapter-library").click()
        f = page.locator("[data-ref-form]")
        pw.expect(f).to_be_visible()
        pw.expect(page.locator("#workspace")).to_be_hidden()
        provider = f.locator("[name=provider]")
        for app in ("studio", "batch"):
            f.locator("[name=application]").select_option(app)
            assert provider.locator("option").count() == len(providers)
        f.locator("[name=application]").select_option("studio")
        provider.select_option("julun")
        pw.expect(f.locator("[data-route-state]")).to_contain_text("直连")
        f.locator("[name=model]").fill("model-one")
        pw.expect(f.locator("[data-video-route]")).to_contain_text("该服务商的视频需走 R2")
        pw.expect(f.locator("[name=mode]")).to_have_value("auto")
        assert data["reference_routes"] == []
        f.locator("[name=mode]").select_option("server_r2")
        pw.expect(f.locator("[data-video-route]")).to_contain_text("服务器")
        f.locator("[name=mode]").select_option("client_r2")
        pw.expect(f.locator("[data-video-route]")).to_contain_text("客户机")
        f.get_by_role("button").click()
        pw.expect(page.locator("[data-adapter-message]")).to_contain_text("已保存")
        assert data["reference_routes"] == [dict(application="studio", provider="julun",
                                                 model="model-one", mode="client_r2")]
        pw.expect(f.locator("[name=mode]")).to_have_value("client_r2")
        for width in (1354, 390):
            page.set_viewport_size(dict(width=width, height=784))
            fields = f.locator("select,input").all()
            boxes = [x.bounding_box() for x in fields]
            assert all(36 <= x["height"] <= 48 and x["x"] + x["width"] <= width for x in boxes)
            assert (boxes[0]["y"] == boxes[1]["y"]) == (width > 650)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("link", name="返回账号管理").click()
        pw.expect(page.locator("#workspace")).to_be_visible()
        page.go_back()
        pw.expect(f).to_be_visible()
        page.reload()
        pw.expect(f).to_be_visible()
        page.evaluate("locked()")
        pw.expect(page.locator("#adapter-manager")).to_be_hidden()
        assert not page.locator("[data-ref-form]").count()
        assert not errors
        browser.close()

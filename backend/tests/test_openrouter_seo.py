import json

import pytest

from app.services.openrouter import OpenRouterError, OpenRouterService
from app.services.seo import SEOResult, SEOService, sanitize_html


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


@pytest.mark.asyncio
async def test_openrouter_missing_key(monkeypatch):
    from app.shopify.config import settings
    monkeypatch.setattr(settings, "openrouter_api_key", "")
    with pytest.raises(OpenRouterError, match="not configured"):
        await OpenRouterService().list_models()


@pytest.mark.asyncio
async def test_openrouter_timeout_retries(monkeypatch):
    import httpx
    from app.shopify.config import settings
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    calls = {"n": 0}

    class FakeClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def request(self, *args, **kwargs):
            calls["n"] += 1
            raise httpx.TimeoutException("timeout")

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    with pytest.raises(OpenRouterError, match="request failed"):
        await OpenRouterService().list_models()
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_openrouter_api_failure(monkeypatch):
    from app.shopify.config import settings
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    service = OpenRouterService()
    async def fake_request(*args, **kwargs): return FakeResponse(503, {"error": "upstream"})
    monkeypatch.setattr(service, "_request", fake_request)
    with pytest.raises(OpenRouterError, match="HTTP 503"):
        await service.list_models()


@pytest.mark.asyncio
async def test_generate_image_uses_reference_image(monkeypatch):
    from app.shopify.config import settings
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(settings, "openrouter_image_model", "test/image-model")
    service = OpenRouterService()
    captured = {}

    async def fake_request(method, path, **kwargs):
        captured.update(method=method, path=path, payload=kwargs["json"])
        return FakeResponse(200, {"data": [{"b64_json": "ZmFrZQ==", "media_type": "image/png"}]})

    monkeypatch.setattr(service, "_request", fake_request)
    image_url, model, latency = await service.generate_image(
        "Enhance this existing product photo", reference_url="https://cdn.example/product.png"
    )
    assert captured["method"] == "POST"
    assert captured["path"] == "/images"
    assert captured["payload"]["model"] == "test/image-model"
    assert captured["payload"]["input_references"] == [{
        "type": "image_url",
        "image_url": {"url": "https://cdn.example/product.png"},
    }]
    assert image_url == "data:image/png;base64,ZmFrZQ=="
    assert model == "test/image-model"
    assert latency >= 0


@pytest.mark.asyncio
async def test_generate_image_without_reference_omits_input_references(monkeypatch):
    from app.shopify.config import settings
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(settings, "openrouter_image_model", "test/image-model")
    service = OpenRouterService()

    async def fake_request(method, path, **kwargs):
        assert path == "/images"
        assert "input_references" not in kwargs["json"]
        return FakeResponse(200, {"data": [{"b64_json": "ZmFrZQ==", "media_type": "image/webp"}]})

    monkeypatch.setattr(service, "_request", fake_request)
    image_url, _, _ = await service.generate_image("Generate a product image")
    assert image_url == "data:image/webp;base64,ZmFrZQ=="


@pytest.mark.asyncio
async def test_generate_image_rejects_upstream_failure(monkeypatch):
    from app.shopify.config import settings
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    service = OpenRouterService()

    async def fake_request(*args, **kwargs): return FakeResponse(402, {"error": "credits"})

    monkeypatch.setattr(service, "_request", fake_request)
    with pytest.raises(OpenRouterError, match="image-model discovery failed: HTTP 402"):
        await service.generate_image("Enhance this image", reference_url="https://cdn.example/product.png")


@pytest.mark.asyncio
async def test_malformed_ai_json(monkeypatch):
    from app.shopify.config import settings
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    service = OpenRouterService()
    async def fake_request(*args, **kwargs):
        return FakeResponse(200, {"choices": [{"message": {"content": "not json"}}]})
    monkeypatch.setattr(service, "_request", fake_request)
    with pytest.raises(OpenRouterError, match="malformed JSON"):
        await service.chat_json([{"role": "user", "content": "test"}], model="test/model")


def test_schema_validation_and_html_sanitization():
    clean = sanitize_html('<p>Hello</p><script>alert(1)</script><a href="javascript:bad">x</a><strong>World</strong>')
    assert "script" not in clean
    assert "javascript" not in clean
    assert "<strong>World</strong>" in clean
    with pytest.raises(Exception):
        SEOResult.model_validate({"seo_score": 101})


@pytest.mark.asyncio
async def test_seo_generation_validates_result(monkeypatch):
    class FakeAI:
        async def chat_json(self, messages, model=None):
            return ({
                "seo_title": "Great Product | Store",
                "meta_description": "A useful product for shoppers looking for this category.",
                "optimized_title": "Great Product",
                "optimized_description_html": "<p>Useful <strong>product</strong> details.</p><script>x</script>",
                "keywords": ["great product"], "tags": ["featured"],
                "handle_suggestion": "great-product", "image_alt_text": ["Great product"],
                "social_title": "Meet Great Product", "social_description": "Discover Great Product.",
                "seo_score": 86, "issues": [], "recommendations": ["Use a primary keyword"],
            }, "test/free-model", 12.3)

    result, model, latency = await SEOService(FakeAI()).generate({"id": "1", "title": "Great Product"})
    assert result.seo_score == 86
    assert "script" not in result.optimized_description_html
    assert model == "test/free-model"
    assert latency == 12.3


@pytest.mark.asyncio
async def test_chat_text_reports_model_selected_by_provider_failover(monkeypatch):
    service = OpenRouterService()

    async def fake_request(*args, **kwargs):
        return FakeResponse(200, {
            "model": "fallback/actually-used-model",
            "choices": [{"message": {"content": "A grounded answer."}}],
        })

    monkeypatch.setattr(service, "_request", fake_request)
    answer, model, _latency = await service.chat_text(
        [{"role": "user", "content": "hello"}],
        model="primary/requested-model",
    )
    assert answer == "A grounded answer."
    assert model == "fallback/actually-used-model"


@pytest.mark.asyncio
async def test_chat_json_reports_model_selected_by_provider_failover(monkeypatch):
    service = OpenRouterService()

    async def fake_request(*args, **kwargs):
        return FakeResponse(200, {
            "model": "fallback/actually-used-model",
            "choices": [{"message": {"content": json.dumps({"ok": True})}}],
        })

    monkeypatch.setattr(service, "_request", fake_request)
    result, model, _latency = await service.chat_json(
        [{"role": "user", "content": "return json"}],
        model="primary/requested-model",
    )
    assert result == {"ok": True}
    assert model == "fallback/actually-used-model"


def test_seo_meta_description_fallback_is_in_recommended_length():
    from app.services.seo import _build_meta_description, _build_seo_title

    product = {"title": "The Inventory Not Tracked Snowboard", "productType": "Snowboard", "vendor": "SafeNestT"}
    description = _build_meta_description(product)
    title = _build_seo_title(product)
    assert 120 <= len(description) <= 160
    assert "Inventory Not Tracked Snowboard" in description
    assert 30 <= len(title) <= 70
    assert title.casefold().count("snowboard") == 1


def test_marketing_prompt_includes_campaign_brief_without_promoting_it_to_product_facts():
    from app.services.seo import marketing_prompt

    messages = marketing_prompt(
        {"id": "gid://shopify/Product/1", "title": "Ceramic Pour Over", "descriptionHtml": "<p>A ceramic pour-over brewer for preparing coffee at home.</p>"},
        merchant_notes=["Brand voice: helpful"],
        campaign_brief={"objective": "awareness", "audience": "New home coffee brewers", "tone": "educational"},
    )

    system_prompt = messages[0]["content"]
    user_prompt = messages[1]["content"]
    assert "not verified product facts" in system_prompt
    assert '"objective": "awareness"' in user_prompt
    assert '"audience": "New home coffee brewers"' in user_prompt
    assert '"tone": "educational"' in user_prompt

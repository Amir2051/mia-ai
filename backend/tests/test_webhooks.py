import base64
import hashlib
import hmac
import json

import pytest
from app.shopify.config import settings as router_settings


def test_webhook_requires_headers(client):
    response = client.post(
        "/api/webhooks",
        content=b'{"id":123}',
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Missing webhook headers"


def test_webhook_without_shopify_secret(client):
    original_secret = router_settings.shopify_api_secret
    router_settings.shopify_api_secret = ""

    try:
        response = client.post(
            "/api/webhooks",
            headers={
                "X-Shopify-Topic": "products/create",
                "X-Shopify-Shop-Domain": "example.myshopify.com",
                "X-Shopify-Event-Id": "event-123",
            },
            content=json.dumps({"id": 123}).encode(),
        )

        assert response.status_code == 503
        assert response.json()["detail"] == "Webhook verification is not configured"
    finally:
        router_settings.shopify_api_secret = original_secret


def test_webhook_rejects_missing_signature_when_secret_configured(client):
    original_secret = router_settings.shopify_api_secret
    router_settings.shopify_api_secret = "test-secret"

    try:
        response = client.post(
            "/api/webhooks",
            headers={
                "X-Shopify-Topic": "products/create",
                "X-Shopify-Shop-Domain": "example.myshopify.com",
                "X-Shopify-Event-Id": "event-123",
            },
            content=b'{"id":123}',
        )

        assert response.status_code == 401
        assert response.json()["detail"] == "Invalid webhook signature"
    finally:
        router_settings.shopify_api_secret = original_secret


def test_webhook_rejects_invalid_signature(client):
    original_secret = router_settings.shopify_api_secret
    router_settings.shopify_api_secret = "test-secret"

    try:
        response = client.post(
            "/api/webhooks",
            headers={
                "X-Shopify-Topic": "products/create",
                "X-Shopify-Shop-Domain": "example.myshopify.com",
                "X-Shopify-Event-Id": "event-123",
                "X-Shopify-Hmac-SHA256": "bad-signature",
            },
            content=b'{"id":123}',
        )

        assert response.status_code == 401
        assert response.json()["detail"] == "Invalid webhook signature"
    finally:
        router_settings.shopify_api_secret = original_secret


def test_webhook_accepts_valid_signature(client):
    original_secret = router_settings.shopify_api_secret
    router_settings.shopify_api_secret = "test-secret"

    body = b'{"id":123,"title":"Test Product"}'
    signature = base64.b64encode(
        hmac.new(
            b"test-secret",
            body,
            hashlib.sha256,
        ).digest()
    ).decode()

    try:
        response = client.post(
            "/api/webhooks",
            headers={
                "X-Shopify-Topic": "products/create",
                "X-Shopify-Shop-Domain": "example.myshopify.com",
                "X-Shopify-Event-Id": "event-123",
                "X-Shopify-Hmac-SHA256": signature,
            },
            content=body,
        )

        assert response.status_code == 200
        assert response.json()["status"] == "received"
    finally:
        router_settings.shopify_api_secret = original_secret


def _signed_headers(topic, shop, event_id, body, secret="test-secret"):
    signature = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    return {
        "X-Shopify-Topic": topic,
        "X-Shopify-Shop-Domain": shop,
        "X-Shopify-Event-Id": event_id,
        "X-Shopify-Hmac-SHA256": signature,
        "Content-Type": "application/json",
    }


def test_gdpr_compliance_webhooks_accept_valid_hmac(client):
    import asyncio
    from app.models.database import AsyncSessionLocal
    from app.models.schemas import Shop

    async def seed():
        async with AsyncSessionLocal() as db:
            db.add(Shop(shop_domain="example.myshopify.com", is_active=True))
            await db.commit()

    asyncio.run(seed())
    router_settings.shopify_api_secret = "test-secret"
    try:
        for index, topic in enumerate(("customers/data_request", "customers/redact", "shop/redact"), 1):
            body = json.dumps({
                "shop_id": 123,
                "shop_domain": "example.myshopify.com",
                "customer": {"id": 456, "email": "customer@example.com", "phone": "+15555555555"},
                "orders_requested": [789],
            }).encode()
            response = client.post("/api/webhooks", headers=_signed_headers(topic, "example.myshopify.com", f"gdpr-{index}", body), content=body)
            assert response.status_code == 200, (topic, response.text)
            assert response.json()["processed"] is True
    finally:
        router_settings.shopify_api_secret = "test-secret"


def test_gdpr_webhooks_reject_invalid_hmac(client):
    router_settings.shopify_api_secret = "test-secret"
    body = b'{"shop_id":123}'
    for topic in ("customers/data_request", "customers/redact", "shop/redact"):
        headers = _signed_headers(topic, "example.myshopify.com", f"bad-{topic}", body)
        headers["X-Shopify-Hmac-SHA256"] = "invalid"
        response = client.post("/api/webhooks", headers=headers, content=body)
        assert response.status_code == 401


def test_shop_redact_deletes_all_shop_owned_records(client):
    import asyncio
    from sqlalchemy import select
    from app.models.database import AsyncSessionLocal
    from app.models.schemas import AppSetting, AuditLog, CampaignAttribution, ProductImport, Shop, ShopSession, SyncJob, WebhookEvent

    async def seed():
        async with AsyncSessionLocal() as db:
            shop = Shop(shop_domain="erase-me.myshopify.com", is_active=True)
            db.add(shop)
            await db.flush()
            shop_id = shop.id
            db.add_all([
                ShopSession(shop_id=shop_id, session_token="session-erase", is_valid=True),
                ProductImport(shop_id=shop_id, source="test", status="pending", sync_status="pending"),
                SyncJob(shop_id=shop_id, entity="products", status="queued"),
                AppSetting(shop_id=shop_id, key="test", value_json="{}"),
                WebhookEvent(shop_id=shop_id, topic="products/update", event_id="seed-event", payload_json="{}"),
                AuditLog(shop_id=shop_id, action="shopify.products.update", entity_type="product", entity_id="1", details_json="{}"),
            ])
            await db.commit()
            return shop_id

    async def counts(shop_id):
        async with AsyncSessionLocal() as db:
            values = {}
            for model in (Shop, ShopSession, ProductImport, SyncJob, AppSetting, WebhookEvent, AuditLog, CampaignAttribution):
                result = await db.execute(select(model).where(model.shop_id == shop_id) if model is not Shop else select(model).where(model.id == shop_id))
                values[model.__name__] = len(result.scalars().all())
            return values

    shop_id = asyncio.run(seed())
    router_settings.shopify_api_secret = "test-secret"
    body = b'{"shop_id":123,"shop_domain":"erase-me.myshopify.com"}'
    response = client.post("/api/webhooks", headers=_signed_headers("shop/redact", "erase-me.myshopify.com", "erase-event", body), content=body)
    assert response.status_code == 200
    assert all(value == 0 for value in asyncio.run(counts(shop_id)).values())


def test_customer_redact_removes_legacy_pii_records(client):
    import asyncio
    from sqlalchemy import select
    from app.models.database import AsyncSessionLocal
    from app.models.schemas import AuditLog, Shop, WebhookEvent

    target_email = "cust_omer@example.com"
    near_match_email = "custXomer@example.com"

    async def seed():
        async with AsyncSessionLocal() as db:
            shop = Shop(shop_domain="customer-redact.myshopify.com", is_active=True)
            db.add(shop)
            await db.flush()
            db.add_all([
                WebhookEvent(
                    shop_id=shop.id,
                    topic="orders/create",
                    event_id="legacy-target",
                    payload_json=json.dumps({
                        "customer": {"id": 456, "email": target_email.upper()}
                    }),
                ),
                WebhookEvent(
                    shop_id=shop.id,
                    topic="orders/create",
                    event_id="legacy-near-match",
                    payload_json=json.dumps({
                        "customer": {"id": 987, "email": near_match_email}
                    }),
                ),
                AuditLog(
                    shop_id=shop.id,
                    action="legacy.customer",
                    entity_type="customer",
                    entity_id="456",
                    details_json=json.dumps({"email": target_email.upper()}),
                ),
                AuditLog(
                    shop_id=shop.id,
                    action="legacy.email_entity",
                    entity_type="customer",
                    entity_id=target_email.upper(),
                    details_json="{}",
                ),
                AuditLog(
                    shop_id=shop.id,
                    action="legacy.near_match",
                    entity_type="customer",
                    entity_id=near_match_email,
                    details_json=json.dumps({"email": near_match_email}),
                ),
            ])
            await db.commit()
            return shop.id

    async def remaining(shop_id):
        async with AsyncSessionLocal() as db:
            events = (await db.execute(
                select(WebhookEvent).where(WebhookEvent.shop_id == shop_id)
            )).scalars().all()
            audits = (await db.execute(
                select(AuditLog).where(AuditLog.shop_id == shop_id)
            )).scalars().all()
            return [(e.payload_json, e.event_id) for e in events], [
                (a.action, a.details_json, a.entity_id) for a in audits
            ]

    shop_id = asyncio.run(seed())
    router_settings.shopify_api_secret = "test-secret"
    body = json.dumps({
        "customer": {"id": 456, "email": target_email}
    }).encode()
    response = client.post(
        "/api/webhooks",
        headers=_signed_headers(
            "customers/redact",
            "customer-redact.myshopify.com",
            "redact-event",
            body,
        ),
        content=body,
    )
    assert response.status_code == 200

    events, audits = asyncio.run(remaining(shop_id))
    # The actual customer's legacy event is erased, while an address that
    # differs only at the SQL LIKE wildcard position remains untouched.
    assert {event_id for _, event_id in events} == {
        "legacy-near-match",
        "redact-event",
    }
    assert any(
        action == "legacy.near_match"
        and near_match_email in details_json
        and entity_id == near_match_email
        for action, details_json, entity_id in audits
    )
    assert any(
        action == "privacy.customer_redact" and entity_id is None
        for action, _, entity_id in audits
    )
    assert len(audits) == 2



def test_orders_create_records_only_utm_campaign_aggregates_and_is_idempotent(client):
    import asyncio
    from sqlalchemy import select
    from app.models.database import AsyncSessionLocal
    from app.models.schemas import CampaignAttribution, Shop

    domain = "campaign-attribution-webhook.myshopify.com"
    async def seed():
        async with AsyncSessionLocal() as db:
            shop = Shop(shop_domain=domain, is_active=True)
            db.add(shop)
            await db.commit()
            return shop.id

    shop_id = asyncio.run(seed())
    router_settings.shopify_api_secret = "test-secret"
    tagged = {
        "id": 1001,
        "created_at": "2026-12-08T12:00:00Z",
        "landing_site": "/products/garden-kit?utm_source=mia&utm_medium=social&utm_campaign=mia-campaign-123&utm_content=product-1",
        "total_price": "42.50",
        "currency": "USD",
        "customer": {"id": 999, "email": "private@example.com"},
    }
    body = json.dumps(tagged).encode()
    first = client.post("/api/webhooks", headers=_signed_headers("orders/create", domain, "order-event-1001", body), content=body)
    assert first.status_code == 200, first.text
    duplicate = client.post("/api/webhooks", headers=_signed_headers("orders/create", domain, "order-event-1001", body), content=body)
    assert duplicate.status_code == 200 and duplicate.json().get("duplicate") is True

    second_payload = {**tagged, "id": 1002, "total_price": "10.00", "customer": {"id": 998, "email": "another-private@example.com"}}
    second_body = json.dumps(second_payload).encode()
    second = client.post("/api/webhooks", headers=_signed_headers("orders/create", domain, "order-event-1002", second_body), content=second_body)
    assert second.status_code == 200, second.text

    untagged = {"id": 1003, "total_price": "99.00", "currency": "USD", "landing_site": "/products/garden-kit"}
    untagged_body = json.dumps(untagged).encode()
    response = client.post("/api/webhooks", headers=_signed_headers("orders/create", domain, "order-event-1003", untagged_body), content=untagged_body)
    assert response.status_code == 200, response.text

    async def read_rows():
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(CampaignAttribution).where(CampaignAttribution.shop_id == shop_id))
            return result.scalars().all()
    rows = asyncio.run(read_rows())
    assert len(rows) == 1
    assert rows[0].campaign == "mia-campaign-123"
    assert rows[0].source == "mia"
    assert rows[0].medium == "social"
    assert rows[0].attributed_orders == 2
    assert float(rows[0].attributed_order_value) == 52.5
    assert "private@example.com" not in str(rows[0].__dict__)


def test_campaign_utm_extraction_requires_campaign_source_and_medium():
    from app.routers.webhooks import _campaign_utm_values
    assert _campaign_utm_values({"landing_site": "/?utm_campaign=x&utm_source=mia"}) is None
    assert _campaign_utm_values({"landing_site": "/?utm_campaign=x&utm_source=mia&utm_medium=social"}) == {
        "campaign": "x", "source": "mia", "medium": "social",
    }

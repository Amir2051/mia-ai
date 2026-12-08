import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select


def _seed_shop(domain):
    from app.models.database import AsyncSessionLocal
    from app.models.schemas import Shop
    async def run():
        async with AsyncSessionLocal() as db:
            row = (await db.execute(select(Shop).where(Shop.shop_domain == domain))).scalar_one_or_none()
            if row is None:
                row = Shop(shop_domain=domain, access_token_encrypted="encrypted-test-token", is_active=True)
                db.add(row)
                await db.commit()
            return row.id
    return asyncio.run(run())


def _auth(client, domain):
    from app.auth.dependencies import CurrentUser, get_optional_shop
    client.app.dependency_overrides[get_optional_shop] = lambda: CurrentUser(shop_domain=domain)


def _payload():
    return {
        "action_type": "shopify_product_channels",
        "idempotency_key": "product-channel-test-0001",
        "payload": {
            "product_id": "gid://shopify/Product/123",
            "publication_ids": ["gid://shopify/Publication/1"],
            "publish": True,
        },
    }


def test_publishing_request_requires_approval_and_executes_once(client, monkeypatch):
    from app.routers import publishing
    domain = "publishing-lifecycle.myshopify.com"
    _seed_shop(domain)
    _auth(client, domain)
    calls = []
    async def fake_perform(job, shop, current, db):
        calls.append(job.id)
        return {"provider": "shopify", "publication_count": 1}
    monkeypatch.setattr(publishing, "_perform_action", fake_perform)
    try:
        created = client.post("/api/publishing/requests", json=_payload())
        assert created.status_code == 201, created.text
        action = created.json()["action"]
        assert action["status"] == "pending_approval"
        blocked = client.post(f"/api/publishing/requests/{action['id']}/execute")
        assert blocked.status_code == 409
        approved = client.post(f"/api/publishing/requests/{action['id']}/approve")
        assert approved.status_code == 200, approved.text
        assert approved.json()["action"]["status"] == "approved"
        executed = client.post(f"/api/publishing/requests/{action['id']}/execute")
        assert executed.status_code == 200, executed.text
        assert executed.json()["action"]["status"] == "published"
        duplicate = client.post(f"/api/publishing/requests/{action['id']}/execute")
        assert duplicate.status_code == 409
        assert calls == [action["id"]]
    finally:
        client.app.dependency_overrides.clear()


def test_same_idempotency_key_returns_existing_but_conflicting_payload_is_rejected(client):
    domain = "publishing-idempotency.myshopify.com"
    _seed_shop(domain)
    _auth(client, domain)
    try:
        first = client.post("/api/publishing/requests", json=_payload())
        assert first.status_code == 201, first.text
        repeated = client.post("/api/publishing/requests", json=_payload())
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["created"] is False
        assert repeated.json()["action"]["id"] == first.json()["action"]["id"]
        different = _payload()
        different["payload"]["publish"] = False
        conflict = client.post("/api/publishing/requests", json=different)
        assert conflict.status_code == 409
    finally:
        client.app.dependency_overrides.clear()


def test_publishing_action_is_merchant_scoped(client):
    owner = "publishing-owner.myshopify.com"
    other = "publishing-other.myshopify.com"
    _seed_shop(owner)
    _seed_shop(other)
    _auth(client, owner)
    created = client.post("/api/publishing/requests", json=_payload())
    assert created.status_code == 201, created.text
    action_id = created.json()["action"]["id"]
    _auth(client, other)
    try:
        assert client.get(f"/api/publishing/requests/{action_id}").status_code == 404
        assert client.post(f"/api/publishing/requests/{action_id}/approve").status_code == 404
        assert client.post(f"/api/publishing/requests/{action_id}/execute").status_code == 404
        assert all(a["id"] != action_id for a in client.get("/api/publishing/requests").json()["actions"])
    finally:
        client.app.dependency_overrides.clear()


def test_ambiguous_provider_failure_moves_to_needs_review_and_cannot_retry(client, monkeypatch):
    from app.routers import publishing
    domain = "publishing-ambiguous.myshopify.com"
    _seed_shop(domain)
    _auth(client, domain)
    calls = []
    async def ambiguous(job, shop, current, db):
        calls.append(job.id)
        raise TimeoutError("simulated provider timeout")
    monkeypatch.setattr(publishing, "_perform_action", ambiguous)
    try:
        created = client.post("/api/publishing/requests", json=_payload())
        action_id = created.json()["action"]["id"]
        assert client.post(f"/api/publishing/requests/{action_id}/approve").status_code == 200
        response = client.post(f"/api/publishing/requests/{action_id}/execute")
        assert response.status_code == 502
        status_response = client.get(f"/api/publishing/requests/{action_id}")
        assert status_response.json()["action"]["status"] == "needs_review"
        assert "do not retry" in status_response.json()["action"]["error"].lower()
        assert client.post(f"/api/publishing/requests/{action_id}/execute").status_code == 409
        assert calls == [action_id]
    finally:
        client.app.dependency_overrides.clear()


def test_direct_mutation_routes_require_approval(client):
    domain = "publishing-direct-block.myshopify.com"
    _seed_shop(domain)
    _auth(client, domain)
    response = client.post("/api/social/meta/facebook/publish", json={
        "account_id": 7, "message": "must not publish directly", "link": None,
    })
    assert response.status_code == 409
    response = client.post("/api/social/meta/instagram/publish", json={
        "account_id": 7, "image_url": "https://example.test/image.jpg", "caption": "test",
    })
    assert response.status_code == 409
    response = client.post("/api/products/sales-channels/products/gid://shopify/Product/123", json={
        "publication_ids": ["gid://shopify/Publication/1"], "publish": True,
    })
    assert response.status_code == 409
    client.app.dependency_overrides.clear()


def test_invalid_action_payloads_rejected(client):
    domain = "publishing-validation.myshopify.com"
    _seed_shop(domain)
    _auth(client, domain)
    try:
        bad_gid = _payload()
        bad_gid["payload"]["product_id"] = "not-a-product-gid"
        assert client.post("/api/publishing/requests", json=bad_gid).status_code == 422
        bad_key = _payload()
        bad_key["idempotency_key"] = "x"
        assert client.post("/api/publishing/requests", json=bad_key).status_code == 422
        bad_ig = {
            "action_type": "meta_instagram", "idempotency_key": "instagram-invalid-0001",
            "payload": {"account_id": 1, "image_url": "http://example.test/image.jpg", "caption": "x"},
        }
        assert client.post("/api/publishing/requests", json=bad_ig).status_code == 422
    finally:
        client.app.dependency_overrides.clear()


def test_audit_records_do_not_contain_post_body_or_token(client, monkeypatch):
    from app.routers import publishing
    from app.models.database import AsyncSessionLocal
    from app.models.schemas import AuditLog
    domain = "publishing-audit.myshopify.com"
    _seed_shop(domain)
    _auth(client, domain)
    secret_message = "UNIQUE_PRIVATE_POST_BODY_FOR_TEST"
    payload = {
        "action_type": "meta_facebook", "idempotency_key": "audit-content-test-0001",
        "payload": {"account_id": 8, "message": secret_message, "link": None},
    }
    # Seed the Meta account expected by the request validation.
    from app.models.schemas import SocialAccount, Shop
    async def seed_page():
        async with AsyncSessionLocal() as db:
            shop = (await db.execute(select(Shop).where(Shop.shop_domain == domain))).scalar_one()
            page = SocialAccount(shop_id=shop.id, provider="meta", account_type="facebook_page",
                external_account_id="page-audit", account_name="Audit Page",
                access_token_encrypted="encrypted-placeholder-not-a-real-token", metadata_json='{"tasks":["CREATE_CONTENT"]}', is_active=True)
            db.add(page)
            await db.commit()
            await db.refresh(page)
            return page.id
    payload["payload"]["account_id"] = asyncio.run(seed_page())
    async def fake_perform(job, shop, current, db):
        return {"provider": "meta_facebook", "external_id": "post-123"}
    monkeypatch.setattr(publishing, "_perform_action", fake_perform)
    try:
        created = client.post("/api/publishing/requests", json=payload)
        assert created.status_code == 201, created.text
        action_id = created.json()["action"]["id"]
        assert client.post(f"/api/publishing/requests/{action_id}/approve").status_code == 200
        assert client.post(f"/api/publishing/requests/{action_id}/execute").status_code == 200
        async def audits():
            async with AsyncSessionLocal() as db:
                rows = (await db.execute(select(AuditLog).where(AuditLog.action.like("publishing.%")))).scalars().all()
                return [row.details_json or "" for row in rows]
        details = "\n".join(asyncio.run(audits()))
        assert secret_message not in details
        assert "DO_NOT_LOG_PROVIDER_TOKEN" not in details
    finally:
        client.app.dependency_overrides.clear()


def test_concurrent_execute_requests_only_call_provider_once(client, monkeypatch):
    from app.routers import publishing
    domain = "publishing-concurrent.myshopify.com"
    _seed_shop(domain)
    _auth(client, domain)
    entered = threading.Event()
    release = threading.Event()
    calls = []
    async def slow_perform(job, shop, current, db):
        calls.append(job.id)
        entered.set()
        # The synchronous TestClient runs this coroutine in its own worker thread.
        await asyncio.to_thread(release.wait, 2)
        return {"provider": "shopify", "publication_count": 1}
    monkeypatch.setattr(publishing, "_perform_action", slow_perform)
    try:
        created = client.post("/api/publishing/requests", json=_payload())
        action_id = created.json()["action"]["id"]
        assert client.post(f"/api/publishing/requests/{action_id}/approve").status_code == 200
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(client.post, f"/api/publishing/requests/{action_id}/execute")
            assert entered.wait(2), "first request did not reach provider stub"
            second = client.post(f"/api/publishing/requests/{action_id}/execute")
            release.set()
            first_response = first.result(timeout=3)
        assert first_response.status_code == 200, first_response.text
        assert second.status_code == 409, second.text
        assert calls == [action_id]
    finally:
        release.set()
        client.app.dependency_overrides.clear()


def test_known_meta_rejection_is_failed_and_not_retryable(client, monkeypatch):
    from app.routers import publishing
    from app.services.meta import MetaAPIError
    domain = "publishing-provider-reject.myshopify.com"
    _seed_shop(domain)
    _auth(client, domain)
    async def rejected(job, shop, current, db):
        raise MetaAPIError("provider rejected request", 400, {"error": {"message": "private provider detail"}})
    monkeypatch.setattr(publishing, "_perform_action", rejected)
    try:
        created = client.post("/api/publishing/requests", json=_payload())
        action_id = created.json()["action"]["id"]
        assert client.post(f"/api/publishing/requests/{action_id}/approve").status_code == 200
        response = client.post(f"/api/publishing/requests/{action_id}/execute")
        assert response.status_code == 400
        action = client.get(f"/api/publishing/requests/{action_id}").json()["action"]
        assert action["status"] == "failed"
        assert action["error"] == "Provider rejected the action"
        assert client.post(f"/api/publishing/requests/{action_id}/execute").status_code == 409
    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.parametrize("action_type,payload", [
    ("social_tiktok", {"account_id": 1, "media_url": "http://example.test/video.mp4", "caption": "hello"}),
    ("social_pinterest", {"account_id": 1, "image_url": "https://example.test/pin.jpg", "title": "Pin", "description": "desc"}),
    ("social_youtube", {"account_id": 1, "video_url": "https://example.test/video.mp4", "title": "Video", "privacy_status": "everyone"}),
    ("social_linkedin", {"account_id": 1, "text": "   "}),
])
def test_extra_provider_payloads_are_validated_before_queueing(action_type, payload):
    from app.routers.publishing import _safe_payload
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as error:
        _safe_payload(action_type, payload)
    assert error.value.status_code == 422


def test_extra_social_provider_requests_enter_approval_queue(client):
    from app.models.database import AsyncSessionLocal
    from app.models.schemas import SocialAccount, Shop
    domain = "publishing-extra-providers.myshopify.com"
    shop_id = _seed_shop(domain)
    _auth(client, domain)
    providers = ("tiktok", "pinterest", "youtube", "linkedin")
    async def seed_accounts():
        async with AsyncSessionLocal() as db:
            ids = {}
            for provider in providers:
                account = SocialAccount(
                    shop_id=shop_id, provider=provider, account_type=provider,
                    external_account_id=f"test-{provider}", account_name=f"Test {provider.title()}",
                    access_token_encrypted="encrypted-test-token", metadata_json="{}", is_active=True,
                )
                db.add(account)
                await db.flush()
                ids[provider] = account.id
            await db.commit()
            return ids
    ids = asyncio.run(seed_accounts())
    requests = {
        "tiktok": {"media_url": "https://cdn.example.test/video.mp4", "caption": "Caption", "media_type": "video", "privacy_level": "SELF_ONLY"},
        "pinterest": {"board_id": "board-1", "image_url": "https://cdn.example.test/pin.jpg", "title": "Pin", "description": "Description", "link": "https://example.test/item"},
        "youtube": {"video_url": "https://cdn.example.test/video.mp4", "title": "Video", "description": "Description", "privacy_status": "private"},
        "linkedin": {"text": "A reviewed LinkedIn post"},
    }
    try:
        for provider, fields in requests.items():
            response = client.post("/api/publishing/requests", json={
                "action_type": f"social_{provider}",
                "idempotency_key": f"queue-{provider}-0001",
                "payload": {"account_id": ids[provider], **fields},
            })
            assert response.status_code == 201, response.text
            action = response.json()["action"]
            assert action["status"] == "pending_approval"
            assert action["action_type"] == f"social_{provider}"
    finally:
        client.app.dependency_overrides.clear()


def test_extra_provider_direct_publish_routes_require_approval(client):
    domain = "publishing-extra-direct-block.myshopify.com"
    _seed_shop(domain)
    _auth(client, domain)
    requests = [
        ("/api/social/tiktok/publish", {"account_id": 1, "media_url": "https://example.test/video.mp4", "caption": "caption"}),
        ("/api/social/pinterest/publish", {"account_id": 1, "board_id": "board-1", "image_url": "https://example.test/pin.jpg"}),
        ("/api/social/youtube/publish", {"account_id": 1, "video_url": "https://example.test/video.mp4", "title": "video"}),
        ("/api/social/linkedin/publish", {"account_id": 1, "text": "post"}),
    ]
    try:
        for path, payload in requests:
            response = client.post(path, json=payload)
            assert response.status_code == 409, response.text
            assert "create a publishing request" in response.json()["detail"].lower()
    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.parametrize("provider,expected_id", [
    ("tiktok", "publish-123"),
    ("pinterest", "pin-123"),
    ("youtube", "video-123"),
    ("linkedin", "urn:li:share:123"),
])
def test_approved_executor_dispatches_extra_provider_once(provider, expected_id, monkeypatch):
    from types import SimpleNamespace
    from app.routers import publishing, social
    async def approved_publish(payload, current, db):
        if provider == "tiktok":
            return {"publish_id": expected_id, "status": "processing"}
        return {"result": {"id": expected_id}, "status": "published"}
    monkeypatch.setattr(social, f"_publish_{provider}_approved", approved_publish)
    payloads = {
        "tiktok": {"account_id": 1, "media_url": "https://cdn.example.test/video.mp4", "caption": "caption", "media_type": "video", "privacy_level": "SELF_ONLY"},
        "pinterest": {"account_id": 1, "board_id": "board-1", "image_url": "https://cdn.example.test/pin.jpg", "title": "Pin", "description": "Description", "link": None},
        "youtube": {"account_id": 1, "video_url": "https://cdn.example.test/video.mp4", "title": "Video", "description": "Description", "privacy_status": "private"},
        "linkedin": {"account_id": 1, "text": "Approved post"},
    }
    job = SimpleNamespace(action_type=f"social_{provider}", payload_json=json.dumps(payloads[provider]))
    result = asyncio.run(publishing._perform_action(job, None, object(), None))
    assert result["provider"] == provider
    assert result["external_id"] == expected_id



def test_provider_processing_status_is_not_misreported_as_published(client, monkeypatch):
    from app.routers import publishing
    domain = "publishing-provider-processing.myshopify.com"
    _seed_shop(domain)
    _auth(client, domain)
    async def processing(job, shop, current, db):
        return {"provider": "tiktok", "external_id": "publish-123", "provider_status": "processing"}
    monkeypatch.setattr(publishing, "_perform_action", processing)
    try:
        created = client.post("/api/publishing/requests", json=_payload())
        action_id = created.json()["action"]["id"]
        assert client.post(f"/api/publishing/requests/{action_id}/approve").status_code == 200
        response = client.post(f"/api/publishing/requests/{action_id}/execute")
        assert response.status_code == 200, response.text
        assert response.json()["action"]["status"] == "provider_processing"
        assert response.json()["action"]["result"]["external_id"] == "publish-123"
        assert client.post(f"/api/publishing/requests/{action_id}/execute").status_code == 409
    finally:
        client.app.dependency_overrides.clear()

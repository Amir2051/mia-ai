import base64
import hashlib
import hmac
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import get_db
from app.models.schemas import AppSetting, AuditLog, CampaignAttribution, ProductImport, Shop, ShopSession, SyncJob, WebhookEvent
from app.security.rls import set_shop_context
from app.shopify.config import settings

router = APIRouter()

SUPPORTED_TOPICS = [
    "app/uninstalled",
    "customers/data_request",
    "customers/redact",
    "shop/redact",
    "products/create",
    "products/update",
    "products/delete",
    "orders/create",
    "orders/updated",
    "app_subscriptions/update",
]


async def _get_shop_by_domain(db: AsyncSession, shop_domain: str) -> Optional[Shop]:
    result = await db.execute(select(Shop).where(Shop.shop_domain == shop_domain))
    return result.scalar_one_or_none()


def _verify_webhook_signature(hmac_header: str, body: bytes) -> bool:
    if not settings.shopify_api_secret:
        return False
    digest = hmac.new(settings.shopify_api_secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(expected, hmac_header)




async def _purge_audit_logs_for_privacy(
    db: AsyncSession,
    shop_id: int,
    *,
    customer_id: Optional[str] = None,
    customer_email: Optional[str] = None,
    all_shop: bool = False,
) -> None:
    """Erase audit rows for a GDPR request without granting general DELETE.

    PostgreSQL uses a narrowly scoped SECURITY DEFINER function because the
    normal runtime role intentionally has no DELETE privilege on audit_logs.
    SQLite test/development databases retain the equivalent ORM behavior.
    """
    if db.bind and db.bind.dialect.name == "postgresql":
        await db.execute(
            text(
                "SELECT public.mia_purge_audit_logs_for_privacy("
                ":shop_id, :customer_id, :customer_email, :all_shop)"
            ),
            {
                "shop_id": shop_id,
                "customer_id": customer_id,
                "customer_email": customer_email,
                "all_shop": all_shop,
            },
        )
        return

    if all_shop:
        await db.execute(delete(AuditLog).where(AuditLog.shop_id == shop_id))
        return

    for pattern in (customer_id, customer_email):
        if pattern:
            await db.execute(
                delete(AuditLog).where(
                    AuditLog.shop_id == shop_id,
                    func.lower(AuditLog.details_json).contains(pattern.lower(), autoescape=True),
                )
            )
            # Customer identifiers may also be stored in the dedicated entity_id
            # column by older audit records; erase those exact matches as well.
            await db.execute(
                delete(AuditLog).where(
                    AuditLog.shop_id == shop_id,
                    func.lower(AuditLog.entity_id) == pattern.lower(),
                )
            )


def _extract_event_id(payload_json: str) -> Optional[str]:
    try:
        data = json.loads(payload_json)
        if isinstance(data, dict):
            return str(data.get("id") or data.get("order_id") or data.get("product_id") or "") or None
    except Exception:
        pass
    return None


def _campaign_utm_values(payload: dict) -> Optional[dict]:
    """Extract only bounded campaign tags; never retain landing URLs or PII."""
    for field in ("landing_site", "referring_site"):
        raw_url = payload.get(field)
        if not isinstance(raw_url, str) or not raw_url:
            continue
        try:
            values = parse_qs(urlparse(raw_url).query, keep_blank_values=False)
        except ValueError:
            continue
        campaign = (values.get("utm_campaign") or values.get("utm_id") or [""])[0].strip()
        if not campaign:
            continue
        source = (values.get("utm_source") or [""])[0].strip()
        medium = (values.get("utm_medium") or [""])[0].strip()
        if not source or not medium:
            continue
        # Avoid accepting unbounded or control-character values from a URL.
        def clean_value(value: str, limit: int) -> str:
            return "".join(ch for ch in value if ch.isprintable()).strip()[:limit]

        campaign, source, medium = clean_value(campaign, 120), clean_value(source, 80), clean_value(medium, 80)
        if campaign and source and medium:
            return {"campaign": campaign, "source": source, "medium": medium}
    return None


async def _record_campaign_order(db: AsyncSession, shop: Shop, payload: dict) -> None:
    tags = _campaign_utm_values(payload)
    if not tags:
        return
    currency = str(payload.get("currency") or "").upper().strip()
    if len(currency) != 3 or not currency.isalpha() or payload.get("total_price") is None:
        return
    try:
        amount = Decimal(str(payload.get("total_price")))
        if not amount.is_finite() or amount < 0:
            return
    except (InvalidOperation, ValueError, TypeError):
        return
    raw_created = payload.get("created_at")
    try:
        created = datetime.fromisoformat(str(raw_created).replace("Z", "+00:00")) if raw_created else datetime.now(timezone.utc)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        day = created.astimezone(timezone.utc).date()
    except ValueError:
        day = datetime.now(timezone.utc).date()

    values = {
        "shop_id": shop.id, "attribution_date": day, **tags, "currency": currency,
        "attributed_orders": 1, "attributed_order_value": amount,
        "updated_at": datetime.now(timezone.utc).replace(tzinfo=None),
    }
    dialect = db.bind.dialect.name if db.bind is not None else ""
    if dialect == "postgresql":
        statement = pg_insert(CampaignAttribution).values(**values)
    elif dialect == "sqlite":
        statement = sqlite_insert(CampaignAttribution).values(**values)
    else:
        existing = await db.execute(select(CampaignAttribution).where(
            CampaignAttribution.shop_id == shop.id,
            CampaignAttribution.attribution_date == day,
            CampaignAttribution.campaign == tags["campaign"],
            CampaignAttribution.source == tags["source"],
            CampaignAttribution.medium == tags["medium"],
            CampaignAttribution.currency == currency,
        ))
        row = existing.scalar_one_or_none()
        if row:
            row.attributed_orders += 1
            row.attributed_order_value += amount
        else:
            db.add(CampaignAttribution(**values))
        return
    statement = statement.on_conflict_do_update(
        index_elements=["shop_id", "attribution_date", "campaign", "source", "medium", "currency"],
        set_={
            "attributed_orders": CampaignAttribution.attributed_orders + 1,
            "attributed_order_value": CampaignAttribution.attributed_order_value + amount,
            "updated_at": values["updated_at"],
        },
    )
    await db.execute(statement)


async def _process_event(db: AsyncSession, shop: Optional[Shop], topic: str, payload: dict) -> None:
    if not shop:
        return

    if topic == "app/uninstalled":
        shop.is_active = False
        await db.execute(update(ShopSession).where(ShopSession.shop_id == shop.id).values(is_valid=False))
        shop.access_token_encrypted = None
        shop.access_token_expires_at = None
        shop.refresh_token_encrypted = None
        shop.refresh_token_expires_at = None
        action = "shop.uninstalled"
        entity_type = "shop"
        entity_id = str(shop.id)
    elif topic == "customers/data_request":
        # Mia does not persist a separate customer profile store. Customer/order
        # data is fetched from Shopify on demand. Acknowledge the request and
        # record only the compliance event metadata, not the submitted PII.
        action = "privacy.customer_data_request"
        entity_type = "customer"
        entity_id = None
    elif topic == "customers/redact":
        customer = payload.get("customer") or {}
        customer_id = str(customer.get("id") or "")
        customer_email = str(customer.get("email") or "")
        patterns = [v for v in (customer_id, customer_email) if v]
        for pattern in patterns:
            await db.execute(
                delete(WebhookEvent).where(
                    WebhookEvent.shop_id == shop.id, func.lower(WebhookEvent.payload_json).contains(pattern.lower(), autoescape=True)
                )
            )
        await _purge_audit_logs_for_privacy(
            db,
            shop.id,
            customer_id=customer_id or None,
            customer_email=customer_email or None,
        )
        action = "privacy.customer_redact"
        entity_type = "customer"
        # Record that redaction happened without reintroducing the erased customer ID.
        entity_id = None
    elif topic == "shop/redact":
        # Shopify sends this after uninstall. Erase every Mia-owned record.
        shop_id = shop.id
        await db.execute(delete(ShopSession).where(ShopSession.shop_id == shop_id))
        await db.execute(delete(WebhookEvent).where(WebhookEvent.shop_id == shop_id))
        await _purge_audit_logs_for_privacy(db, shop_id, all_shop=True)
        await db.execute(delete(SyncJob).where(SyncJob.shop_id == shop_id))
        await db.execute(delete(ProductImport).where(ProductImport.shop_id == shop_id))
        await db.execute(delete(AppSetting).where(AppSetting.shop_id == shop_id))
        await db.delete(shop)
        action = "privacy.shop_redact"
        entity_type = "shop"
        entity_id = str(shop_id)
    elif topic == "app_subscriptions/update":
        sub = payload.get("app_subscription") or {}
        action = "billing.subscription_update"
        entity_type = "app_subscription"
        entity_id = str(sub.get("admin_graphql_api_id") or sub.get("id") or "") or None
    else:
        if topic == "orders/create":
            await _record_campaign_order(db, shop, payload)
        object_key = "product" if topic.startswith("products/") else "order"
        raw_id = payload.get("id") or payload.get(f"{object_key}_id")
        action = f"shopify.{topic.replace('/', '.') }"
        entity_type = object_key
        entity_id = str(raw_id) if raw_id is not None else None

    if topic != "shop/redact":
        # Audit only metadata; never persist Shopify/customer payloads.
        db.add(AuditLog(
            shop_id=shop.id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details_json="{}",
        ))


@router.post("/webhooks")
async def receive_webhook(request: Request, response: Response, db=Depends(get_db)):
    body = await request.body()
    topic = request.headers.get("X-Shopify-Topic", "").strip().lower()
    shop_domain = request.headers.get("X-Shopify-Shop-Domain", "").strip().lower()
    hmac_header = request.headers.get("X-Shopify-Hmac-SHA256", "")
    event_id = request.headers.get("X-Shopify-Event-Id", "") or _extract_event_id(body.decode("utf-8", errors="replace"))

    if not topic or not shop_domain:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing webhook headers")
    if topic not in SUPPORTED_TOPICS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported webhook topic")
    if not settings.shopify_api_secret:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Webhook verification is not configured")
    if not hmac_header or not _verify_webhook_signature(hmac_header, body):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook signature")

    # Establish the tenant domain before the first Shop query. PostgreSQL RLS
    # evaluates policies during SELECT, so querying first would hide the tenant row.
    await set_shop_context(db, shop_domain)
    shop_obj = await _get_shop_by_domain(db, shop_domain)
    if shop_obj is None:
        # A valid Shopify compliance webhook can arrive after uninstall/redaction.
        # Acknowledge it without touching tenant data so Shopify does not retry forever.
        return {"status": "received", "shop_known": False}
    await set_shop_context(db, shop_domain, shop_obj.id)
    shop_id = shop_obj.id

    if event_id:
        existing = await db.execute(select(WebhookEvent).where(WebhookEvent.shop_id == shop_id, WebhookEvent.event_id == event_id).limit(1))
        if existing.scalar_one_or_none():
            response.headers["ETag"] = f'W/"{event_id}"'
            return {"status": "received", "duplicate": True}

    payload_text = body.decode("utf-8", errors="replace")
    try:
        payload = json.loads(payload_text) if payload_text else {}
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid webhook JSON") from exc

    # Never persist raw Shopify webhook bodies; product/order payloads can contain PII.
    event = WebhookEvent(shop_id=shop_id, topic=topic, event_id=event_id, payload_json="{}", processed=False)
    db.add(event)
    await db.flush()

    try:
        await _process_event(db, shop_obj, topic, payload)
        event.processed = True
        await db.commit()
    except Exception as exc:  # noqa: BLE001
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Webhook processing failed") from exc

    response.headers["ETag"] = f'W/"{event_id or event.id}"'
    return {"status": "received", "processed": True}

"""Approval-gated, idempotent publishing actions for Shopify and social channels."""
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.auth.dependencies import CurrentUser, get_optional_shop
from app.models.database import get_db
from app.models.schemas import PublishingAction, Shop, SocialAccount
from app.routers.products import _publication_client
from app.security.rls import set_shop_context
from app.security.tokens import decrypt_token
from app.services.audit import record_audit_event
from app.services.meta import MetaAPIError, MetaClient, page_capabilities
from app.shopify.client import ShopifyAPIError

router = APIRouter()
logger = logging.getLogger(__name__)
ACTION_TYPES = {
    "shopify_product_channels", "meta_facebook", "meta_instagram",
    "social_tiktok", "social_pinterest", "social_youtube", "social_linkedin",
}
TERMINAL_STATUSES = {"published", "failed", "needs_review"}


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _safe_payload(action_type: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Whitelist the only payload fields allowed to reach an external publisher."""
    if action_type == "shopify_product_channels":
        product_id = str(raw.get("product_id") or "")
        publication_ids = raw.get("publication_ids")
        publish = raw.get("publish", True)
        if not product_id.startswith("gid://shopify/Product/"):
            raise HTTPException(422, "product_id must be a Shopify Product GID")
        if not isinstance(publication_ids, list) or not publication_ids or len(publication_ids) > 50:
            raise HTTPException(422, "Select between 1 and 50 sales channels")
        if any(not isinstance(pid, str) or not pid.startswith("gid://shopify/Publication/") for pid in publication_ids):
            raise HTTPException(422, "publication_ids must contain Shopify Publication GIDs")
        if not isinstance(publish, bool):
            raise HTTPException(422, "publish must be true or false")
        return {"product_id": product_id, "publication_ids": sorted(set(publication_ids)), "publish": publish}
    account_id = raw.get("account_id")
    if isinstance(account_id, bool) or not isinstance(account_id, int) or account_id < 1:
        raise HTTPException(422, "account_id must be a positive integer")
    if action_type == "meta_facebook":
        message = raw.get("message")
        link = raw.get("link")
        if not isinstance(message, str) or not message.strip() or len(message) > 63206:
            raise HTTPException(422, "message must contain 1 to 63,206 characters")
        payload = {"account_id": account_id, "message": message.strip(), "link": None}
        if link is not None:
            if not isinstance(link, str) or len(link) > 2048:
                raise HTTPException(422, "link must be a URL of at most 2,048 characters")
            parsed = urlparse(link)
            if parsed.scheme not in {"https", "http"} or not parsed.netloc or parsed.username or parsed.password:
                raise HTTPException(422, "link must be a valid HTTP(S) URL without embedded credentials")
            payload["link"] = link
        return payload
    if action_type == "meta_instagram":
        image_url = raw.get("image_url")
        caption = raw.get("caption", "")
        if not isinstance(image_url, str) or len(image_url) > 2048:
            raise HTTPException(422, "image_url must be a valid public HTTPS image URL")
        parsed = urlparse(image_url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise HTTPException(422, "Instagram images must use a public HTTPS image URL")
        if not isinstance(caption, str) or len(caption) > 2200:
            raise HTTPException(422, "Instagram captions must be 2,200 characters or fewer")
        return {"account_id": account_id, "image_url": image_url, "caption": caption}

    def https_url(field: str, label: str) -> str:
        value = raw.get(field)
        if not isinstance(value, str) or len(value) > 2048:
            raise HTTPException(422, f"{label} must be a public HTTPS URL")
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise HTTPException(422, f"{label} must be a public HTTPS URL without embedded credentials")
        return value.strip()

    if action_type == "social_tiktok":
        media_url = https_url("media_url", "TikTok media URL")
        caption = raw.get("caption", "")
        media_type = raw.get("media_type", "video")
        privacy = raw.get("privacy_level", "SELF_ONLY")
        if not isinstance(caption, str) or len(caption) > 4000:
            raise HTTPException(422, "TikTok captions must be 4,000 characters or fewer")
        if not isinstance(media_type, str) or media_type not in {"video", "photo"}:
            raise HTTPException(422, "TikTok media_type must be video or photo")
        if not isinstance(privacy, str) or privacy not in {"SELF_ONLY", "PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR"}:
            raise HTTPException(422, "TikTok privacy_level is invalid")
        return {"account_id": account_id, "media_url": media_url, "caption": caption, "media_type": media_type, "privacy_level": privacy}

    if action_type == "social_pinterest":
        board_id = raw.get("board_id")
        title = raw.get("title", "")
        description = raw.get("description", "")
        link = raw.get("link")
        if not isinstance(board_id, str) or not board_id.strip() or len(board_id) > 128:
            raise HTTPException(422, "Pinterest board_id is required")
        if not isinstance(title, str) or len(title) > 100 or not isinstance(description, str) or len(description) > 800:
            raise HTTPException(422, "Pinterest title or description exceeds its supported length")
        payload = {"account_id": account_id, "board_id": board_id.strip(), "image_url": https_url("image_url", "Pinterest image URL"), "title": title, "description": description, "link": None}
        if link is not None:
            if not isinstance(link, str) or len(link) > 2048:
                raise HTTPException(422, "Pinterest link must be a valid HTTP(S) URL")
            parsed = urlparse(link)
            if parsed.scheme not in {"https", "http"} or not parsed.netloc or parsed.username or parsed.password:
                raise HTTPException(422, "Pinterest link must be a valid HTTP(S) URL without embedded credentials")
            payload["link"] = link
        return payload

    if action_type == "social_youtube":
        title = raw.get("title")
        description = raw.get("description", "")
        privacy = raw.get("privacy_status", "private")
        if not isinstance(title, str) or not title.strip() or len(title) > 100:
            raise HTTPException(422, "YouTube title must contain 1 to 100 characters")
        if not isinstance(description, str) or len(description) > 5000:
            raise HTTPException(422, "YouTube description must be 5,000 characters or fewer")
        if not isinstance(privacy, str) or privacy not in {"private", "unlisted", "public"}:
            raise HTTPException(422, "YouTube privacy_status is invalid")
        return {"account_id": account_id, "video_url": https_url("video_url", "YouTube video URL"), "title": title.strip(), "description": description, "privacy_status": privacy}

    if action_type == "social_linkedin":
        content = raw.get("text")
        if not isinstance(content, str) or not content.strip() or len(content) > 3000:
            raise HTTPException(422, "LinkedIn post must contain 1 to 3,000 characters")
        return {"account_id": account_id, "text": content.strip()}

    raise HTTPException(422, "Unsupported publishing action")


async def _current_shop(current: CurrentUser | None, db):
    if not current:
        raise HTTPException(401, "Missing Shopify session")
    await set_shop_context(db, current.shop_domain)
    result = await db.execute(select(Shop).where(Shop.shop_domain == current.shop_domain))
    shop = result.scalar_one_or_none()
    if not shop or not shop.is_active:
        raise HTTPException(404, "Shop not found or inactive")
    await set_shop_context(db, current.shop_domain, shop.id)
    return shop


def _serialize(job: PublishingAction) -> dict[str, Any]:
    return {
        "id": job.id,
        "action_type": job.action_type,
        "status": job.status,
        "idempotency_key": job.idempotency_key,
        "payload": json.loads(job.payload_json),
        "result": json.loads(job.result_json) if job.result_json else None,
        "error": job.error,
        "attempt_count": job.attempt_count,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "approved_at": job.approved_at.isoformat() if job.approved_at else None,
        "executed_at": job.executed_at.isoformat() if job.executed_at else None,
    }


class CreatePublishingRequest(BaseModel):
    action_type: Literal["shopify_product_channels", "meta_facebook", "meta_instagram", "social_tiktok", "social_pinterest", "social_youtube", "social_linkedin"]
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    payload: dict[str, Any]

    @field_validator("payload")
    @classmethod
    def require_payload_object(cls, value):
        if not isinstance(value, dict):
            raise ValueError("payload must be an object")
        return value


@router.post("/requests", status_code=status.HTTP_201_CREATED)
async def create_publishing_request(
    body: CreatePublishingRequest,
    current: CurrentUser | None = Depends(get_optional_shop),
    db=Depends(get_db),
):
    shop = await _current_shop(current, db)
    payload = _safe_payload(body.action_type, body.payload)
    if body.action_type.startswith("meta_") or body.action_type.startswith("social_"):
        from app.routers.social import _account_match
        provider = "meta" if body.action_type.startswith("meta_") else body.action_type.removeprefix("social_")
        query = select(SocialAccount).where(
            _account_match(payload["account_id"]),
            SocialAccount.shop_id == shop.id,
            SocialAccount.provider == provider,
            SocialAccount.is_active.is_(True),
        )
        if provider == "meta":
            query = query.where(SocialAccount.account_type == "facebook_page")
        else:
            query = query.where(SocialAccount.account_type == provider)
        result = await db.execute(query)
        if result.scalar_one_or_none() is None:
            raise HTTPException(404, f"Active {provider} account not found for this shop")
    payload_json = _canonical(payload)
    request_hash = hashlib.sha256((body.action_type + "\n" + payload_json).encode()).hexdigest()
    existing = await db.execute(select(PublishingAction).where(
        PublishingAction.shop_id == shop.id,
        PublishingAction.idempotency_key == body.idempotency_key,
    ))
    job = existing.scalar_one_or_none()
    if job:
        if job.request_hash != request_hash:
            raise HTTPException(409, "This idempotency key was already used for a different request")
        return JSONResponse(status_code=200, content={"created": False, "action": _serialize(job)})
    job = PublishingAction(
        shop_id=shop.id, action_type=body.action_type, status="pending_approval",
        idempotency_key=body.idempotency_key, request_hash=request_hash, payload_json=payload_json,
    )
    db.add(job)
    try:
        await db.commit()
        # expire_on_commit=False; avoid a new query after transaction-local RLS context resets.
    except IntegrityError:
        await db.rollback()
        shop = await _current_shop(current, db)
        result = await db.execute(select(PublishingAction).where(
            PublishingAction.shop_id == shop.id,
            PublishingAction.idempotency_key == body.idempotency_key,
        ))
        job = result.scalar_one_or_none()
        if not job:
            raise HTTPException(409, "Publishing request could not be created; retry with a new idempotency key")
        if job.request_hash != request_hash:
            raise HTTPException(409, "This idempotency key was already used for a different request")
        return JSONResponse(status_code=200, content={"created": False, "action": _serialize(job)})
    await record_audit_event(db, shop_id=shop.id, shop_domain=shop.shop_domain,
        action="publishing.requested", entity_type="publishing_action", entity_id=str(job.id),
        details={"action_type": job.action_type, "status": job.status})
    return {"created": True, "action": _serialize(job)}


@router.get("/requests")
async def list_publishing_requests(
    current: CurrentUser | None = Depends(get_optional_shop), db=Depends(get_db),
):
    shop = await _current_shop(current, db)
    rows = await db.execute(select(PublishingAction).where(
        PublishingAction.shop_id == shop.id).order_by(PublishingAction.created_at.desc()).limit(100))
    return {"actions": [_serialize(row) for row in rows.scalars().all()]}


@router.get("/requests/{action_id}")
async def get_publishing_request(
    action_id: int, current: CurrentUser | None = Depends(get_optional_shop), db=Depends(get_db),
):
    shop = await _current_shop(current, db)
    result = await db.execute(select(PublishingAction).where(
        PublishingAction.id == action_id, PublishingAction.shop_id == shop.id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(404, "Publishing request not found")
    return {"action": _serialize(job)}


@router.post("/requests/{action_id}/approve")
async def approve_publishing_request(
    action_id: int, current: CurrentUser | None = Depends(get_optional_shop), db=Depends(get_db),
):
    shop = await _current_shop(current, db)
    shop_id = shop.id
    shop_domain = shop.shop_domain
    result = await db.execute(update(PublishingAction).where(
        PublishingAction.id == action_id, PublishingAction.shop_id == shop_id,
        PublishingAction.status == "pending_approval",
    ).values(status="approved", approved_at=_now()))
    if result.rowcount != 1:
        await db.rollback()
        await set_shop_context(db, shop_domain, shop_id)
        check = await db.execute(select(PublishingAction).where(
            PublishingAction.id == action_id, PublishingAction.shop_id == shop_id))
        job = check.scalar_one_or_none()
        if not job:
            raise HTTPException(404, "Publishing request not found")
        raise HTTPException(409, f"Request cannot be approved from status '{job.status}'")
    await db.commit()
    await set_shop_context(db, shop_domain, shop_id)
    check = await db.execute(select(PublishingAction).where(
        PublishingAction.id == action_id, PublishingAction.shop_id == shop_id))
    job = check.scalar_one()
    await record_audit_event(db, shop_id=shop_id, shop_domain=shop_domain,
        action="publishing.approved", entity_type="publishing_action", entity_id=str(job.id),
        details={"action_type": job.action_type, "status": job.status})
    return {"action": _serialize(job)}


async def _perform_action(job: PublishingAction, shop: Shop, current: CurrentUser, db) -> dict[str, Any]:
    payload = json.loads(job.payload_json)
    if job.action_type == "shopify_product_channels":
        if not shop.access_token_encrypted:
            raise RuntimeError("Shopify connection unavailable")
        client = await _publication_client(current, db)
        result = await client.set_product_publications(payload["product_id"], payload["publication_ids"], publish=payload["publish"])
        operation = "publishablePublish" if payload["publish"] else "publishableUnpublish"
        data = result.get(operation) or {}
        if data.get("userErrors"):
            raise ShopifyAPIError("Shopify rejected the publication change", status_code=400, response={"userErrors": data["userErrors"]})
        return {"provider": "shopify", "operation": operation, "product_id": payload["product_id"], "publication_count": len(payload["publication_ids"])}

    from app.routers.social import _external_result_id
    from app.routers import social
    if job.action_type == "social_tiktok":
        response = await social._publish_tiktok_approved(social.TikTokPublishRequest(**payload), current, db)
        external_id = response.get("publish_id")
        if not external_id:
            raise TimeoutError("TikTok accepted the request without confirming a publish ID")
        return {"provider": "tiktok", "external_id": str(external_id), "provider_status": response.get("status", "processing")}
    if job.action_type == "social_pinterest":
        response = await social._publish_pinterest_approved(social.PinterestPublishRequest(**payload), current, db)
        external_id = _external_result_id(response.get("result"))
        if not external_id:
            raise TimeoutError("Pinterest response did not confirm a Pin ID")
        return {"provider": "pinterest", "external_id": external_id}
    if job.action_type == "social_youtube":
        response = await social._publish_youtube_approved(social.YouTubePublishRequest(**payload), current, db)
        external_id = _external_result_id(response.get("result"))
        if not external_id:
            raise TimeoutError("YouTube response did not confirm a video ID")
        return {"provider": "youtube", "external_id": external_id, "provider_status": response.get("status", "uploaded")}
    if job.action_type == "social_linkedin":
        response = await social._publish_linkedin_approved(social.LinkedInPublishRequest(**payload), current, db)
        external_id = _external_result_id(response.get("result"))
        if not external_id:
            raise TimeoutError("LinkedIn response did not confirm a post ID")
        return {"provider": "linkedin", "external_id": external_id}

    from app.routers.social import _get_meta_account
    account, token = await _get_meta_account(payload["account_id"], current, db, "facebook_page")
    metadata = json.loads(account.metadata_json or "{}")
    caps = page_capabilities(metadata)
    if job.action_type == "meta_facebook":
        if not caps["can_publish_facebook"]:
            raise HTTPException(403, "This Page has not granted Mia content-publishing permission")
        result = await MetaClient().publish_page_post(account.external_account_id, token, payload["message"], payload.get("link"))
        external_id = _external_result_id(result)
        if not external_id:
            raise TimeoutError("Meta response did not confirm a post ID")
        return {"provider": "meta_facebook", "external_id": external_id}
    if not caps["instagram_linked"] or not caps["can_publish_instagram"]:
        raise HTTPException(403, "This Page is not ready for Instagram publishing")
    ig = metadata.get("instagram_business_account") or {}
    ig_id = ig.get("id") if isinstance(ig, dict) else ig
    container = await MetaClient().create_instagram_media(str(ig_id), payload["image_url"], payload["caption"], token)
    creation_id = container.get("id") if isinstance(container, dict) else None
    if not creation_id:
        raise TimeoutError("Instagram media container creation was not confirmed")
    result = await MetaClient().publish_instagram_media(str(ig_id), creation_id, token)
    external_id = _external_result_id(result)
    if not external_id:
        raise TimeoutError("Meta response did not confirm an Instagram post ID")
    return {"provider": "meta_instagram", "external_id": external_id}


@router.post("/requests/{action_id}/execute")
async def execute_publishing_request(
    action_id: int,
    current: CurrentUser | None = Depends(get_optional_shop),
    db=Depends(get_db),
):
    shop = await _current_shop(current, db)
    shop_id = shop.id
    shop_domain = shop.shop_domain
    claim = await db.execute(update(PublishingAction).where(
        PublishingAction.id == action_id, PublishingAction.shop_id == shop_id,
        PublishingAction.status == "approved",
    ).values(status="publishing", attempt_count=PublishingAction.attempt_count + 1))
    if claim.rowcount != 1:
        await db.rollback()
        await set_shop_context(db, shop_domain, shop_id)
        result = await db.execute(select(PublishingAction).where(
            PublishingAction.id == action_id, PublishingAction.shop_id == shop_id))
        job = result.scalar_one_or_none()
        if not job:
            raise HTTPException(404, "Publishing request not found")
        raise HTTPException(409, f"Request is not executable from status '{job.status}'. Publishing actions are never automatically retried.")
    await db.commit()  # claim before external I/O to prevent concurrent duplicate calls
    await set_shop_context(db, shop_domain, shop_id)
    result = await db.execute(select(PublishingAction).where(
        PublishingAction.id == action_id, PublishingAction.shop_id == shop_id))
    job = result.scalar_one()
    try:
        safe_result = await _perform_action(job, shop, current, db)
    except HTTPException as exc:
        await db.rollback()
        await set_shop_context(db, shop_domain, shop_id)
        result = await db.execute(select(PublishingAction).where(PublishingAction.id == action_id, PublishingAction.shop_id == shop_id))
        job = result.scalar_one()
        job.status = "failed" if exc.status_code < 500 else "needs_review"
        job.error = "Provider rejected the action" if job.status == "failed" else "Provider outcome could not be confirmed; do not retry automatically"
        job.executed_at = _now()
        await db.commit()
        await record_audit_event(db, shop_id=shop_id, shop_domain=shop_domain,
            action="publishing.failed", entity_type="publishing_action", entity_id=str(job.id),
            details={"action_type": job.action_type, "status": job.status, "http_status": exc.status_code})
        raise HTTPException(exc.status_code, job.error) from exc
    except (ShopifyAPIError, MetaAPIError) as exc:
        await db.rollback()
        await set_shop_context(db, shop_domain, shop_id)
        result = await db.execute(select(PublishingAction).where(PublishingAction.id == action_id, PublishingAction.shop_id == shop_id))
        job = result.scalar_one()
        code = getattr(exc, "status_code", 0)
        job.status = "failed" if 400 <= code < 500 else "needs_review"
        job.error = "Provider rejected the action" if job.status == "failed" else "Provider outcome could not be confirmed; do not retry automatically"
        job.executed_at = _now()
        await db.commit()
        await record_audit_event(db, shop_id=shop_id, shop_domain=shop_domain,
            action="publishing.failed", entity_type="publishing_action", entity_id=str(job.id),
            details={"action_type": job.action_type, "status": job.status, "provider_status": code or None})
        raise HTTPException(502 if job.status == "needs_review" else 400, job.error) from exc
    except Exception as exc:
        logger.warning("Publishing action %s has an unconfirmed provider outcome (%s)", action_id, type(exc).__name__)
        await db.rollback()
        await set_shop_context(db, shop_domain, shop_id)
        result = await db.execute(select(PublishingAction).where(PublishingAction.id == action_id, PublishingAction.shop_id == shop_id))
        job = result.scalar_one()
        job.status = "needs_review"
        job.error = "Provider outcome could not be confirmed; do not retry automatically"
        job.executed_at = _now()
        await db.commit()
        await record_audit_event(db, shop_id=shop_id, shop_domain=shop_domain,
            action="publishing.needs_review", entity_type="publishing_action", entity_id=str(job.id),
            details={"action_type": job.action_type, "status": job.status})
        raise HTTPException(502, job.error) from exc
    job.status = "provider_processing" if safe_result.get("provider_status") == "processing" else "published"
    job.result_json = _canonical(safe_result)
    job.error = None
    job.executed_at = _now()
    await db.commit()
    await record_audit_event(db, shop_id=shop_id, shop_domain=shop_domain,
        action="publishing.provider_processing" if job.status == "provider_processing" else "publishing.published",
        entity_type="publishing_action", entity_id=str(job.id),
        details={"action_type": job.action_type, "status": job.status, **safe_result})
    return {"action": _serialize(job)}

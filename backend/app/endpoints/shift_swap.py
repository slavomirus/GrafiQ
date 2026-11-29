from fastapi import APIRouter, Depends, HTTPException, status
from typing import List
from datetime import datetime, date, time, timezone
from bson import ObjectId
import logging
import motor.motor_asyncio

from ..database import get_db
from ..dependencies import get_current_active_user, get_current_admin_user
from .. import models, schemas
from ..services.shift_swap_service import (
    create_swap_request,
    respond_to_swap,
    offer_shift,
    take_shift,
    approve_marketplace_claim,
    cancel_swap_offer,
)
from ..services.validator_service import ScheduleValidator

router = APIRouter()
logger = logging.getLogger(__name__)


def _normalize_swap_doc(s: dict) -> dict:
    if isinstance(s.get("my_date"), datetime):
        s["my_date"] = s["my_date"].date()
    if isinstance(s.get("target_date"), datetime):
        s["target_date"] = s["target_date"].date()
    created_at = s.get("created_at")
    if isinstance(created_at, datetime) and created_at.tzinfo is None:
        s["created_at"] = created_at.replace(tzinfo=timezone.utc)
    updated_at = s.get("updated_at")
    if isinstance(updated_at, datetime) and updated_at.tzinfo is None:
        s["updated_at"] = updated_at.replace(tzinfo=timezone.utc)
    return s

@router.post("/request", response_model=schemas.ShiftSwapResponse)
async def request_shift_swap(
    request: schemas.ShiftSwapRequest,
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Zgłoś chęć wymiany zmiany."""
    try:
        return await create_swap_request(db, request, current_user)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating swap request: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@router.post("/offer", response_model=schemas.ShiftSwapResponse)
async def offer_shift_endpoint(
    request: schemas.ShiftOfferCreate,
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Giełda Zmian: Oddaj zmianę do puli."""
    try:
        return await offer_shift(db, request, current_user)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error offering shift: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@router.get("/available", response_model=List[schemas.ShiftSwapResponse])
async def get_available_shifts(
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Giełda Zmian: Pobierz dostępne zmiany do wzięcia (odfiltrowane o twarde ograniczenia pracownika)."""
    franchise_code = current_user.get("franchise_code")
    today_dt = datetime.combine(date.today(), time.min)
    user_oid = current_user["_id"] if isinstance(current_user["_id"], ObjectId) else ObjectId(str(current_user["_id"]))
    swaps = await db.shift_swaps.find({
        "franchise_code": franchise_code,
        "status": schemas.SwapStatus.AVAILABLE.value,
        "requester_id": {"$nin": [user_oid, str(user_oid)]},
        "my_date": {"$gte": today_dt}
    }).sort("created_at", -1).to_list(length=None)
    
    validator = ScheduleValidator(db)
    eligible_swaps = []
    for s in swaps:
        swap_check = {
            "requester_id": s["requester_id"],
            "target_user_id": user_oid,
            "franchise_code": franchise_code,
            "my_date": s["my_date"].date() if isinstance(s["my_date"], datetime) else s["my_date"],
            "my_shift_name": s["my_shift_name"],
            "target_date": s["my_date"].date() if isinstance(s["my_date"], datetime) else s["my_date"],
            "target_shift_name": "none"
        }
        is_valid, _ = await validator.validate_swap(swap_check)
        if not is_valid:
            continue

        _normalize_swap_doc(s)
        req_oid = s["requester_id"] if isinstance(s["requester_id"], ObjectId) else ObjectId(str(s["requester_id"]))
        u = await db.users.find_one({"_id": req_oid})
        if u:
            s["requester_name"] = f"{u.get('first_name', '')} {u.get('last_name', '')}"
        eligible_swaps.append(s)
            
    return eligible_swaps

@router.post("/{swap_id}/take", response_model=schemas.MessageResponse)
async def take_shift_endpoint(
    swap_id: str,
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Giełda Zmian: Przejmij wystawionę zmianę."""
    return await take_shift(db, swap_id, current_user)

@router.get("/my-requests", response_model=List[schemas.ShiftSwapResponse])
async def get_my_swap_requests(
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Pobierz moje wymiany (wychodzące i przychodzące)."""
    user_oid = current_user["_id"] if isinstance(current_user["_id"], ObjectId) else ObjectId(str(current_user["_id"]))
    user_id_variants = [user_oid, str(user_oid)]
    query = {
        "$or": [
            {"requester_id": {"$in": user_id_variants}},
            {"target_user_id": {"$in": user_id_variants}}
        ]
    }
    swaps = await db.shift_swaps.find(query).sort("created_at", -1).to_list(length=None)
    
    # Fix dates for Pydantic & timezone
    for s in swaps:
        _normalize_swap_doc(s)
        req_oid = s["requester_id"] if isinstance(s["requester_id"], ObjectId) else ObjectId(str(s["requester_id"]))
        u = await db.users.find_one({"_id": req_oid})
        if u:
            s["requester_name"] = f"{u.get('first_name', '')} {u.get('last_name', '')}"
        
    return swaps


@router.delete("/{swap_id}", response_model=schemas.MessageResponse)
@router.post("/{swap_id}/cancel", response_model=schemas.MessageResponse)
async def cancel_swap_offer_endpoint(
    swap_id: str,
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Giełda Zmian: Zdejmij/usuń wystawioną zmianę z giełdy."""
    return await cancel_swap_offer(db, swap_id, current_user)

@router.put("/{swap_id}/respond", response_model=schemas.MessageResponse)
async def respond_to_swap_endpoint(
    swap_id: str,
    response_data: schemas.SwapResponseRequest,
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Odpowiedz na prośbę o wymianę (akceptuj/odrzuć)."""
    action_map = {
        "accepted": "accept",
        "rejected": "reject"
    }
    
    action = action_map.get(response_data.response)
    if not action:
        raise HTTPException(status_code=400, detail="Invalid response value. Use 'accepted' or 'rejected'.")

    return await respond_to_swap(db, swap_id, action, current_user)

@router.get("/store-history", response_model=List[schemas.ShiftSwapResponse])
async def get_store_swap_history(
    current_user: dict = Depends(get_current_admin_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Dla franczyzobiorcy: Historia wymian w sklepie."""
    franchise_code = current_user.get("franchise_code")
    swaps = await db.shift_swaps.find({"franchise_code": franchise_code}).sort("created_at", -1).to_list(length=None)
    
    for s in swaps:
        s["my_date"] = s["my_date"].date()
        if s.get("target_date"):
            s["target_date"] = s["target_date"].date()
        u = await db.users.find_one({"_id": s["requester_id"]})
        if u:
            s["requester_name"] = f"{u.get('first_name', '')} {u.get('last_name', '')}"
        
    return swaps

@router.put("/{swap_id}/approve-claim", response_model=schemas.MessageResponse)
async def approve_claim_endpoint(
    swap_id: str,
    response_data: schemas.SwapResponseRequest,
    current_user: dict = Depends(get_current_admin_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Zatwierdź przejęcie zmiany z Giełdy Zmian przez Admina."""
    action_map = {
        "accepted": "accepted",
        "rejected": "rejected"
    }
    
    action = action_map.get(response_data.response)
    if not action:
        raise HTTPException(status_code=400, detail="Invalid response value. Use 'accepted' or 'rejected'.")

    return await approve_marketplace_claim(db, swap_id, action, current_user)

# Plik: backend/app/endpoints/payments.py

from fastapi import APIRouter, Depends, HTTPException, status
from typing import Optional
from datetime import datetime, timedelta
import motor.motor_asyncio
import random
import string
import logging

from ..database import get_db
from ..dependencies import get_current_active_user, get_current_admin_user
from .. import models, schemas

logger = logging.getLogger(__name__)

router = APIRouter()

def generate_random_code(length=6):
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=length))

@router.post("/generate-code", response_model=schemas.ReferralCodeResponse)
async def generate_referral_code(
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """
    Generuje i zapisuje kod polecający dla franczyzobiorcy.
    """
    if current_user.get("role") != models.UserRole.FRANCHISEE.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tylko franczyzobiorca może generować kody polecające."
        )
        
    owner_id = current_user["_id"]
    
    # Sprawdź, czy użytkownik ma już aktywny kod
    existing_code = await db.referral_codes.find_one({
        "owner_id": owner_id,
        "uses_left": {"$gt": 0}
    })
    
    if existing_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Masz już aktywny kod z niezużytymi użyciami."
        )

    # Wygeneruj unikalny kod
    while True:
        new_code_str = generate_random_code()
        collision = await db.referral_codes.find_one({"code": new_code_str})
        if not collision:
            break

    new_code = {
        "code": new_code_str,
        "owner_id": owner_id,
        "uses_left": 5,
        "max_uses": 5,
        "reward_type": "referral",
        "reward_days": 90,
        "used_by": [],
        "created_at": datetime.utcnow()
    }
    
    result = await db.referral_codes.insert_one(new_code)
    new_code["_id"] = result.inserted_id
    new_code["active_referrals_count"] = 0
    new_code["free_access_until"] = current_user.get("free_access_until")
    
    return new_code


@router.get("/validate-code/{code}", response_model=schemas.PromoCodeValidationResponse)
async def validate_promo_or_referral_code(
    code: str,
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Publiczna weryfikacja kodu polecającego lub rabatowego (np. podczas rejestracji)."""
    clean_code = (code or "").strip().upper()
    if not clean_code:
        return schemas.PromoCodeValidationResponse(
            valid=False, code="", message="Wpisz kod rabatowy lub polecający."
        )

    code_doc = await db.referral_codes.find_one({"code": clean_code})
    if not code_doc:
        return schemas.PromoCodeValidationResponse(
            valid=False, code=clean_code, message="Nieprawidłowy kod rabatowy lub polecający."
        )
    if code_doc.get("uses_left", 0) <= 0:
        return schemas.PromoCodeValidationResponse(
            valid=False, code=clean_code, message="Ten kod osiągnął maksymalną liczbę użyć."
        )

    r_type = code_doc.get("reward_type", "referral")
    if r_type == "lifetime":
        return schemas.PromoCodeValidationResponse(
            valid=True,
            code=clean_code,
            reward_type="lifetime",
            reward_days=None,
            message="Kod VIP ważny! Otrzymujesz darmowy dostęp do aplikacji na zawsze.",
        )

    r_days = int(code_doc.get("reward_days") or 90)
    months_approx = max(1, round(r_days / 30))
    return schemas.PromoCodeValidationResponse(
        valid=True,
        code=clean_code,
        reward_type=r_type,
        reward_days=r_days,
        message=f"Kod ważny! Otrzymujesz {months_approx} mies. ({r_days} dni) darmowego dostępu.",
    )


@router.post("/admin/create-promo-code", response_model=schemas.ReferralCodeResponse)
async def create_admin_promo_code(
    payload: schemas.PromoCodeCreateRequest,
    current_user: dict = Depends(get_current_admin_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Tworzy kod rabatowy/VIP (w tym kod dający darmowy dostęp na zawsze: reward_type='lifetime')."""
    clean_code = (payload.code or generate_random_code(8)).strip().upper()
    existing = await db.referral_codes.find_one({"code": clean_code})
    if existing:
        raise HTTPException(status_code=400, detail=f"Kod '{clean_code}' już istnieje.")

    doc = {
        "code": clean_code,
        "owner_id": current_user["_id"],
        "uses_left": payload.max_uses,
        "max_uses": payload.max_uses,
        "reward_type": payload.reward_type,
        "reward_days": None if payload.reward_type == "lifetime" else (payload.reward_days or 90),
        "used_by": [],
        "created_at": datetime.utcnow(),
    }
    res = await db.referral_codes.insert_one(doc)
    doc["_id"] = res.inserted_id
    doc["active_referrals_count"] = 0
    return doc

@router.get("/my-code", response_model=schemas.ReferralCodeResponse)
async def get_my_referral_code(
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """
    Zwraca aktywny kod użytkownika, liczbę użyć i datę ważności darmowego dostępu.
    """
    owner_id = current_user["_id"]
    code_doc = await db.referral_codes.find_one(
        {"owner_id": owner_id},
        sort=[("created_at", -1)]
    )
    
    if not code_doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Nie znaleziono kodu polecającego."
        )
        
    response_data = code_doc.copy()
    response_data["free_access_until"] = current_user.get("free_access_until")
    used_by_ids = code_doc.get("used_by", []) or []
    if used_by_ids:
        active_cnt = await db.users.count_documents({
            "_id": {"$in": used_by_ids},
            "status": models.UserStatus.ACTIVE.value,
        })
    else:
        active_cnt = 0
    response_data["active_referrals_count"] = active_cnt
    
    return response_data

@router.post("/redeem-code/{code}", response_model=schemas.MessageResponse)
async def redeem_referral_code(
    code: str,
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """
    Wykorzystuje kod polecający.
    Nowy użytkownik (franczyzobiorca) zyskuje 90 dni, a właściciel kodu 30 dni.
    """
    # Sprawdzenia wstępne
    if current_user.get("role") != models.UserRole.FRANCHISEE.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tylko franczyzobiorca może realizować kody polecające."
        )
        
    user_id = current_user["_id"]

    clean_code = (code or "").strip().upper()
    # a) Sprawdza czy kod istnieje i czy uses_left > 0
    code_doc = await db.referral_codes.find_one({"code": clean_code})
    if not code_doc:
         raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Nieprawidłowy kod polecający lub rabatowy."
        )
        
    if code_doc.get("uses_left", 0) <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ten kod osiągnął maksymalną liczbę użyć."
        )
        
    if code_doc.get("reward_type", "referral") != "lifetime" and code_doc.get("owner_id") == user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nie możesz użyć własnego kodu polecającego."
        )

    # b) Sprawdza czy current_user już nie używał kodu
    has_used_any_code = await db.users.find_one({
        "_id": user_id,
        "used_referral_code": {"$exists": True}
    })
    
    if has_used_any_code and has_used_any_code.get("used_referral_code"):
         raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Już skorzystałeś z kodu polecającego lub rabatowego."
        )

    now = datetime.utcnow()
    reward_type = code_doc.get("reward_type", "referral")

    if reward_type == "lifetime":
        await db.users.update_one(
            {"_id": user_id},
            {
                "$set": {
                    "is_lifetime_free": True,
                    "is_subscription_active": True,
                    "isPremium": True,
                    "subscription_plan": "Kod VIP (Dożywotni)",
                    "free_access_until": datetime(2099, 12, 31, 23, 59, 59),
                    "used_referral_code": clean_code,
                    "referral_owner_rewarded": True,
                }
            }
        )
        await db.referral_codes.update_one(
            {"_id": code_doc["_id"]},
            {
                "$inc": {"uses_left": -1},
                "$push": {"used_by": user_id}
            }
        )
        return {"message": "Kod VIP zrealizowany! Otrzymujesz darmowy dostęp do systemu na zawsze."}

    # c) Standardowy kod polecający: +90 dni (3 mies.) dla nowego i +30 dni (1 mies.) dla polecającego
    reward_days = int(code_doc.get("reward_days") or 90)
    user_free_until = current_user.get("free_access_until")
    if not user_free_until or user_free_until < now:
        new_user_date = now + timedelta(days=reward_days)
    else:
        new_user_date = user_free_until + timedelta(days=reward_days)

    owner = await db.users.find_one({"_id": code_doc["owner_id"]}) if code_doc.get("owner_id") else None
    if owner:
        owner_free_until = owner.get("free_access_until")
        if not owner_free_until or owner_free_until < now:
            new_owner_date = now + timedelta(days=30)
        else:
            new_owner_date = owner_free_until + timedelta(days=30)
        await db.users.update_one(
            {"_id": owner["_id"]},
            {"$set": {"free_access_until": new_owner_date}}
        )

    await db.users.update_one(
        {"_id": user_id},
        {
            "$set": {
                "free_access_until": new_user_date,
                "used_referral_code": clean_code,
                "referral_owner_rewarded": True,
            }
        }
    )
    await db.referral_codes.update_one(
        {"_id": code_doc["_id"]},
        {
            "$inc": {"uses_left": -1},
            "$push": {"used_by": user_id}
        }
    )

    return {"message": "Kod został pomyślnie zrealizowany. Otrzymujesz 3 miesiące (90 dni) darmowego dostępu!"}

from pydantic import BaseModel

class ReceiptVerificationRequest(BaseModel):
    purchaseToken: str
    productId: str
    platform: str

from ..services.play_billing import verify_google_play_receipt

@router.post("/verify-receipt")
async def verify_receipt(
    request: ReceiptVerificationRequest,
    current_user: dict = Depends(get_current_active_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """
    Endpoint do walidacji paragonu zakupowego wysłanego przez aplikację mobilną.
    """
    user_id = current_user["_id"]

    # 1. Sprawdź, czy paragon nie został już wykorzystany przez innego użytkownika
    existing_receipt = await db.users.find_one({
        "purchaseToken": request.purchaseToken,
        "_id": {"$ne": user_id}
    })
    
    if existing_receipt:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ten paragon został już przypisany do innego konta."
        )

    if request.platform == 'android':
        verification = verify_google_play_receipt(request.purchaseToken, request.productId)
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Weryfikacja płatności na platformie iOS nie jest jeszcze wspierana."
        )

    if not verification.get("success"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=verification.get("error", "Weryfikacja paragonu nie powiodła się.")
        )
        
    if not verification.get("is_active"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subskrypcja wygasła lub została anulowana."
        )

    # Zaktualizuj bazę danych franczyzobiorcy
    expiry_date = verification.get("expiry_date", datetime.utcnow() + timedelta(days=30))
    
    await db.users.update_one(
        {"_id": user_id},
        {
            "$set": {
                "isPremium": True,
                "subscription_plan": request.productId,
                "subscription_valid_until": expiry_date,
                "purchaseToken": request.purchaseToken
            }
        }
    )

    return {"message": "Sukces, subskrypcja jest aktywna."}

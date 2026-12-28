# Plik: backend/app/dependencies.py

import logging
from fastapi import Depends, HTTPException, status, Header, Query, Request
from fastapi.security import OAuth2PasswordBearer
from jwt import PyJWTError
from bson import ObjectId
import motor.motor_asyncio
from typing import Optional
from datetime import datetime, timezone

from .database import get_db
from . import models, security

logger = logging.getLogger(__name__)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token")


def _coerce_utc_naive(val) -> Optional[datetime]:
    """Bezpiecznie konwertuje datetime (naive/aware) lub ISO string do naive UTC datetime."""
    if not val:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is not None:
            return val.astimezone(timezone.utc).replace(tzinfo=None)
        return val
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except Exception:
            return None
    return None

async def get_current_user(
    token: str = Depends(oauth2_scheme),
    x_franchise_code: Optional[str] = Header(None, alias="X-Franchise-Code"),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """
    Dekoduje token JWT, znajduje użytkownika i ustawia kontekst sklepu.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = security.decode_token(token)
        if payload is None:
            logger.warning("Authentication failed: Token decoding resulted in None payload.")
            raise credentials_exception

        if payload.get("type", "access") != "access":
            logger.warning("Authentication failed: Non-access token presented as access token.")
            raise credentials_exception

        user_id: str = payload.get("sub")
        if user_id is None:
            logger.warning("Authentication failed: Token does not contain a 'sub' (subject) claim.")
            raise credentials_exception

        user = await db.users.find_one({"_id": ObjectId(user_id)})
        if user is None:
            logger.warning(f"Authentication failed: User with ID '{user_id}' from token not found in database.")
            raise credentials_exception

        if int(payload.get("tv", 0)) != int(user.get("token_version", 0)):
            logger.warning(f"Authentication failed: Revoked token version for user {user_id}.")
            raise credentials_exception

        # --- LOGIKA MULTI-STORE (Context Switching) ---
        
        # 1. Pobierz listę dostępnych sklepów dla użytkownika
        # Jeśli user ma pole 'franchise_codes' (lista), użyj go.
        # Jeśli nie, użyj pojedynczego 'franchise_code' jako listy jednoelementowej.
        # POPRAWKA: Sanityzacja danych z bazy (strip)
        raw_codes = user.get("franchise_codes", [])
        available_franchises = [code.strip() for code in raw_codes if isinstance(code, str)]
        
        if not available_franchises and user.get("franchise_code"):
            code = user.get("franchise_code")
            if isinstance(code, str):
                available_franchises = [code.strip()]
            
        # 2. Ustal aktywny sklep
        active_franchise = None
        
        if x_franchise_code:
            # Sanityzacja nagłówka
            requested_code = x_franchise_code.strip()
            
            # Użytkownik prosi o konkretny sklep
            if requested_code in available_franchises:
                active_franchise = requested_code
            else:
                # POPRAWKA: Auto-korekta dla franczyzobiorców
                # Jeśli użytkownik prosi o sklep, do którego nie ma dostępu, ale ma dostęp do INNEGO sklepu,
                # to zamiast rzucać błędem 403, przekieruj go do jego domyślnego sklepu.
                # Jest to przydatne, gdy frontend ma zapamiętany stary kod sklepu (np. z poprzedniej sesji).
                
                logger.warning(f"Security/Fallback: User {user_id} requested {requested_code} but has access only to {available_franchises}. Fallback to default.")
                
                if available_franchises:
                    active_franchise = available_franchises[0]
                else:
                    # Jeśli nie ma dostępu do żadnego sklepu, to wtedy rzuć błąd
                    raise HTTPException(status_code=403, detail="Brak dostępu do wybranego sklepu.")
        else:
            # Brak nagłówka - użyj domyślnego (pierwszego lub jedynego)
            if available_franchises:
                active_franchise = available_franchises[0]
            else:
                # User bez sklepu (np. nowy admin globalny?)
                active_franchise = None

        # 3. Wstrzyknij aktywny sklep do obiektu użytkownika
        # Dzięki temu reszta aplikacji "myśli", że user jest przypisany tylko do tego sklepu
        if active_franchise:
            user["franchise_code"] = active_franchise
            
        # ----------------------------------------------

    except (PyJWTError, ValueError) as e:
        logger.warning(f"Authentication failed: Could not decode or validate token. Error: {e}", exc_info=True)
        raise credentials_exception
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"An unexpected error occurred during user authentication: {e}", exc_info=True)
        raise credentials_exception

    return user

async def get_current_active_user(
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """Sprawdza, czy użytkownik jest aktywny lub musi zmienić hasło oraz czy ma ważną subskrypcję.
    Przy wygasłej subskrypcji żądania odczytu (GET/HEAD/OPTIONS) są dozwolone w trybie podglądu,
    a akcje zapisu (POST/PUT/PATCH/DELETE) są blokowane paywallem (z wyjątkiem /payments, /auth, FCM).
    """
    if current_user.get("status") not in [models.UserStatus.ACTIVE.value, "needs_password_change"]:
        raise HTTPException(status_code=403, detail="Inactive user")

    # --- Blokada Dostępu (Paywall Read-Only) ---
    role = current_user.get("role")
    franchise_code = current_user.get("franchise_code")
    current_user["subscription_expired"] = False

    if role in [models.UserRole.FRANCHISEE.value, models.UserRole.EMPLOYEE.value] and franchise_code:
        # Znajdź wszystkich właścicieli (franczyzobiorców) przypisanych do tego sklepu.
        # Dzięki temu ważna subskrypcja / kod VIP na jednym koncie franczyzobiorcy sklepu
        # odblokowuje zarówno pracowników, jak i współfranczyzobiorców tego samego sklepu.
        store_franchisees = await db.users.find({
            "role": models.UserRole.FRANCHISEE.value,
            "$or": [
                {"franchise_code": franchise_code},
                {"franchise_codes": franchise_code}
            ]
        }).to_list(length=None)

        franchisees = []
        if role == models.UserRole.FRANCHISEE.value:
            franchisees.append(current_user)
            cur_id = str(current_user.get("_id"))
            for f in store_franchisees:
                if str(f.get("_id")) != cur_id:
                    franchisees.append(f)
        else:
            franchisees = store_franchisees

        if franchisees:
            now = datetime.utcnow()
            is_access_valid = False
            granting_account = None
            for f in franchisees:
                if f.get("is_lifetime_free"):
                    is_access_valid = True
                    granting_account = f
                    break
                free_access_until = _coerce_utc_naive(f.get("free_access_until"))
                subscription_valid_until = _coerce_utc_naive(f.get("subscription_valid_until"))
                is_premium = bool(f.get("is_subscription_active", False) or f.get("isPremium", False))
                status_reason = str(f.get("subscription_status_reason") or "").upper()

                has_free_access = bool(free_access_until and free_access_until > now)
                has_valid_subscription = bool(
                    (subscription_valid_until and subscription_valid_until > now and (is_premium or status_reason == "CANCELLATION"))
                    or (is_premium and subscription_valid_until is None)
                )
                if has_free_access or has_valid_subscription:
                    is_access_valid = True
                    granting_account = f
                    break

            if is_access_valid and role == models.UserRole.FRANCHISEE.value and granting_account is not None and granting_account is not current_user:
                # Uzupełnij w pamięci pola prezentacyjne profilu z konta udzielającego licencji na sklepie
                if granting_account.get("is_lifetime_free") and not current_user.get("is_lifetime_free"):
                    current_user["is_lifetime_free"] = True
                if granting_account.get("is_subscription_active") or granting_account.get("isPremium"):
                    current_user["is_subscription_active"] = True
                    current_user["isPremium"] = True
                if not current_user.get("subscription_plan") and granting_account.get("subscription_plan"):
                    current_user["subscription_plan"] = granting_account.get("subscription_plan")
                if not current_user.get("subscription_valid_until") and granting_account.get("subscription_valid_until"):
                    current_user["subscription_valid_until"] = granting_account.get("subscription_valid_until")
                if not current_user.get("free_access_until") and granting_account.get("free_access_until"):
                    current_user["free_access_until"] = granting_account.get("free_access_until")

            if not is_access_valid:
                current_user["subscription_expired"] = True
                req_path = request.url.path if request and request.url else ""
                req_method = (request.method or "GET").upper() if request else "GET"

                is_read_only_method = req_method in ("GET", "HEAD", "OPTIONS")
                is_allowed_write_path = (
                    req_path.startswith("/payments")
                    or req_path.startswith("/auth")
                    or req_path == "/users/me/fcm-token"
                )

                if not is_read_only_method and not is_allowed_write_path:
                    if role == models.UserRole.FRANCHISEE.value:
                        raise HTTPException(
                            status_code=status.HTTP_402_PAYMENT_REQUIRED,
                            detail="subscription_expired"
                        )
                    else:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="franchise_subscription_expired"
                        )

    return current_user


async def get_current_admin_user(current_user: dict = Depends(get_current_active_user)):
    """Sprawdza, czy aktywny użytkownik ma uprawnienia administracyjne."""
    if current_user.get("role") not in [models.UserRole.ADMIN.value, models.UserRole.FRANCHISEE.value]:
        raise HTTPException(status_code=403, detail="Not enough permissions")
    return current_user

# --- ZALEŻNOŚCI DLA PDF I POBIERANIA PLIKÓW (Query Param + Header Auth) ---
async def get_current_user_query(
    request: Request,
    token: Optional[str] = Query(None),
    authorization: Optional[str] = Header(None),
    x_franchise_code: Optional[str] = Header(None, alias="X-Franchise-Code"),
    franchise_code: Optional[str] = Query(None),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
) -> dict:
    """
    Alternatywna metoda autentykacji akceptująca token w parametrze URL (?token=...) lub nagłówku Header.
    Dostępna dla każdego aktywnego użytkownika (pracownik, franczyzobiorca, admin).
    """
    token_to_use = None
    
    if authorization and authorization.startswith("Bearer "):
        token_to_use = authorization.split(" ")[1]
    elif token:
        token_to_use = token
        
    if not token_to_use:
         raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
        
    effective_franchise = x_franchise_code or franchise_code
    # 1. Pobierz usera (dekodowanie tokenu)
    user = await get_current_user(token=token_to_use, x_franchise_code=effective_franchise, db=db)
    
    # 2. Sprawdź czy aktywny
    return await get_current_active_user(request=request, current_user=user, db=db)


async def get_current_admin_user_query(
    request: Request,
    token: Optional[str] = Query(None),
    authorization: Optional[str] = Header(None),
    x_franchise_code: Optional[str] = Header(None, alias="X-Franchise-Code"),
    franchise_code: Optional[str] = Query(None),
    db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
) -> dict:
    """
    Wymaga uprawnień administratora lub franczyzobiorcy z obsługą tokenu z Header lub Query Param.
    """
    user = await get_current_user_query(
        request=request,
        token=token,
        authorization=authorization,
        x_franchise_code=x_franchise_code,
        franchise_code=franchise_code,
        db=db
    )
    return await get_current_admin_user(current_user=user)


from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from datetime import date, datetime, timedelta, time
from typing import List, Optional
import logging
import motor.motor_asyncio
from bson import ObjectId
import holidays

from ..database import get_db
from ..dependencies import get_current_admin_user, get_current_active_user, get_current_user_query
from .. import schemas, models
from ..services.schedule_service import _format_store_name
from ..services.pdf_service import (
    generate_hours_report_pdf, 
    generate_employee_hours_report_pdf, 
    generate_franchisee_matrix_hours_report_pdf, 
    parse_time
)

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/hours", response_model=List[schemas.ReportItem]) # ZMIANA: użycie nowego modelu
async def get_hours_report(
        start_date: date,
        end_date: date,
        franchise_code: Optional[str] = None,
        user_id: Optional[str] = None,
        current_user: dict = Depends(get_current_active_user),
        db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """
    Generuje raport godzin pracy (JSON).
    Dostępny dla admina/franczyzobiorcy (widzi wszystkich) oraz pracownika (widzi tylko siebie).
    """
    try:
        # --- ZMIANA: RBAC (Sprawdzanie uprawnień) ---
        if current_user["role"] == models.UserRole.EMPLOYEE.value:
            if user_id and user_id != str(current_user["_id"]):
                raise HTTPException(status_code=403, detail="Brak dostępu do danych innych pracowników.")
            # Pracownik może widzieć tylko swoje dane (ze wszystkich przypisanych sklepów, chyba że podano jawny franchise_code)
            user_id = str(current_user["_id"])
        else:
            # Dla admina/franchisee, upewnijmy się że franchise_code jest ustawiony (zabezpieczenie)
            if not franchise_code and current_user["role"] == models.UserRole.FRANCHISEE.value:
                franchise_code = current_user.get("franchise_code")
        # --------------------------------------------

        query = {
            "date": {
                "$gte": datetime.combine(start_date, datetime.min.time()),
                "$lte": datetime.combine(end_date, datetime.max.time())
            }
        }

        # Filtrowanie po user_id (obsługa ObjectId i string)
        if user_id:
            if ObjectId.is_valid(user_id):
                query["user_id"] = {"$in": [ObjectId(user_id), user_id]}
            else:
                query["user_id"] = user_id

        # Filtrowanie po franczyzie (jeśli nie podano konkretnego user_id lub jesteśmy adminem sklepu)
        if franchise_code and not user_id:
            franchise_users = await db.users.find({
                "$or": [
                    {"franchise_code": franchise_code},
                    {"franchise_codes": franchise_code}
                ],
                "role": {"$in": [models.UserRole.EMPLOYEE.value, models.UserRole.FRANCHISEE.value]}
            }).to_list(length=None)
            franchise_user_ids = [user["_id"] for user in franchise_users]
            query["user_id"] = {"$in": franchise_user_ids + [str(uid) for uid in franchise_user_ids]}
        elif franchise_code and user_id:
            query["franchise_code"] = franchise_code

        # Pobranie grafików
        schedules = await db.schedule.find(query).to_list(length=None)

        # Pobranie danych o użytkownikach (obsługa ObjectId i str)
        raw_uids = {s["user_id"] for s in schedules if s.get("user_id") is not None}
        user_ids = [ObjectId(str(uid)) if ObjectId.is_valid(str(uid)) else uid for uid in raw_uids]
        users = await db.users.find({"_id": {"$in": user_ids}}).to_list(length=None)
        user_dict = {str(user["_id"]): user for user in users}

        # Pobranie nazw sklepów dla wyników raportu (multi-store)
        all_fcs = set()
        for s in schedules:
            if s.get("franchise_code"):
                all_fcs.add(str(s["franchise_code"]).strip())
        for u in user_dict.values():
            if u.get("franchise_code"):
                all_fcs.add(str(u["franchise_code"]).strip())
            for fc in (u.get("franchise_codes") or []):
                if fc:
                    all_fcs.add(str(fc).strip())
        if franchise_code:
            all_fcs.add(str(franchise_code).strip())

        store_name_map = {}
        if all_fcs:
            store_docs = await db.stores.find({"franchise_code": {"$in": list(all_fcs)}}).to_list(length=None)
            for st in store_docs:
                fc_key = str(st.get("franchise_code") or "").strip()
                if fc_key:
                    store_name_map[fc_key] = _format_store_name(st, fc_key)

        report_data = []
        for s in schedules:
            user_info = user_dict.get(str(s.get("user_id")))
            if user_info:
                # Use parse_time helper for robustness
                start_time = parse_time(s.get('start_time'))
                end_time = parse_time(s.get('end_time'))
                
                raw_d = s.get('date')
                if isinstance(raw_d, datetime):
                    s_date = raw_d.date()
                elif isinstance(raw_d, date):
                    s_date = raw_d
                elif isinstance(raw_d, str):
                    try: s_date = datetime.strptime(raw_d[:10], '%Y-%m-%d').date()
                    except: s_date = None
                else:
                    s_date = None

                if start_time and end_time and s_date:
                    start = datetime.combine(s_date, start_time)
                    end = datetime.combine(s_date, end_time)
                    if end < start:
                        end += timedelta(days=1)
                    duration = (end - start).total_seconds() / 3600

                    # Konwersja czasu na string dla Pydantic model (zgodnie ze schematem)
                    start_str = start_time.strftime('%H:%M:%S') if hasattr(start_time, 'strftime') else str(start_time)
                    end_str = end_time.strftime('%H:%M:%S') if hasattr(end_time, 'strftime') else str(end_time)
                    s_fc = s.get("franchise_code") or user_info.get("franchise_code")
                    s_fc_str = str(s_fc).strip() if s_fc else None

                    report_data.append({
                        "user_id": str(s['user_id']),
                        "first_name": user_info.get("first_name", ""),
                        "last_name": user_info.get("last_name", ""),
                        "date": datetime.combine(s_date, time.min),
                        "start_time": start_str,
                        "end_time": end_str,
                        "hours": round(duration, 2),
                        "franchise_code": s_fc_str,
                        "store_id": s_fc_str,
                        "store_name": store_name_map.get(s_fc_str, s_fc_str) if s_fc_str else None,
                        "shift_name": s.get("shift_name", "")
                    })

        # Dolicz godziny urlopu / L4 (8h * etat w dni robocze) dla pracowników UOP
        target_uids_for_leaves = []
        if user_id:
            target_uids_for_leaves = [ObjectId(user_id), user_id] if ObjectId.is_valid(user_id) else [user_id]
        elif franchise_code:
            target_uids_for_leaves = franchise_user_ids + [str(uid) for uid in franchise_user_ids]

        if target_uids_for_leaves:
            pl_holidays = holidays.Poland(years=list({start_date.year, end_date.year}))
            existing_dates_by_user = {(item["user_id"], item["date"].date()) for item in report_data}
            vacs = await db.vacations.find({
                "user_id": {"$in": target_uids_for_leaves},
                "status": {"$in": ["approved", "APPROVED", models.VacationStatus.APPROVED.value]},
                "start_date": {"$lte": datetime.combine(end_date, time.max)},
                "end_date": {"$gte": datetime.combine(start_date, time.min)},
            }).to_list(length=None)

            # Upewnij się, że mamy dane użytkowników dla urlopowiczów
            vac_uids = [ObjectId(str(v["user_id"])) for v in vacs if ObjectId.is_valid(str(v.get("user_id")))]
            if vac_uids:
                extra_users = await db.users.find({"_id": {"$in": vac_uids}}).to_list(length=None)
                for eu in extra_users:
                    user_dict.setdefault(str(eu["_id"]), eu)

            # Dociągnij nazwy ewentualnych dodatkowych sklepów z urlopów
            missing_vac_fcs = set()
            for v in vacs:
                uid_str = str(v.get("user_id"))
                u_info = user_dict.get(uid_str) or {}
                v_fc = v.get("franchise_code") or u_info.get("franchise_code")
                if v_fc:
                    v_fc_str = str(v_fc).strip()
                    if v_fc_str and v_fc_str not in store_name_map:
                        missing_vac_fcs.add(v_fc_str)
            if missing_vac_fcs:
                extra_stores = await db.stores.find({"franchise_code": {"$in": list(missing_vac_fcs)}}).to_list(length=None)
                for st in extra_stores:
                    fc_key = str(st.get("franchise_code") or "").strip()
                    if fc_key:
                        store_name_map[fc_key] = _format_store_name(st, fc_key)

            for v in vacs:
                uid_str = str(v.get("user_id"))
                u_info = user_dict.get(uid_str)
                if not u_info:
                    continue
                c_type = str(u_info.get("contract_type", "")).lower().strip()
                if c_type not in ("uop", "umowa o pracę", "umowa o prace", models.ContractType.UOP.value.lower()):
                    continue
                fte = float(u_info.get("fte") or 1.0)
                v_fc = v.get("franchise_code") or u_info.get("franchise_code")
                v_fc_str = str(v_fc).strip() if v_fc else None
                v_s = v["start_date"].date() if isinstance(v["start_date"], datetime) else date.fromisoformat(str(v["start_date"])[:10])
                v_e = v["end_date"].date() if isinstance(v["end_date"], datetime) else date.fromisoformat(str(v["end_date"])[:10])
                cur_d = max(start_date, v_s)
                end_d = min(end_date, v_e)
                while cur_d <= end_d:
                    if cur_d.weekday() < 5 and cur_d not in pl_holidays and (uid_str, cur_d) not in existing_dates_by_user:
                        existing_dates_by_user.add((uid_str, cur_d))
                        report_data.append({
                            "user_id": uid_str,
                            "first_name": u_info.get("first_name", ""),
                            "last_name": u_info.get("last_name", ""),
                            "date": datetime.combine(cur_d, time.min),
                            "start_time": "08:00:00",
                            "end_time": "16:00:00",
                            "hours": round(8.0 * fte, 2),
                            "franchise_code": v_fc_str,
                            "store_id": v_fc_str,
                            "store_name": store_name_map.get(v_fc_str, v_fc_str) if v_fc_str else None,
                            "shift_name": "Urlop",
                        })
                    cur_d += timedelta(days=1)

        return report_data
    except HTTPException as he:
        raise he
    except Exception as e:
        logger.error(f"Błąd podczas generowania raportu godzin: {e}")
        raise HTTPException(status_code=500, detail="Błąd podczas generowania raportu godzin.")

@router.get("/hours/pdf")
async def get_hours_report_pdf_endpoint(
        start_date: date,
        end_date: date,
        user_id: Optional[str] = None,
        current_user: dict = Depends(get_current_user_query), # Supports Bearer Header and ?token=...
        db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """
    Generuje raport godzin pracy w formacie PDF.
    """
    try:
        # Security check: Employee can only download their own report
        if current_user["role"] == models.UserRole.EMPLOYEE.value:
            if user_id and user_id != "me" and user_id != str(current_user["_id"]):
                raise HTTPException(status_code=403, detail="Możesz pobrać tylko własny raport.")
            target_user_id = current_user["_id"]
        else:
            # Admin/Franchisee can download for specific user or all
            if user_id == "me":
                target_user_id = current_user["_id"]
            elif user_id:
                try: target_user_id = ObjectId(user_id)
                except: target_user_id = user_id
            else:
                target_user_id = None # All users

        query = {
            "date": {
                "$gte": datetime.combine(start_date, datetime.min.time()),
                "$lte": datetime.combine(end_date, datetime.max.time())
            }
        }

        if target_user_id:
            query["user_id"] = {"$in": [ObjectId(str(target_user_id)), str(target_user_id)]}
        else:
            # If no specific user, filter by franchise (for admin/franchisee)
            franchise_code = current_user.get("franchise_code")
            if franchise_code:
                franchise_users = await db.users.find({
                    "$or": [
                        {"franchise_code": franchise_code},
                        {"franchise_codes": franchise_code}
                    ],
                    "role": {"$in": [models.UserRole.EMPLOYEE.value, models.UserRole.FRANCHISEE.value]}
                }).to_list(length=None)
                franchise_user_ids = [user["_id"] for user in franchise_users]
                query["user_id"] = {"$in": franchise_user_ids + [str(uid) for uid in franchise_user_ids]}

        # Pobranie grafików
        schedules = await db.schedule.find(query).to_list(length=None)

        # Pobranie danych o użytkownikach (obsługa ObjectId i str)
        raw_uids = {s["user_id"] for s in schedules if s.get("user_id") is not None}
        user_ids = [ObjectId(str(uid)) if ObjectId.is_valid(str(uid)) else uid for uid in raw_uids]
        users = await db.users.find({"_id": {"$in": user_ids}}).to_list(length=None)
        user_dict = {str(user["_id"]): user for user in users}

        report_data = []
        for s in schedules:
            user_info = user_dict.get(str(s.get("user_id")))
            if user_info:
                # Use helper function to parse time securely (handles HH:MM and HH:MM:SS)
                s_start = parse_time(s.get('start_time'))
                s_end = parse_time(s.get('end_time'))
                
                raw_d = s.get('date')
                if isinstance(raw_d, datetime):
                    s_date = raw_d.date()
                elif isinstance(raw_d, date):
                    s_date = raw_d
                elif isinstance(raw_d, str):
                    try: s_date = datetime.strptime(raw_d[:10], '%Y-%m-%d').date()
                    except: s_date = None
                else:
                    s_date = None

                if s_start and s_end and s_date:
                    start_dt = datetime.combine(s_date, s_start)
                    end_dt = datetime.combine(s_date, s_end)
                    if end_dt < start_dt:
                        end_dt += timedelta(days=1)
                    duration = (end_dt - start_dt).total_seconds() / 3600

                    report_data.append({
                        "user_id": str(s['user_id']),
                        "first_name": user_info.get("first_name", ""),
                        "last_name": user_info.get("last_name", ""),
                        "date": s['date'],
                        "start_time": s_start,
                        "end_time": s_end,
                        "hours": duration,
                        "shift_name": s.get("shift_name", "")
                    })

        franchise_code_for_l4 = current_user.get("franchise_code")
        sick_leaves = await db.sick_leaves.find({
            "franchise_code": franchise_code_for_l4,
            "$or": [
                {"start_date": {"$lte": datetime.combine(end_date, time.max)}},
                {"end_date": {"$gte": datetime.combine(start_date, time.min)}}
            ]
        }).to_list(length=None) if franchise_code_for_l4 else []

        if target_user_id:
            # 1. RAPORT INDYWIDUALNY DLA PRACOWNIKA (Pionowa karta, bez wypłaty)
            user_obj = user_dict.get(ObjectId(str(target_user_id))) or user_dict.get(str(target_user_id))
            if not user_obj:
                user_obj = await db.users.find_one({"_id": ObjectId(str(target_user_id))}) or current_user
            
            vacations = await db.vacations.find({
                "user_id": {"$in": [ObjectId(str(target_user_id)), str(target_user_id)]},
                "status": models.VacationStatus.APPROVED.value,
                "start_date": {"$lte": datetime.combine(end_date, time.max)},
                "end_date": {"$gte": datetime.combine(start_date, time.min)}
            }).to_list(length=None)

            pdf_buffer = generate_employee_hours_report_pdf(
                report_data=report_data,
                user_info=user_obj,
                start_date=start_date,
                end_date=end_date,
                sick_leaves=sick_leaves,
                vacations=vacations
            )
            safe_last = "".join(c for c in user_obj.get("last_name", "Pracownik") if c.isalnum())
            filename = f"Karta_Czasu_Pracy_{safe_last}_{start_date}_{end_date}.pdf"
        else:
            # 2. RAPORT ZBIORCZY DLA FRANCZYZOBIORCY (Tabela macierzowa: rzędy dni, kolumny pracowników)
            vacations = await db.vacations.find({
                "franchise_code": franchise_code_for_l4,
                "status": models.VacationStatus.APPROVED.value,
                "start_date": {"$lte": datetime.combine(end_date, time.max)},
                "end_date": {"$gte": datetime.combine(start_date, time.min)}
            }).to_list(length=None) if franchise_code_for_l4 else []

            all_store_employees = franchise_users if 'franchise_users' in locals() and franchise_users else list(user_dict.values())
            pdf_buffer = generate_franchisee_matrix_hours_report_pdf(
                report_data=report_data,
                all_employees=all_store_employees,
                start_date=start_date,
                end_date=end_date,
                sick_leaves=sick_leaves,
                vacations=vacations,
                franchise_code=franchise_code_for_l4 or "Sklep"
            )
            filename = f"Zestawienie_Godzin_{franchise_code_for_l4 or 'sklep'}_{start_date}_{end_date}.pdf"
        
        return StreamingResponse(
            pdf_buffer, 
            media_type="application/pdf",
            headers={
                "Content-Disposition": f"inline; filename=\"{filename}\"",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Expose-Headers": "Content-Disposition"
            }
        )

    except Exception as e:
        logger.error(f"Błąd podczas generowania PDF raportu godzin: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Błąd podczas generowania raportu PDF.")


@router.get("/vacations", response_model=List[schemas.VacationReportRequest])
async def get_vacations_report(
        start_date: date,
        end_date: date,
        franchise_code: Optional[str] = None,
        user_id: Optional[str] = None,
        current_user: dict = Depends(get_current_admin_user),
        db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """
    Generuje raport urlopów dla administratora.
    """
    try:
        query = {
            "status": models.VacationStatus.APPROVED.value,
            "start_date": {"$lte": end_date},
            "end_date": {"$gte": start_date}
        }

        # Filtrowanie po user_id
        if user_id:
            query["user_id"] = ObjectId(user_id)

        # Filtrowanie po franczyzie
        if franchise_code:
            franchise_users = await db.users.find({"franchise_code": franchise_code}).to_list(length=None)
            franchise_user_ids = [user["_id"] for user in franchise_users]
            query["user_id"] = {"$in": franchise_user_ids}

        vacations = await db.vacations.find(query).to_list(length=None)

        user_ids = list({v["user_id"] for v in vacations})
        users = await db.users.find({"_id": {"$in": user_ids}}).to_list(length=None)
        user_dict = {user["_id"]: user for user in users}

        report_data = []
        for v in vacations:
            user_info = user_dict.get(v["user_id"])
            if user_info:
                report_data.append({
                    "user_id": str(v['user_id']),
                    "first_name": user_info.get("first_name", ""),
                    "last_name": user_info.get("last_name", ""),
                    "start_date": v['start_date'],
                    "end_date": v['end_date'],
                    "days_requested": v['days_requested'],
                    "reason": v.get('reason', '')
                })

        return report_data
    except Exception as e:
        logger.error(f"Błąd podczas generowania raportu urlopów: {e}")
        raise HTTPException(status_code=500, detail="Błąd podczas generowania raportu urlopów.")


@router.get("/availabilities", response_model=List[schemas.AvailabilityReportRequest])
async def get_availabilities_report(
        start_date: date,
        end_date: date,
        franchise_code: Optional[str] = None,
        user_id: Optional[str] = None,
        current_user: dict = Depends(get_current_admin_user),
        db: motor.motor_asyncio.AsyncIOMotorClient = Depends(get_db)
):
    """
    Generuje raport dostępności pracowników dla administratora.
    """
    try:
        query = {
            "date": {
                "$gte": datetime.combine(start_date, datetime.min.time()),
                "$lte": datetime.combine(end_date, datetime.max.time())
            }
        }

        # Filtrowanie po user_id
        if user_id:
            query["user_id"] = ObjectId(user_id)

        # Filtrowanie po franczyzie
        if franchise_code:
            franchise_users = await db.users.find({"franchise_code": franchise_code}).to_list(length=None)
            franchise_user_ids = [user["_id"] for user in franchise_users]
            query["user_id"] = {"$in": franchise_user_ids}

        availabilities = await db.availabilities.find(query).to_list(length=None)

        user_ids = list({a["user_id"] for a in availabilities})
        users = await db.users.find({"_id": {"$in": user_ids}}).to_list(length=None)
        user_dict = {user["_id"]: user for user in users}

        report_data = []
        for a in availabilities:
            user_info = user_dict.get(a["user_id"])
            if user_info:
                report_data.append({
                    "user_id": str(a['user_id']),
                    "first_name": user_info.get("first_name", ""),
                    "last_name": user_info.get("last_name", ""),
                    "date": a['date'],
                    "start_time": a['start_time'],
                    "end_time": a['end_time'],
                    "period_type": a['period_type'],
                })

        return report_data
    except Exception as e:
        logger.error(f"Błąd podczas generowania raportu dostępności: {e}")
        raise HTTPException(status_code=500, detail="Błąd podczas generowania raportu dostępności.")

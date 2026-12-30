# Plik: backend/app/services/schedule_service.py

import logging
from datetime import datetime, time, date, timedelta
from collections import defaultdict
from bson import ObjectId
from fastapi import HTTPException, status
import motor.motor_asyncio
from typing import List, Dict, Optional, Any, Tuple
import base64
import urllib.parse
from .. import models, schemas
import json
import calendar
import uuid
from .validator_service import ScheduleValidator
from .notification_service import send_push_to_user

# Ustawowe niedziele handlowe w Polsce (2024 - 2026)
STATUTORY_COMMERCIAL_SUNDAYS = {
    # 2024
    date(2024, 1, 28), date(2024, 3, 24), date(2024, 4, 28), 
    date(2024, 6, 30), date(2024, 8, 25), date(2024, 12, 15), date(2024, 12, 22),
    # 2025
    date(2025, 1, 26), date(2025, 4, 13), date(2025, 4, 27),
    date(2025, 6, 29), date(2025, 8, 31), date(2025, 12, 14), date(2025, 12, 21),
    # 2026
    date(2026, 1, 25), date(2026, 3, 29), date(2026, 4, 26),
    date(2026, 6, 28), date(2026, 8, 30), date(2026, 12, 13), date(2026, 12, 20),
}

logger = logging.getLogger(__name__)
PROMO_REFERENCE_DATE = date(2025, 9, 23)

def json_converter(o):
    if isinstance(o, ObjectId):
        return str(o)
    if isinstance(o, datetime):
        return o.isoformat()
    raise TypeError(f"Object of type {o.__class__.__name__} is not JSON serializable")

async def get_store_settings_and_holidays(db: motor.motor_asyncio.AsyncIOMotorDatabase, franchise_code: str):
    store_settings = await db.storesettings.find_one({"franchise_code": franchise_code})

    cutoff_dt = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=90)
    cutoff_str = cutoff_dt.strftime("%Y-%m-%d")
    await db.specialopeninghours.delete_many({
        "franchise_code": franchise_code,
        "$or": [
            {"date": {"$lt": cutoff_dt}},
            {"date": {"$type": "string", "$lt": cutoff_str}}
        ]
    })

    special_hours_cursor = db.specialopeninghours.find({"franchise_code": franchise_code})
    special_hours_list = await special_hours_cursor.to_list(length=None)
    
    holidays_map = {}
    for sh in special_hours_list:
        d = sh.get("date")
        if isinstance(d, datetime):
            date_str = d.strftime("%Y-%m-%d")
        elif isinstance(d, str):
            date_str = d[:10]
        else:
            continue
            
        holidays_map[date_str] = {
            "open_time": sh.get("open_time"),
            "close_time": sh.get("close_time"),
            "is_closed": sh.get("is_closed", False)
        }
        
        if sh.get("open_time") == sh.get("close_time") or not sh.get("open_time"):
            holidays_map[date_str]["is_closed"] = True

    return store_settings or {}, holidays_map

def resolve_shift_hours(date_obj: date, shift_type: str, store_settings: dict, holidays_map: dict) -> Tuple[str, str]:
    opening_hours = store_settings.get("opening_hours", {})
    if hasattr(opening_hours, "dict"):
        opening_hours = opening_hours.dict(by_alias=True)
        
    shift_hours = store_settings.get("shift_hours", {})

    def parse_t(t_val):
        if isinstance(t_val, time): return t_val
        try: return datetime.strptime(str(t_val), "%H:%M").time()
        except: 
            try: return datetime.strptime(str(t_val), "%H:%M:%S").time()
            except: return time(0, 0)

    date_str = date_obj.strftime("%Y-%m-%d")
    s_type = shift_type.lower()
    if s_type == "mid": s_type = "middle"
    if s_type == "m": s_type = "middle"

    # Zmiana promocji zawsze korzysta z godzin wybranych przez franczyzobiorcę (chyba że sklep nieczynny w święto)
    if s_type == "promo":
        if date_str in holidays_map and holidays_map[date_str].get("is_closed"):
            return ("00:00", "00:00")
        promo_setting = shift_hours.get("promo", {})
        p_start = promo_setting.get("start_time", "14:30")
        p_end = promo_setting.get("end_time", "23:00")
        if isinstance(p_start, time): p_start = p_start.strftime("%H:%M")
        if isinstance(p_end, time): p_end = p_end.strftime("%H:%M")
        return (p_start, p_end)

    # Domyślne godziny zmian skonfigurowane przez administratora
    default_shifts = {
        "morning": ("06:00", "14:30"),
        "middle": ("12:00", "20:00"),
        "closing": ("14:30", "23:00"),
        "promo": ("14:30", "23:00")
    }
    shift_setting = shift_hours.get(s_type, {})
    std_start_str = shift_setting.get("start_time", default_shifts.get(s_type, ("06:00", "14:30"))[0])
    std_end_str = shift_setting.get("end_time", default_shifts.get(s_type, ("06:00", "14:30"))[1])
    if isinstance(std_start_str, time): std_start_str = std_start_str.strftime("%H:%M")
    if isinstance(std_end_str, time): std_end_str = std_end_str.strftime("%H:%M")

    # Logika dla dni specjalnych (święta) i niedziel
    special_day = False
    open_time_str, close_time_str = None, None

    if date_str in holidays_map:
        holiday_info = holidays_map[date_str]
        if holiday_info.get("is_closed"):
            return ("00:00", "00:00")
        
        open_time_str = holiday_info.get("open_time")
        close_time_str = holiday_info.get("close_time")
        special_day = True
    elif date_obj.weekday() == 6: # Niedziela
        is_commercial = opening_hours.get("is_commercial_sunday", False)
        # Jeśli franczyzobiorca zaznaczył "Traktuj wszystkie niedziele jako niedziele handlowe"
        # lub data wypada w ustawową niedzielę handlową -> używamy standardowych godzin zmian
        if is_commercial or date_obj in STATUTORY_COMMERCIAL_SUNDAYS:
            weekday_settings = opening_hours.get("weekday", {})
            open_time_str = weekday_settings.get("from") or weekday_settings.get("start_time") or "06:00"
            close_time_str = weekday_settings.get("to") or weekday_settings.get("end_time") or "23:00"
        else:
            sunday_settings = opening_hours.get("sunday", {})
            open_time_str = sunday_settings.get("from") or sunday_settings.get("start_time") or "10:00"
            close_time_str = sunday_settings.get("to") or sunday_settings.get("end_time") or "20:00"
            # Traktuj jako krótszy dzień specjalny tylko jeśli godziny niedzielne są faktycznie krótsze od powszednich
            weekday_settings = opening_hours.get("weekday", {})
            w_open = weekday_settings.get("from") or weekday_settings.get("start_time") or "06:00"
            w_close = weekday_settings.get("to") or weekday_settings.get("end_time") or "23:00"
            if str(open_time_str)[:5] != str(w_open)[:5] or str(close_time_str)[:5] != str(w_close)[:5]:
                special_day = True

    if special_day:
        if isinstance(open_time_str, time): open_time_str = open_time_str.strftime("%H:%M")
        if isinstance(close_time_str, time): close_time_str = close_time_str.strftime("%H:%M")

        base_date = datetime(2000, 1, 1)
        start_dt = datetime.combine(base_date, parse_t(open_time_str))
        end_dt = datetime.combine(base_date, parse_t(close_time_str))
        if end_dt <= start_dt:
            end_dt += timedelta(days=1)
            
        duration_total = (end_dt - start_dt).total_seconds() / 3600.0
        
        # Dzielimy dzień na pół, aby uzyskać zmianę poranną i zamykającą w krótsze dni świąteczne/niedzielne
        mid_dt = start_dt + timedelta(hours=duration_total / 2)
        mid_time_str = mid_dt.strftime("%H:%M")
        
        if s_type == "morning":
            return (open_time_str, mid_time_str)
        elif s_type == "closing":
            return (mid_time_str, close_time_str)
        elif s_type == "middle":
            # Szanujemy godziny zmiany środkowej ustawione przez admina (np. 12:00-20:00),
            # przycinając je jedynie do godzin otwarcia punktu w ten dzień specjalny
            std_s_dt = datetime.combine(base_date, parse_t(std_start_str))
            std_e_dt = datetime.combine(base_date, parse_t(std_end_str))
            if std_e_dt <= std_s_dt:
                std_e_dt += timedelta(days=1)
            m_start_dt = max(start_dt, std_s_dt)
            m_end_dt = min(end_dt, std_e_dt)
            if m_end_dt > m_start_dt:
                return (m_start_dt.strftime("%H:%M"), m_end_dt.strftime("%H:%M"))
            return (open_time_str, close_time_str)
        else:
            return (open_time_str, close_time_str)

    return (std_start_str, std_end_str)

def calculate_actual_shift_times(shift_type: str, shift_date: date, store_settings: dict, holidays_map: dict) -> Tuple[str, str, float]:
    start_str, end_str = resolve_shift_hours(shift_date, shift_type, store_settings, holidays_map)
    
    def parse_t(t_val):
        try: return datetime.strptime(str(t_val), "%H:%M").time()
        except: return time(0, 0)
        
    base_date = datetime(2000, 1, 1)
    s_dt = datetime.combine(base_date, parse_t(start_str))
    e_dt = datetime.combine(base_date, parse_t(end_str))
    if e_dt <= s_dt:
        e_dt += timedelta(days=1)
    
    hours = round((e_dt - s_dt).total_seconds() / 3600.0, 2)
    if start_str == "00:00" and end_str == "00:00":
        hours = 0.0
        
    return (start_str, end_str, hours)


def apply_shift_times(schedule_data: dict, store_settings: dict, holidays_map: dict):
    if "schedule" not in schedule_data or not isinstance(schedule_data["schedule"], dict):
        return schedule_data

    for date_str, day_schedule in list(schedule_data["schedule"].items()):
        is_holiday = date_str in holidays_map
        holiday_info = holidays_map.get(date_str, {})

        if is_holiday and holiday_info.get("is_closed"):
            schedule_data["schedule"][date_str] = {"is_closed": True}
            continue

        try:
            shift_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            continue

        for shift_name, shift_details in day_schedule.items():
            if isinstance(shift_details, dict):
                # Zawsze wyliczamy domyślne godziny dla tej zmiany
                default_start, default_end = resolve_shift_hours(shift_date, shift_name, store_settings, holidays_map)

                # Sprawdzamy, czy w obiekcie (z bazy lub frontendu) wpisano już konkretne godziny
                existing_start = shift_details.get("start_time")
                existing_end = shift_details.get("end_time")

                # Jeśli w grafiku są już zapisane poprawne godziny (różne od 00:00) -> nigdy ich nie nadpisuj!
                if existing_start and existing_end and not (existing_start == "00:00" and existing_end == "00:00"):
                    if existing_start != default_start or existing_end != default_end:
                        shift_details["is_custom"] = True
                    if is_holiday:
                        shift_details["is_holiday"] = True
                    continue

                # W przeciwnym razie nakładamy domyślne
                shift_details["start_time"] = default_start
                shift_details["end_time"] = default_end
                if is_holiday:
                    shift_details["is_holiday"] = True

    return schedule_data

def validate_labor_laws(schedule_data: dict, user_map: dict = None):
    """
    Waliduje wymogi prawne, m.in. 11 godzin nieprzerwanego odpoczynku między zmianami.
    """
    if user_map is None:
        user_map = {}

    employee_shifts = defaultdict(list)
    schedule = schedule_data.get("schedule", {})

    for date_str, day_schedule in schedule.items():
        if day_schedule.get("is_closed"): continue

        try:
            current_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            continue

        for shift_name, shift_details in day_schedule.items():
            if not isinstance(shift_details, dict): continue

            start_str = shift_details.get("start_time", "00:00")
            end_str = shift_details.get("end_time", "00:00")

            if start_str == "00:00" and end_str == "00:00":
                continue

            try:
                start_t = datetime.strptime(start_str, "%H:%M").time()
            except ValueError:
                try:
                    start_t = datetime.strptime(start_str, "%H:%M:%S").time()
                except ValueError:
                    start_t = time(0, 0)

            try:
                end_t = datetime.strptime(end_str, "%H:%M").time()
            except ValueError:
                try:
                    end_t = datetime.strptime(end_str, "%H:%M:%S").time()
                except ValueError:
                    end_t = time(0, 0)

            current_start_dt = datetime.combine(current_date, start_t)
            current_end_dt = datetime.combine(current_date, end_t)

            if current_end_dt <= current_start_dt:
                current_end_dt += timedelta(days=1)

            for emp in shift_details.get("employees", []):
                emp_id = emp.get("id") if isinstance(emp, dict) else emp
                emp_id_str = str(emp_id) if emp_id else ""

                emp_s_str = (emp.get("start_time") if isinstance(emp, dict) else None) or start_str
                emp_e_str = (emp.get("end_time") if isinstance(emp, dict) else None) or end_str
                try:
                    emp_s_t = datetime.strptime(str(emp_s_str)[:5], "%H:%M").time()
                except ValueError:
                    emp_s_t = start_t
                try:
                    emp_e_t = datetime.strptime(str(emp_e_str)[:5], "%H:%M").time()
                except ValueError:
                    emp_e_t = end_t

                emp_start_dt = datetime.combine(current_date, emp_s_t)
                emp_end_dt = datetime.combine(current_date, emp_e_t)
                if emp_end_dt <= emp_start_dt:
                    emp_end_dt += timedelta(days=1)

                if emp_id_str in user_map:
                    u_info = user_map[emp_id_str]
                    emp_name = f"{u_info.get('first_name', '')} {u_info.get('last_name', '')}".strip()
                elif isinstance(emp, dict):
                    emp_name = f"{emp.get('first_name', '')} {emp.get('last_name', '')}".strip()
                else:
                    emp_name = ""

                if not emp_name:
                    emp_name = f"Pracownik ({emp_id})"

                if emp_id:
                    employee_shifts[emp_id_str].append({
                        "name": emp_name,
                        "start": emp_start_dt,
                        "end": emp_end_dt
                    })

    for emp_id, shifts in employee_shifts.items():
        shifts.sort(key=lambda x: x["start"])

        for i in range(len(shifts) - 1):
            current_shift = shifts[i]
            next_shift = shifts[i + 1]

            break_hours = (next_shift["start"] - current_shift["end"]).total_seconds() / 3600.0

            if 0 < break_hours < 11.0:
                emp_name = current_shift["name"]
                date1 = current_shift["start"].strftime("%d.%m")
                date2 = next_shift["start"].strftime("%d.%m")

                msg = f"Naruszenie Prawa Pracy: {emp_name} ma tylko {break_hours:.1f} godz. przerwy między {date1} a {date2} (wymagane 11h)."

                raise HTTPException(
                    status_code=400,
                    detail=msg
                )
async def enrich_schedule_data(db: motor.motor_asyncio.AsyncIOMotorDatabase, franchise_code: str, schedule_data: dict):
    store_settings, holidays_map = await get_store_settings_and_holidays(db, franchise_code)
    return apply_shift_times(schedule_data, store_settings, holidays_map)

def _decode_shift_id(raw_encoded: str) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Dekoduje identyfikator zmiany z formatu Base64, URL-safe Base64 lub jawnego 'scheduleId:YYYY-MM-DD:shiftType:userId'."""
    s = urllib.parse.unquote(str(raw_encoded or "").strip())
    if not s:
        return None, None, None, None

    if ":" in s:
        parts = s.split(":")
        if len(parts) >= 3:
            return parts[0] or None, parts[1] or None, parts[2] or None, (parts[3] if len(parts) >= 4 else None)

    padded = s + ("=" * (-len(s) % 4))
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            decoded = decoder(padded).decode("utf-8")
            if ":" in decoded:
                parts = decoded.split(":")
                if len(parts) >= 3:
                    return parts[0] or None, parts[1] or None, parts[2] or None, (parts[3] if len(parts) >= 4 else None)
        except Exception:
            continue

    if "-" in s:
        parts = s.split("-")
        if len(parts) >= 5 and len(parts[0]) == 4:
            return None, f"{parts[0]}-{parts[1]}-{parts[2]}", parts[3] or None, parts[4] or None

    return None, None, None, None


def _extract_user_franchises(current_user: dict) -> Tuple[Optional[str], List[str]]:
    franchise_code_raw = current_user.get("franchise_code")
    franchise_code = franchise_code_raw.strip() if isinstance(franchise_code_raw, str) and franchise_code_raw.strip() else None
    raw_list = current_user.get("franchise_codes") or []
    codes = [c.strip() for c in raw_list if isinstance(c, str) and c.strip()]
    if franchise_code and franchise_code not in codes:
        codes.append(franchise_code)
    return franchise_code, codes


def _normalize_target_shift_key(
    raw_type: Optional[str],
    day_sched: dict,
    user_id_str: Optional[str] = None,
    fallback_key: str = "morning",
) -> str:
    s = str(raw_type or fallback_key or "morning").strip().lower()
    if s in ("morning", "r", "rano", "ranek"):
        return "morning"
    if s in ("mid", "middle", "m", "środek", "srodek", "międzyzmiana", "miedzyzmiana"):
        if isinstance(day_sched, dict):
            if "middle" in day_sched:
                return "middle"
            if "mid" in day_sched:
                return "mid"
        return "middle"
    if s in ("closing", "z", "zamknięcie", "zamkniecie", "wieczór", "wieczor"):
        return "closing"
    if s in ("promo", "p", "promocja"):
        return "promo"
    if s in ("custom", "w", "własna", "wlasna", "inne") or s.startswith("custom"):
        if s.startswith("custom_"):
            return s
        if str(fallback_key or "").lower().startswith("custom"):
            return fallback_key
        if user_id_str:
            return f"custom_{str(user_id_str)[-4:]}"
        return "custom"
    return raw_type or fallback_key or "morning"


# Poniżej reszta pliku
async def update_shift_hours(db: motor.motor_asyncio.AsyncIOMotorDatabase, shift_id: str, shift_data: schemas.ShiftHoursUpdate, current_user: dict):
    schedule_id_str, date_str, shift_name, decoded_uid = _decode_shift_id(shift_id)
    user_id_str = str(shift_data.user_id or decoded_uid or "").strip() or None
    date_str = str(date_str or shift_data.date or "").strip() or None

    if not schedule_id_str or not date_str or not (shift_name or shift_data.shift_type):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Nieprawidłowy format ID zmiany.")

    schedule_oid = ObjectId(schedule_id_str) if ObjectId.is_valid(schedule_id_str) else schedule_id_str
    franchise_code, franchise_codes = _extract_user_franchises(current_user)
    is_admin = current_user.get("role") == models.UserRole.ADMIN.value

    query_by_id: Dict[str, Any] = {"_id": schedule_oid}
    if not is_admin and franchise_codes:
        query_by_id["franchise_code"] = {"$in": franchise_codes}

    schedule = await db.schedules.find_one(query_by_id)
    is_draft = False
    if not schedule:
        schedule = await db.schedule_drafts.find_one(query_by_id)
        if schedule:
            is_draft = True

    if not schedule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Grafik nie został znaleziony.")

    target_franchise_code = schedule.get("franchise_code") or franchise_code
    collection = db.schedule_drafts if is_draft else db.schedules

    if hasattr(shift_data.start_time, "strftime"):
        start_time_str = shift_data.start_time.strftime("%H:%M")
    else:
        start_time_str = str(shift_data.start_time).strip()[:5]

    if hasattr(shift_data.end_time, "strftime"):
        end_time_str = shift_data.end_time.strftime("%H:%M")
    else:
        end_time_str = str(shift_data.end_time).strip()[:5]

    raw_day_sched = schedule.get("schedule", {}).get(date_str, {})
    day_schedule: Dict[str, Any] = dict(raw_day_sched) if isinstance(raw_day_sched, dict) else {}
    day_schedule.pop("is_closed", None)

    def _emp_matches(emp_entry: Any, uid: str) -> bool:
        if isinstance(emp_entry, dict):
            eid = emp_entry.get("id") if emp_entry.get("id") is not None else emp_entry.get("_id")
            return str(eid) == str(uid)
        return str(emp_entry) == str(uid)

    # Ustal obecny klucz zmiany w tym dniu
    candidate_old_keys = []
    if shift_name:
        candidate_old_keys.append(shift_name)
        if shift_name == "mid":
            candidate_old_keys.append("middle")
        elif shift_name == "middle":
            candidate_old_keys.append("mid")

    matched_old_key = shift_name or "morning"
    for ck in candidate_old_keys:
        if ck in day_schedule:
            matched_old_key = ck
            break

    # Jeśli pracownik był przypisany w innym kluczu tego dnia (np. custom lub zmieniony klucz), znajdź go
    existing_emp_dict: Optional[dict] = None
    if user_id_str:
        for b_key, b_val in day_schedule.items():
            if b_key == "vacations" or not isinstance(b_val, dict):
                continue
            for e in b_val.get("employees", []) or []:
                if _emp_matches(e, user_id_str):
                    if isinstance(e, dict):
                        existing_emp_dict = e
                    if matched_old_key not in day_schedule or not any(
                        _emp_matches(x, user_id_str) for x in (day_schedule.get(matched_old_key, {}).get("employees") or [])
                    ):
                        matched_old_key = b_key
                    break

    target_key = _normalize_target_shift_key(
        shift_data.shift_type or matched_old_key,
        day_schedule,
        user_id_str=user_id_str,
        fallback_key=matched_old_key,
    )

    if user_id_str:
        user_oid = ObjectId(user_id_str) if ObjectId.is_valid(user_id_str) else None
        first_name = (existing_emp_dict or {}).get("first_name", "")
        last_name = (existing_emp_dict or {}).get("last_name", "")
        if not first_name and not last_name:
            user_doc = await db.users.find_one({"_id": user_oid}) if user_oid else None
            if not user_doc:
                user_doc = await db.users.find_one({"_id": user_id_str})
            if user_doc:
                first_name = user_doc.get("first_name", "")
                last_name = user_doc.get("last_name", "")

        updated_emp_obj = {
            "id": str(user_id_str),
            "first_name": first_name,
            "last_name": last_name,
            "start_time": start_time_str,
            "end_time": end_time_str,
        }

        # 1. Usuń pracownika ze wszystkich pozostałych zmian w tym dniu (gdy zmieniono typ zmiany)
        for b_key in list(day_schedule.keys()):
            if b_key == "vacations" or b_key == target_key:
                continue
            b_val = day_schedule.get(b_key)
            if not isinstance(b_val, dict):
                continue
            old_emps = b_val.get("employees") or []
            filtered_emps = [e for e in old_emps if not _emp_matches(e, user_id_str)]
            if len(filtered_emps) != len(old_emps):
                if not filtered_emps and str(b_key).lower().startswith("custom"):
                    day_schedule.pop(b_key, None)
                else:
                    new_b = dict(b_val)
                    new_b["employees"] = filtered_emps
                    day_schedule[b_key] = new_b

        # 2. Zaktualizuj lub dodaj pracownika w docelowej zmianie target_key
        target_bucket = dict(day_schedule.get(target_key) or {})
        target_emps = list(target_bucket.get("employees") or [])
        replaced = False
        new_target_emps = []
        for e in target_emps:
            if _emp_matches(e, user_id_str):
                new_target_emps.append(updated_emp_obj)
                replaced = True
            else:
                new_target_emps.append(e)
        if not replaced:
            new_target_emps.append(updated_emp_obj)

        target_bucket["employees"] = new_target_emps
        if len(new_target_emps) <= 1 or not target_bucket.get("start_time"):
            target_bucket["start_time"] = start_time_str
            target_bucket["end_time"] = end_time_str
            target_bucket["is_custom"] = True
        day_schedule[target_key] = target_bucket

        await collection.update_one(
            {"_id": schedule["_id"]},
            {
                "$set": {
                    f"schedule.{date_str}": day_schedule,
                    "updated_at": datetime.utcnow(),
                }
            },
        )

        # 3. Synchronizuj płaską kolekcję db.schedule dla opublikowanego grafiku
        if not is_draft:
            shift_d = datetime.strptime(date_str, "%Y-%m-%d").date()
            day_start_dt = datetime.combine(shift_d, time.min)
            day_end_dt = datetime.combine(shift_d, time.max)
            user_targets: List[Any] = [str(user_id_str)]
            if user_oid:
                user_targets.append(user_oid)

            await db.schedule.delete_many({
                "user_id": {"$in": user_targets},
                "franchise_code": target_franchise_code,
                "$or": [
                    {"date": {"$gte": day_start_dt, "$lte": day_end_dt}},
                    {"date": date_str},
                ],
            })
            await db.schedule.insert_one({
                "user_id": user_oid if user_oid else str(user_id_str),
                "franchise_code": target_franchise_code,
                "date": day_start_dt,
                "shift_name": target_key,
                "shift_type": target_key,
                "start_time": start_time_str,
                "end_time": end_time_str,
                "updated_at": datetime.utcnow(),
            })
    else:
        target_bucket = dict(day_schedule.get(target_key) or {})
        target_bucket["start_time"] = start_time_str
        target_bucket["end_time"] = end_time_str
        target_bucket["is_custom"] = True
        day_schedule[target_key] = target_bucket
        await collection.update_one(
            {"_id": schedule["_id"]},
            {
                "$set": {
                    f"schedule.{date_str}": day_schedule,
                    "updated_at": datetime.utcnow(),
                }
            },
        )

    return {"message": "Zmiana została zaktualizowana."}

async def get_schedules_history(
    db: motor.motor_asyncio.AsyncIOMotorDatabase, 
    current_user: dict,
    months: int = 6,
    published_only: bool = True,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None
) -> List[dict]:
    franchise_code = current_user.get("franchise_code")
    if not franchise_code:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Użytkownik nie jest przypisany.")

    store_settings, holidays_map = await get_store_settings_and_holidays(db, franchise_code)

    all_schedules = []
    query_filter = {"franchise_code": franchise_code}
    
    if start_date:
        dt_start = datetime.combine(start_date, time.min)
        query_filter["start_date"] = {"$gte": dt_start}
    else:
        cutoff_date = datetime.utcnow() - timedelta(days=30 * months)
        query_filter["start_date"] = {"$gte": cutoff_date}
    
    published_cursor = db.schedules.find(query_filter)
    async for schedule in published_cursor:
        if 'start_date' not in schedule:
            continue
        schedule["_id"] = str(schedule["_id"])
        if "status" not in schedule:
            schedule["status"] = "published"
            
        apply_shift_times(schedule, store_settings, holidays_map)
        all_schedules.append(schedule)
        
    if not published_only:
        drafts_cursor = db.schedule_drafts.find(query_filter)
        async for draft in drafts_cursor:
            if 'start_date' not in draft:
                continue
            draft["_id"] = str(draft["_id"])
            draft["is_published"] = False
            if "status" not in draft:
                draft["status"] = "DRAFT"
                
            apply_shift_times(draft, store_settings, holidays_map)
            all_schedules.append(draft)
        
    all_schedules.sort(key=lambda x: x['start_date'], reverse=True)
    return all_schedules

async def get_all_drafts_for_store(db: motor.motor_asyncio.AsyncIOMotorDatabase, current_user: dict) -> List[dict]:
    franchise_code = current_user.get("franchise_code")
    store_settings, holidays_map = await get_store_settings_and_holidays(db, franchise_code)

    drafts_cursor = db.schedule_drafts.find({"franchise_code": franchise_code})
    drafts = await drafts_cursor.to_list(length=None)
    
    for draft in drafts:
        draft["_id"] = str(draft["_id"])
        apply_shift_times(draft, store_settings, holidays_map)
        
    return drafts

async def publish_schedule_draft(db: motor.motor_asyncio.AsyncIOMotorDatabase, draft_id: str, current_user: dict):
    try:
        draft_object_id = ObjectId(draft_id)
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Nieprawidłowy format ID wersji roboczej.")

    draft = await db.schedule_drafts.find_one({"_id": draft_object_id})
    if not draft:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wersja robocza grafiku nie została znaleziona.")

    if current_user.get("franchise_code") != draft.get("franchise_code"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Brak uprawnień.")

    franchise_code = draft["franchise_code"]
    
    store_settings, holidays_map = await get_store_settings_and_holidays(db, franchise_code)
    apply_shift_times(draft, store_settings, holidays_map)

    # Pobieranie słownika pracowników do imion
    users_cursor = db.users.find({"franchise_code": franchise_code})
    users_list = await users_cursor.to_list(length=None)
    user_map = {str(u["_id"]): u for u in users_list}

    def _to_date(val) -> Optional[date]:
        if isinstance(val, datetime):
            return val.date()
        if isinstance(val, date):
            return val
        if isinstance(val, str):
            try:
                return datetime.fromisoformat(val.replace("Z", "")).date()
            except Exception:
                try:
                    return date.fromisoformat(val[:10])
                except Exception:
                    return None
        return None

    s_date_obj = _to_date(draft.get("start_date"))
    e_date_obj = _to_date(draft.get("end_date"))
    if not s_date_obj or not e_date_obj:
        raise HTTPException(status_code=400, detail="Nieprawidłowy zakres dat wersji roboczej.")

    start_date = datetime.combine(s_date_obj, time.min)
    end_date = datetime.combine(e_date_obj, time.min)
    end_date_inclusive = datetime.combine(e_date_obj, time.max)

    # NOWA WALIDACJA: Prawo Pracy (wraz z dniem sąsiednim na styku okresów)
    seam_prev_str = (s_date_obj - timedelta(days=1)).isoformat()
    seam_next_str = (e_date_obj + timedelta(days=1)).isoformat()
    seam_check_sched = dict(draft.get("schedule", {}))
    adj_docs = await db.schedules.find({
        "franchise_code": franchise_code,
        "$or": [
            {f"schedule.{seam_prev_str}": {"$exists": True}},
            {f"schedule.{seam_next_str}": {"$exists": True}},
        ]
    }).to_list(length=None)
    for adj in adj_docs:
        adj_s = adj.get("schedule", {})
        if isinstance(adj_s, dict):
            if seam_prev_str in adj_s and seam_prev_str not in seam_check_sched:
                seam_check_sched[seam_prev_str] = adj_s[seam_prev_str]
            if seam_next_str in adj_s and seam_next_str not in seam_check_sched:
                seam_check_sched[seam_next_str] = adj_s[seam_next_str]
    apply_shift_times({"schedule": seam_check_sched}, store_settings, holidays_map)
    validate_labor_laws({"schedule": seam_check_sched}, user_map)

    published_at = datetime.utcnow()
    published_by = current_user.get("email")

    await db.schedule.delete_many({
        "franchise_code": franchise_code,
        "date": {"$gte": start_date, "$lte": end_date_inclusive}
    })

    flat_shifts_to_insert = []
    for date_str, shifts in draft.get("schedule", {}).items():
        if not isinstance(shifts, dict) or "is_closed" in shifts:
            continue

        current_date = datetime.strptime(date_str, "%Y-%m-%d")
        for shift_name, shift_details in shifts.items():
            if not isinstance(shift_details, dict) or shift_name == "vacations":
                continue

            for employee in shift_details.get("employees", []):
                try:
                    emp_id_raw = employee.get("id") if isinstance(employee, dict) else employee
                    if not emp_id_raw:
                        continue
                    emp_uid = ObjectId(emp_id_raw) if ObjectId.is_valid(str(emp_id_raw)) else str(emp_id_raw)
                    emp_s_time = (employee.get("start_time") if isinstance(employee, dict) else None) or shift_details.get("start_time", "00:00")
                    emp_e_time = (employee.get("end_time") if isinstance(employee, dict) else None) or shift_details.get("end_time", "00:00")
                    flat_shifts_to_insert.append({
                        "franchise_code": franchise_code,
                        "user_id": emp_uid,
                        "date": current_date,
                        "shift_name": shift_name,
                        "shift_type": shift_name,
                        "start_time": str(emp_s_time)[:5],
                        "end_time": str(emp_e_time)[:5],
                        "published_at": published_at,
                        "published_by": published_by
                    })
                except (KeyError, TypeError) as e:
                    logger.error(f"Błąd przetwarzania pracownika: {e}")

    if flat_shifts_to_insert:
        await db.schedule.insert_many(flat_shifts_to_insert)

    draft_sched_map = draft.get("schedule", {}) or {}
    new_date_keys = set(draft_sched_map.keys())

    # Oczyść ewentualne pokrywające się dni w grafikach wykraczających poza bieżący miesiąc (np. tygodniowych na przełomie miesięcy)
    overlapping_docs = await db.schedules.find({
        "franchise_code": franchise_code,
        "start_date": {"$lte": end_date_inclusive},
        "end_date": {"$gte": start_date},
    }).to_list(length=None)

    same_month_mode = (s_date_obj.year == e_date_obj.year and s_date_obj.month == e_date_obj.month)
    m_first_d = date(s_date_obj.year, s_date_obj.month, 1)
    _, m_last_num = calendar.monthrange(s_date_obj.year, s_date_obj.month)
    m_last_d = date(s_date_obj.year, s_date_obj.month, m_last_num)

    for ov_doc in overlapping_docs:
        ov_s = _to_date(ov_doc.get("start_date"))
        ov_e = _to_date(ov_doc.get("end_date"))
        if same_month_mode and ov_s and ov_e and m_first_d <= ov_s and ov_e <= m_last_d:
            # Zostanie scalony poniżej w jeden spójny grafik miesięczny
            continue
        ov_map = ov_doc.get("schedule", {})
        if isinstance(ov_map, dict):
            cleaned_map = {k: v for k, v in ov_map.items() if k not in new_date_keys}
            if not cleaned_map:
                await db.schedules.delete_one({"_id": ov_doc["_id"]})
            elif len(cleaned_map) != len(ov_map):
                rem_dates = sorted(d for d in (_to_date(k) for k in cleaned_map.keys()) if d is not None)
                await db.schedules.update_one(
                    {"_id": ov_doc["_id"]},
                    {
                        "$set": {
                            "schedule": cleaned_map,
                            "start_date": datetime.combine(rem_dates[0], time.min),
                            "end_date": datetime.combine(rem_dates[-1], time.min),
                        }
                    },
                )

    published_id = None
    if same_month_mode:
        m_start_dt = datetime.combine(m_first_d, time.min)
        m_end_dt = datetime.combine(m_last_d, time.max)
        same_month_docs = await db.schedules.find({
            "franchise_code": franchise_code,
            "start_date": {"$gte": m_start_dt, "$lte": m_end_dt},
            "end_date": {"$gte": m_start_dt, "$lte": m_end_dt},
        }).sort("start_date", 1).to_list(length=None)

        if same_month_docs:
            merged_sched_map: Dict[str, Any] = {}
            min_d = s_date_obj
            max_d = e_date_obj
            for sm_doc in same_month_docs:
                sm_s = _to_date(sm_doc.get("start_date"))
                sm_e = _to_date(sm_doc.get("end_date"))
                if sm_s and sm_s < min_d:
                    min_d = sm_s
                if sm_e and sm_e > max_d:
                    max_d = sm_e
                if isinstance(sm_doc.get("schedule"), dict):
                    merged_sched_map.update(sm_doc["schedule"])
            merged_sched_map.update(draft_sched_map)
            sorted_merged_map = dict(sorted(merged_sched_map.items(), key=lambda kv: kv[0]))

            primary_id = same_month_docs[0]["_id"]
            await db.schedules.update_one(
                {"_id": primary_id},
                {
                    "$set": {
                        "franchise_code": franchise_code,
                        "start_date": datetime.combine(min_d, time.min),
                        "end_date": datetime.combine(max_d, time.min),
                        "schedule": sorted_merged_map,
                        "is_published": True,
                        "published_at": published_at,
                        "published_by": published_by,
                        "status": "published",
                    }
                },
            )
            extra_ids = [d["_id"] for d in same_month_docs[1:]]
            if extra_ids:
                await db.schedules.delete_many({"_id": {"$in": extra_ids}})
            published_id = primary_id

    if not published_id:
        nested_schedule_doc = {
            "franchise_code": franchise_code,
            "start_date": start_date,
            "end_date": end_date,
            "schedule": draft_sched_map,
            "is_published": True,
            "published_at": published_at,
            "published_by": published_by,
            "status": "published",
            "created_at": published_at
        }
        update_res = await db.schedules.update_one(
            {"franchise_code": franchise_code, "start_date": start_date, "end_date": end_date},
            {"$set": nested_schedule_doc},
            upsert=True
        )
        published_id = update_res.upserted_id
        if not published_id:
            published_doc = await db.schedules.find_one(
                {"franchise_code": franchise_code, "start_date": start_date, "end_date": end_date},
                {"_id": 1}
            )
            published_id = published_doc["_id"] if published_doc else None

    await db.schedule_drafts.delete_one({"_id": draft_object_id})
    return {
        "detail": "Grafik został pomyślnie opublikowany.",
        "schedule_id": str(published_id) if published_id else None,
    }

async def delete_published_schedule(db: motor.motor_asyncio.AsyncIOMotorDatabase, schedule_id: str, current_user: dict):
    try:
        schedule_object_id = ObjectId(schedule_id)
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Nieprawidłowy format ID grafiku.")

    schedule = await db.schedules.find_one({"_id": schedule_object_id})
    if not schedule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Grafik nie został znaleziony.")

    if current_user.get("franchise_code") != schedule.get("franchise_code"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Brak uprawnień.")

    franchise_code = schedule["franchise_code"]
    start_date = schedule["start_date"]
    end_date = schedule["end_date"]

    # Usuń z schedules (główny dokument)
    await db.schedules.delete_one({"_id": schedule_object_id})

    # Usuń szczegółowe przypisania z schedule
    await db.schedule.delete_many({
        "franchise_code": franchise_code, 
        "date": {"$gte": start_date, "$lte": end_date}
    })

    return {"detail": "Opublikowany grafik został pomyślnie usunięty."}

def _format_store_name(store_doc: Optional[dict], franchise_code: str) -> str:
    if store_doc and isinstance(store_doc, dict):
        street = str(store_doc.get("street") or "").strip()
        building = str(store_doc.get("building_number") or "").strip()
        city = str(store_doc.get("city") or "").strip()
        if street and building:
            return f"ul. {street} {building}"
        if street:
            return f"ul. {street}"
        if city:
            return f"{city} ({franchise_code})"
    return franchise_code


async def get_employee_schedule(db: motor.motor_asyncio.AsyncIOMotorDatabase, current_user: dict, month: Optional[int] = None, year: Optional[int] = None) -> List[dict]:
    store_codes: List[str] = []
    seen_codes = set()

    def _add_code(code: Optional[Any]):
        if not code:
            return
        code_str = str(code).strip()
        if code_str and code_str not in seen_codes:
            seen_codes.add(code_str)
            store_codes.append(code_str)

    _add_code(current_user.get("franchise_code"))
    for fc in (current_user.get("franchise_codes") or []):
        _add_code(fc)

    user_id_raw = current_user.get("_id")
    if user_id_raw is not None:
        user_id_str = str(user_id_raw)
        user_id_variants: List[Any] = [user_id_str]
        if ObjectId.is_valid(user_id_str):
            user_id_variants.append(ObjectId(user_id_str))
        assigned_fcs = await db.schedule.distinct("franchise_code", {"user_id": {"$in": user_id_variants}})
        for fc in (assigned_fcs or []):
            _add_code(fc)

    if not store_codes:
        return []

    query: Dict[str, Any] = {"franchise_code": {"$in": store_codes}, "is_published": True}

    if month and year:
        last_day = calendar.monthrange(year, month)[1]
        start_of_month = datetime(year, month, 1)
        end_of_month = datetime(year, month, last_day, 23, 59, 59)
        query["start_date"] = {"$lte": end_of_month}
        query["end_date"] = {"$gte": start_of_month}

    schedules_cursor = db.schedules.find(query, sort=[("start_date", 1)])
    schedules = await schedules_cursor.to_list(length=None)

    if not schedules:
        return []

    users = await db.users.find({
        "$or": [
            {"franchise_code": {"$in": store_codes}},
            {"franchise_codes": {"$in": store_codes}},
        ]
    }).to_list(length=None)
    user_map = {str(u["_id"]): u for u in users}

    stores = await db.stores.find({"franchise_code": {"$in": store_codes}}).to_list(length=None)
    store_name_map: Dict[str, str] = {}
    for s in stores:
        fc = str(s.get("franchise_code") or "").strip()
        if fc:
            store_name_map[fc] = _format_store_name(s, fc)

    result_list = []

    for schedule in schedules:
        schedule["_id"] = str(schedule["_id"])
        schedule["id"] = schedule["_id"]
        if "status" not in schedule or not schedule["status"]:
            schedule["status"] = "published"

        sched_fc = str(schedule.get("franchise_code") or (store_codes[0] if store_codes else "")).strip()
        sched_store_name = store_name_map.get(sched_fc, sched_fc)
        schedule["franchise_code"] = sched_fc
        schedule["store_name"] = sched_store_name

        await enrich_schedule_data(db, sched_fc, schedule)

        shifts_by_date = {}
        schedule_data = schedule.get("schedule", {})

        for date_str, day_schedule in schedule_data.items():
            shifts_list = []
            if isinstance(day_schedule, dict):
                if day_schedule.get("is_closed"):
                    shifts_by_date[date_str] = []
                    continue

                for shift_name, shift_details in day_schedule.items():
                    if isinstance(shift_details, dict):
                        start_time_str = shift_details.get("start_time", "00:00")
                        end_time_str = shift_details.get("end_time", "00:00")
                        start_iso = start_time_str
                        end_iso = end_time_str

                        employees = shift_details.get("employees", [])
                        for emp in employees:
                            user_id = emp.get("id") if isinstance(emp, dict) else emp
                            if user_id:
                                emp_start = (emp.get("start_time") if isinstance(emp, dict) else None) or start_iso
                                emp_end = (emp.get("end_time") if isinstance(emp, dict) else None) or end_iso
                                raw_id = f"{schedule['id']}:{date_str}:{shift_name}:{user_id}"
                                shift_id = base64.b64encode(raw_id.encode('utf-8')).decode('utf-8')

                                shift_obj = {
                                    "shift_id": shift_id,
                                    "user_id": user_id,
                                    "shift_type": shift_name,
                                    "start_time": emp_start,
                                    "end_time": emp_end,
                                    "franchise_code": sched_fc,
                                    "store_id": sched_fc,
                                    "store_name": sched_store_name,
                                }

                                if user_id in user_map:
                                    user = user_map[user_id]
                                    shift_obj["first_name"] = user.get("first_name", "")
                                    shift_obj["last_name"] = user.get("last_name", "")
                                    shift_obj["firstName"] = shift_obj["first_name"]
                                    shift_obj["lastName"] = shift_obj["last_name"]
                                    shift_obj["employee"] = {
                                        "id": user_id,
                                        "first_name": shift_obj["first_name"],
                                        "last_name": shift_obj["last_name"],
                                        "firstName": shift_obj["first_name"],
                                        "lastName": shift_obj["last_name"]
                                    }
                                    shift_obj["user"] = shift_obj["employee"]

                                shifts_list.append(shift_obj)
            shifts_by_date[date_str] = shifts_list

        schedule["shifts_by_date"] = shifts_by_date
        result_list.append(schedule)

    return result_list

async def update_draft_shift(db, draft_id, shift_data, current_user):
    pass

async def add_shift_to_schedule(db: motor.motor_asyncio.AsyncIOMotorDatabase, schedule_id: str, shift_data: dict, current_user: dict):
    user_id_str = str(shift_data.get("user_id") or "").strip()
    date_str = str(shift_data.get("date") or "").strip()
    shift_type = shift_data.get("shift_type", "morning")
    start_time_str = str(shift_data.get("start_time", "06:00")).strip()[:5]
    end_time_str = str(shift_data.get("end_time", "14:30")).strip()[:5]

    if not user_id_str or not date_str:
        raise HTTPException(status_code=400, detail="Wymagane pola: user_id oraz date.")

    franchise_code, franchise_codes = _extract_user_franchises(current_user)
    is_admin = current_user.get("role") == models.UserRole.ADMIN.value

    sched_query: Dict[str, Any] = {
        "_id": ObjectId(schedule_id) if ObjectId.is_valid(schedule_id) else schedule_id
    }
    if not is_admin and franchise_codes:
        sched_query["franchise_code"] = {"$in": franchise_codes}

    schedule_doc = await db.schedules.find_one(sched_query)
    is_draft = False
    if not schedule_doc:
        schedule_doc = await db.schedule_drafts.find_one(sched_query)
        if schedule_doc:
            is_draft = True

    if not schedule_doc:
        raise HTTPException(status_code=404, detail="Grafik nie został znaleziony.")

    target_franchise_code = schedule_doc.get("franchise_code") or franchise_code
    sched_id = schedule_doc["_id"]
    collection = db.schedule_drafts if is_draft else db.schedules

    raw_day_sched = schedule_doc.get("schedule", {}).get(date_str, {})
    day_sched: Dict[str, Any] = dict(raw_day_sched) if isinstance(raw_day_sched, dict) else {}
    day_sched.pop("is_closed", None)

    shift_key = _normalize_target_shift_key(shift_type, day_sched, user_id_str=user_id_str, fallback_key="morning")

    user_oid = ObjectId(user_id_str) if ObjectId.is_valid(user_id_str) else None
    user_doc = await db.users.find_one({"_id": user_oid}) if user_oid else None
    if not user_doc:
        user_doc = await db.users.find_one({"_id": user_id_str})

    first_name = user_doc.get("first_name", "") if user_doc else ""
    last_name = user_doc.get("last_name", "") if user_doc else ""

    emp_obj = {
        "id": str(user_id_str),
        "first_name": first_name,
        "last_name": last_name,
        "start_time": start_time_str,
        "end_time": end_time_str,
    }

    def _emp_matches(emp_entry: Any, uid: str) -> bool:
        if isinstance(emp_entry, dict):
            eid = emp_entry.get("id") if emp_entry.get("id") is not None else emp_entry.get("_id")
            return str(eid) == str(uid)
        return str(emp_entry) == str(uid)

    # Usuń ewentualne stare przypisanie tego pracownika w tym dniu ze wszystkich zmian
    for k in list(day_sched.keys()):
        if k == "vacations":
            continue
        b_val = day_sched.get(k)
        if not isinstance(b_val, dict):
            continue
        old_emps = b_val.get("employees") or []
        filtered_emps = [e for e in old_emps if not _emp_matches(e, user_id_str)]
        if len(filtered_emps) != len(old_emps):
            if not filtered_emps and str(k).lower().startswith("custom") and k != shift_key:
                day_sched.pop(k, None)
            else:
                new_b = dict(b_val)
                new_b["employees"] = filtered_emps
                day_sched[k] = new_b

    target_bucket = dict(day_sched.get(shift_key) or {})
    existing_emps_in_bucket = list(target_bucket.get("employees") or [])
    existing_emps_in_bucket.append(emp_obj)
    target_bucket["employees"] = existing_emps_in_bucket
    if len(existing_emps_in_bucket) <= 1 or not target_bucket.get("start_time"):
        target_bucket["start_time"] = start_time_str
        target_bucket["end_time"] = end_time_str
        target_bucket["is_custom"] = True
    day_sched[shift_key] = target_bucket

    await collection.update_one(
        {"_id": sched_id},
        {
            "$set": {
                f"schedule.{date_str}": day_sched,
                "updated_at": datetime.utcnow(),
            }
        },
    )

    if not is_draft:
        shift_d = datetime.strptime(date_str, "%Y-%m-%d").date()
        day_start_dt = datetime.combine(shift_d, time.min)
        day_end_dt = datetime.combine(shift_d, time.max)
        user_targets: List[Any] = [str(user_id_str)]
        if user_oid:
            user_targets.append(user_oid)

        await db.schedule.delete_many({
            "user_id": {"$in": user_targets},
            "franchise_code": target_franchise_code,
            "$or": [
                {"date": {"$gte": day_start_dt, "$lte": day_end_dt}},
                {"date": date_str},
            ],
        })
        await db.schedule.insert_one({
            "user_id": user_oid if user_oid else str(user_id_str),
            "franchise_code": target_franchise_code,
            "date": day_start_dt,
            "shift_name": shift_key,
            "shift_type": shift_key,
            "start_time": start_time_str,
            "end_time": end_time_str,
            "updated_at": datetime.utcnow(),
        })

    if user_oid and not is_draft:
        try:
            await send_push_to_user(
                db,
                user_oid,
                "Nowa zmiana w grafiku",
                f"Zostałeś przypisany do zmiany {shift_key} ({start_time_str}-{end_time_str}) w dniu {date_str}."
            )
        except Exception as e:
            logger.warning(f"Nie udało się wysłać powiadomienia push: {e}")

    return {"message": "Zmiana została pomyślnie dodana."}


async def delete_shift_from_schedule(db: motor.motor_asyncio.AsyncIOMotorDatabase, shift_id_encoded: str, current_user: dict):
    schedule_id_str, date_str, shift_name, user_id_str = _decode_shift_id(shift_id_encoded)

    if not date_str or not shift_name:
        raise HTTPException(status_code=400, detail="Nieprawidłowy format ID zmiany.")

    franchise_code, franchise_codes = _extract_user_franchises(current_user)
    is_admin = current_user.get("role") == models.UserRole.ADMIN.value

    schedule_doc = None
    is_draft = False

    if schedule_id_str:
        sched_query: Dict[str, Any] = {
            "_id": ObjectId(schedule_id_str) if ObjectId.is_valid(schedule_id_str) else schedule_id_str
        }
        if not is_admin and franchise_codes:
            sched_query["franchise_code"] = {"$in": franchise_codes}

        schedule_doc = await db.schedules.find_one(sched_query)
        if schedule_doc:
            is_draft = False
        else:
            schedule_doc = await db.schedule_drafts.find_one(sched_query)
            if schedule_doc:
                is_draft = True

    if not schedule_doc and franchise_codes:
        shift_d = datetime.strptime(date_str, "%Y-%m-%d").date()
        day_start_dt = datetime.combine(shift_d, time.min)
        day_end_dt = datetime.combine(shift_d, time.max)
        date_range_query = {
            "franchise_code": {"$in": franchise_codes},
            "start_date": {"$lte": day_end_dt},
            "end_date": {"$gte": day_start_dt},
        }
        schedule_doc = await db.schedules.find_one(date_range_query)
        if schedule_doc:
            is_draft = False
        else:
            schedule_doc = await db.schedule_drafts.find_one(date_range_query)
            if schedule_doc:
                is_draft = True

    if not schedule_doc:
        raise HTTPException(status_code=404, detail="Grafik nie został znaleziony.")

    target_franchise_code = schedule_doc.get("franchise_code") or franchise_code
    sched_id = schedule_doc["_id"]
    collection = db.schedule_drafts if is_draft else db.schedules

    shift_keys = [shift_name]
    if shift_name == "mid":
        shift_keys.append("middle")
    elif shift_name == "middle":
        shift_keys.append("mid")

    def _emp_matches(emp_entry: Any, uid: str) -> bool:
        if isinstance(emp_entry, dict):
            eid = emp_entry.get("id") if emp_entry.get("id") is not None else emp_entry.get("_id")
            return str(eid) == str(uid)
        return str(emp_entry) == str(uid)

    raw_day_sched = schedule_doc.get("schedule", {}).get(date_str, {})
    day_sched: Dict[str, Any] = dict(raw_day_sched) if isinstance(raw_day_sched, dict) else {}

    removed_any = False
    for s_key in list(shift_keys):
        if s_key not in day_sched or not isinstance(day_sched.get(s_key), dict):
            continue
        b_val = dict(day_sched[s_key])
        if user_id_str:
            old_emps = b_val.get("employees") or []
            filtered_emps = [e for e in old_emps if not _emp_matches(e, user_id_str)]
            if len(filtered_emps) != len(old_emps):
                removed_any = True
                if not filtered_emps and str(s_key).lower().startswith("custom"):
                    day_sched.pop(s_key, None)
                else:
                    b_val["employees"] = filtered_emps
                    day_sched[s_key] = b_val
        else:
            removed_any = True
            if str(s_key).lower().startswith("custom"):
                day_sched.pop(s_key, None)
            else:
                b_val["employees"] = []
                day_sched[s_key] = b_val

    # Fallback: jeśli nazwa zmiany uległa wcześniej zmianie (np. custom vs custom_xxxx), usuń tego pracownika z dowolnej zmiany roboczej w tym dniu
    if not removed_any and user_id_str:
        for b_key in list(day_sched.keys()):
            if b_key == "vacations" or not isinstance(day_sched.get(b_key), dict):
                continue
            b_val = dict(day_sched[b_key])
            old_emps = b_val.get("employees") or []
            filtered_emps = [e for e in old_emps if not _emp_matches(e, user_id_str)]
            if len(filtered_emps) != len(old_emps):
                if not filtered_emps and str(b_key).lower().startswith("custom"):
                    day_sched.pop(b_key, None)
                else:
                    b_val["employees"] = filtered_emps
                    day_sched[b_key] = b_val

    await collection.update_one(
        {"_id": sched_id},
        {
            "$set": {
                f"schedule.{date_str}": day_sched,
                "updated_at": datetime.utcnow(),
            }
        },
    )

    if not is_draft and user_id_str:
        shift_d = datetime.strptime(date_str, "%Y-%m-%d").date()
        day_start_dt = datetime.combine(shift_d, time.min)
        day_end_dt = datetime.combine(shift_d, time.max)
        user_oid = ObjectId(user_id_str) if ObjectId.is_valid(user_id_str) else None
        user_query: List[Any] = [str(user_id_str)]
        if user_oid:
            user_query.append(user_oid)

        await db.schedule.delete_many({
            "user_id": {"$in": user_query},
            "franchise_code": target_franchise_code,
            "$or": [
                {"date": {"$gte": day_start_dt, "$lte": day_end_dt}},
                {"date": date_str},
            ],
        })

    if not is_draft and user_id_str and ObjectId.is_valid(user_id_str):
        try:
            await send_push_to_user(
                db,
                ObjectId(user_id_str),
                "Zmiana w grafiku",
                f"Zostałeś usunięty ze zmiany w dniu {date_str}."
            )
        except Exception as e:
            logger.warning(f"Nie udało się wysłać powiadomienia push: {e}")

    return {"message": "Zmiana została pomyślnie usunięta."}
# Plik: backend/app/services/schedule_generator_service.py

import logging
from datetime import date, timedelta, datetime, time
from typing import List, Dict, Any, Set, Tuple, Optional
import motor.motor_asyncio
from collections import defaultdict
from bson import ObjectId
from fastapi import HTTPException, status
import random
import calendar
import holidays
from dataclasses import dataclass, field

from .. import models, schemas
from .schedule_service import get_store_settings_and_holidays, resolve_shift_hours, STATUTORY_COMMERCIAL_SUNDAYS
from .schedule_solver import ScheduleOptimizerEngine

logger = logging.getLogger(__name__)

PROMO_REFERENCE_DATE = date(2025, 9, 23)

@dataclass
class TimeRange:
    start: datetime
    end: datetime

    def overlaps(self, other: 'TimeRange') -> bool:
        # Dwie zmiany nakładają się na siebie, jeśli start jednej jest przed końcem drugiej (i vice versa)
        return max(self.start, other.start) < min(self.end, other.end)

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / 3600.0

@dataclass
class ShiftDemand:
    id: str
    time_range: TimeRange
    required_employees: int
    shift_type: str

@dataclass
class Employee:
    id: str
    db_id: ObjectId
    first_name: str
    last_name: str
    contract_type: str
    fte_or_target: float
    is_uop: bool = False
    is_franchisee: bool = False
    store_roles: List[str] = field(default_factory=list)
    
    # Input Constraints
    unavailabilities: List[TimeRange] = field(default_factory=list)
    requested_shifts: Dict[date, str] = field(default_factory=dict)
    requested_shift_hours: Dict[date, Tuple[str, str]] = field(default_factory=dict)
    preferences: Dict[str, Any] = field(default_factory=dict)
    boundary_shifts: List[schemas.BoundaryShiftSlot] = field(default_factory=list)

    # Stan wewnętrzny algorytmu (Solver State)
    assigned_shifts: List[ShiftDemand] = field(default_factory=list)
    target_hours: float = 0.0
    max_hours_override: Optional[float] = None
    worked_hours: float = 0.0

    @property
    def remaining_hours(self) -> float:
        return self.target_hours - self.worked_hours

def calculate_uop_hours(year: int, month: int, fte: float) -> float:
    """
    Wzór z art. 130 KP:
    1. (tygodnie pełne * 40h) + (pozostałe dni wystające od pon-pt * 8h)
    2. Odejmujemy 8h za każde święto wypadające w innym dniu niż niedziela.
    """
    pl_holidays = holidays.Poland(years=year)
    first_weekday, num_days = calendar.monthrange(year, month)
    
    full_weeks = num_days // 7
    remaining_days = num_days % 7
    
    work_hours = full_weeks * 40
    for i in range(remaining_days):
        current_weekday = (first_weekday + i) % 7
        if current_weekday < 5:  # 0 to poniedziałek, 4 to piątek
            work_hours += 8
            
    for day in range(1, num_days + 1):
        dt = date(year, month, day)
        if dt in pl_holidays:
            if dt.weekday() != 6:
                work_hours -= 8
                
    return work_hours * fte

class ScheduleGenerator:
    def __init__(self, db: motor.motor_asyncio.AsyncIOMotorDatabase, current_user: dict):
        self.db = db
        self.franchise_code = current_user.get("franchise_code")
        self.franchisee = current_user
        
        self.store_settings: Dict[str, Any] = {}
        self.holidays_map: Dict[str, Any] = {}
        
        self.db_employees: List[Dict[str, Any]] = []
        self.db_vacations: List[Dict[str, Any]] = []
        self.db_availabilities: List[Dict[str, Any]] = []
        
        self.employees: List[Employee] = []
        self.demands: List[ShiftDemand] = []
        self.logs: List[str] = []
        self.scheduled_dates_outside: Set[date] = set()
        self.outside_emp_shifts: Dict[str, List[Tuple[date, str, str, str, float]]] = defaultdict(list)
        self.preserved_draft_schedule_days: Dict[str, Any] = {}

    def _parse_date_safe(self, d_val) -> Optional[date]:
        if isinstance(d_val, datetime): return d_val.date()
        if isinstance(d_val, date): return d_val
        if isinstance(d_val, str):
            try: return datetime.strptime(d_val[:10], "%Y-%m-%d").date()
            except: pass
        return None

    async def _gather_data(self, start_date: date, end_date: date):
        self.store_settings, self.holidays_map = await get_store_settings_and_holidays(self.db, self.franchise_code)
        
        self.db_employees = await self.db.users.find({
            "franchise_code": self.franchise_code,
            "role": models.UserRole.EMPLOYEE.value,
            "status": models.UserStatus.ACTIVE.value
        }).to_list(length=None)
        
        # Właściciel (ajent) też jest uwzględniany na potrzeby grafiku
        if self.franchisee:
            f_id_str = str(self.franchisee.get("_id"))
            if not any(str(e.get("_id")) == f_id_str for e in self.db_employees):
                self.db_employees.append(self.franchisee)

        employee_ids = [emp["_id"] for emp in self.db_employees]
        employee_ids_str = [str(eid) for eid in employee_ids]
        employee_ids_obj = [ObjectId(eid) if not isinstance(eid, ObjectId) and ObjectId.is_valid(str(eid)) else eid for eid in employee_ids]
        all_emp_identifiers = list(set(employee_ids + employee_ids_str + employee_ids_obj))

        start_datetime = datetime.combine(start_date, time.min)
        end_datetime = datetime.combine(end_date, time.max)
        start_date_str = start_date.strftime("%Y-%m-%d")
        end_date_str = end_date.strftime("%Y-%m-%d")

        # Zakres pełnych miesięcy obejmujących generowany okres + 6 dni bufora na styku (dla ciągłości KP i bilansu miesiąca)
        m_first = date(start_date.year, start_date.month, 1)
        _, end_m_days = calendar.monthrange(end_date.year, end_date.month)
        m_last = date(end_date.year, end_date.month, end_m_days)
        ext_start = min(m_first, start_date - timedelta(days=6))
        ext_end = max(m_last, end_date + timedelta(days=6))
        ext_start_dt = datetime.combine(ext_start, time.min)
        ext_end_dt = datetime.combine(ext_end, time.max)
        ext_start_str = ext_start.strftime("%Y-%m-%d")
        ext_end_str = ext_end.strftime("%Y-%m-%d")

        # Pobieranie urlopów z całego zakresu miesięcznego (z odpornością na typy ObjectId/str oraz formaty dat)
        self.db_vacations = await self.db.vacations.find({
            "user_id": {"$in": all_emp_identifiers},
            "status": {"$in": ["approved", "APPROVED", models.VacationStatus.APPROVED.value]},
            "$or": [
                {"start_date": {"$lte": ext_end_dt}, "end_date": {"$gte": ext_start_dt}},
                {"start_date": {"$lte": ext_end_str}, "end_date": {"$gte": ext_start_str}}
            ]
        }).to_list(length=None)

        # Pobieranie zwolnień lekarskich / L4 z kolekcji leaves i sick_leaves
        for coll_name in ("leaves", "sick_leaves"):
            try:
                coll = getattr(self.db, coll_name, None)
                if coll is not None:
                    db_leaves = await coll.find({
                        "user_id": {"$in": all_emp_identifiers},
                        "$or": [
                            {"start_date": {"$lte": ext_end_dt}, "end_date": {"$gte": ext_start_dt}},
                            {"start_date": {"$lte": ext_end_str}, "end_date": {"$gte": ext_start_str}}
                        ]
                    }).to_list(length=None)
                    self.db_vacations.extend(db_leaves)
            except Exception as e:
                logger.warning(f"Nie udało się pobrać {coll_name}: {e}")

        # Pobieranie dyspozycji
        self.db_availabilities = await self.db.availability.find({
            "user_id": {"$in": all_emp_identifiers},
            "$or": [
                {"date": {"$gte": start_datetime, "$lte": end_datetime}},
                {"date": {"$gte": start_date_str, "$lte": end_date_str}}
            ]
        }).to_list(length=None)

        # Pobieranie istniejących grafików opublikowanych (oraz ewentualnego nieopublikowanego draftu z tego samego miesiąca)
        # w celu wyliczenia pozostałych godzin w miesiącu oraz zachowania ciągłości 11h / 35h / 5 dni na styku okresów
        self.scheduled_dates_outside = set()
        self.outside_emp_shifts = defaultdict(list)
        self.preserved_draft_schedule_days = {}

        day_emp_records: Dict[date, Dict[str, Tuple[str, str, str, float]]] = defaultdict(dict)

        def _shift_hours_len(s_hhmm: str, e_hhmm: str) -> float:
            st_t = self._parse_time(s_hhmm)
            et_t = self._parse_time(e_hhmm)
            base_d = date(2000, 1, 1)
            s_d = datetime.combine(base_d, st_t)
            e_d = datetime.combine(base_d, et_t)
            if e_d <= s_d:
                e_d += timedelta(days=1)
            return round((e_d - s_d).total_seconds() / 3600.0, 2)

        def _extract_nested_schedule_doc(sched_map: Dict[str, Any], mark_scheduled: bool = True):
            if not isinstance(sched_map, dict):
                return
            for d_key, day_data in sched_map.items():
                d_obj = self._parse_date_safe(d_key)
                if not d_obj or (start_date <= d_obj <= end_date):
                    continue
                if not (ext_start <= d_obj <= ext_end):
                    continue
                if mark_scheduled:
                    self.scheduled_dates_outside.add(d_obj)
                if not isinstance(day_data, dict) or day_data.get("is_closed"):
                    continue
                day_emp_records[d_obj].clear()
                for s_name, s_info in day_data.items():
                    if s_name not in ("morning", "mid", "middle", "closing", "promo") or not isinstance(s_info, dict):
                        continue
                    norm_s = "middle" if s_name == "mid" else s_name
                    def_s, def_e = resolve_shift_hours(d_obj, norm_s, self.store_settings, self.holidays_map)
                    grp_s = str(s_info.get("start_time") or def_s)[:5]
                    grp_e = str(s_info.get("end_time") or def_e)[:5]
                    for e_item in s_info.get("employees", []) or []:
                        if isinstance(e_item, dict):
                            uid = str(e_item.get("id") or e_item.get("_id") or "")
                            es = str(e_item.get("start_time") or grp_s)[:5]
                            ee = str(e_item.get("end_time") or grp_e)[:5]
                        else:
                            uid = str(e_item)
                            es, ee = grp_s, grp_e
                        if not uid or (es == "00:00" and ee == "00:00"):
                            continue
                        hrs = _shift_hours_len(es, ee)
                        if hrs > 0:
                            day_emp_records[d_obj][uid] = (norm_s, es, ee, hrs)

        # 1) Opublikowane grafiki z db.schedules
        pub_docs = await self.db.schedules.find({
            "franchise_code": self.franchise_code,
            "$or": [
                {"start_date": {"$lte": ext_end_dt}, "end_date": {"$gte": ext_start_dt}},
                {"start_date": {"$lte": ext_end_str}, "end_date": {"$gte": ext_start_str}},
            ]
        }).sort("start_date", 1).to_list(length=None)
        for p_doc in pub_docs:
            p_s = self._parse_date_safe(p_doc.get("start_date"))
            p_e = self._parse_date_safe(p_doc.get("end_date"))
            if p_s and p_e:
                c_d = max(ext_start, p_s)
                e_d = min(ext_end, p_e)
                while c_d <= e_d:
                    if not (start_date <= c_d <= end_date):
                        self.scheduled_dates_outside.add(c_d)
                    c_d += timedelta(days=1)
            _extract_nested_schedule_doc(p_doc.get("schedule", {}), mark_scheduled=True)

        # 2) Płaska kolekcja db.schedule (uwzględnia ewentualne wymiany zmian, L4 i ręczne korekty po publikacji)
        flat_docs = await self.db.schedule.find({
            "franchise_code": self.franchise_code,
            "$or": [
                {"date": {"$gte": ext_start_dt, "$lte": ext_end_dt}},
                {"date": {"$gte": ext_start_str, "$lte": ext_end_str}},
            ]
        }).to_list(length=None)
        flat_by_date: Dict[date, List[Dict[str, Any]]] = defaultdict(list)
        for f_doc in flat_docs:
            fd = self._parse_date_safe(f_doc.get("date"))
            if fd and not (start_date <= fd <= end_date) and (ext_start <= fd <= ext_end):
                flat_by_date[fd].append(f_doc)
        for fd, f_list in flat_by_date.items():
            self.scheduled_dates_outside.add(fd)
            day_emp_records[fd].clear()
            for f_doc in f_list:
                uid = str(f_doc.get("user_id") or "")
                raw_st = str(f_doc.get("shift_type") or f_doc.get("shift_name") or "morning").lower()
                norm_s = "middle" if raw_st == "mid" else raw_st
                def_s, def_e = resolve_shift_hours(fd, norm_s, self.store_settings, self.holidays_map)
                es = str(f_doc.get("start_time") or def_s)[:5]
                ee = str(f_doc.get("end_time") or def_e)[:5]
                if not uid or (es == "00:00" and ee == "00:00"):
                    continue
                hrs = _shift_hours_len(es, ee)
                if hrs > 0:
                    day_emp_records[fd][uid] = (norm_s, es, ee, hrs)

        # 3) Jeśli istnieje nieopublikowany DRAFT z tego samego miesiąca (np. wygenerowano 01-14 bez publikacji,
        #    a teraz generujemy 15-31), zachowaj tamte niepokrywające się dni wyłącznie wtedy, gdy te dni nie były jeszcze opublikowane!
        if start_date.year == end_date.year and start_date.month == end_date.month:
            existing_drafts = await self.db.schedule_drafts.find({"franchise_code": self.franchise_code}).sort("created_at", 1).to_list(length=None)
            for dr in existing_drafts:
                dr_sched = dr.get("schedule", {})
                if not isinstance(dr_sched, dict):
                    continue
                kept_for_draft: Dict[str, Any] = {}
                for d_key, day_val in dr_sched.items():
                    d_obj = self._parse_date_safe(d_key)
                    if not d_obj or (start_date <= d_obj <= end_date):
                        continue
                    if d_obj.year == start_date.year and d_obj.month == start_date.month:
                        # Jeśli dany dzień jest już opublikowany w db.schedules, opublikowany grafik ma pierwszeństwo
                        if d_obj not in self.scheduled_dates_outside:
                            kept_for_draft[d_key] = day_val
                if kept_for_draft:
                    self.preserved_draft_schedule_days.update(kept_for_draft)
                    _extract_nested_schedule_doc(kept_for_draft, mark_scheduled=True)

        for d_obj, emp_dict in sorted(day_emp_records.items(), key=lambda x: x[0]):
            for uid, (s_type_norm, es, ee, hrs) in emp_dict.items():
                self.outside_emp_shifts[uid].append((d_obj, s_type_norm, es, ee, hrs))

    def _parse_time(self, t_str: str) -> time:
        if isinstance(t_str, time): return t_str
        try: return datetime.strptime(t_str, "%H:%M").time()
        except ValueError:
            try: return datetime.strptime(t_str, "%H:%M:%S").time()
            except ValueError: return time(0, 0)

    def _get_shift_datetime_range(self, date_obj: date, shift_name: str) -> Tuple[datetime, datetime]:
        start_str, end_str = resolve_shift_hours(date_obj, shift_name, self.store_settings, self.holidays_map)
        start_dt = datetime.combine(date_obj, self._parse_time(start_str))
        end_dt = datetime.combine(date_obj, self._parse_time(end_str))
        if end_dt <= start_dt: 
            end_dt += timedelta(days=1)
        return start_dt, end_dt

    def _map_to_domain(self, start_date: date, end_date: date):
        vacations_by_user = defaultdict(list)
        for v in self.db_vacations:
            d_start = self._parse_date_safe(v.get("start_date"))
            d_end = self._parse_date_safe(v.get("end_date")) or d_start
            if not d_start or not d_end: continue
            
            uid = str(v.get("user_id"))
            curr_v = d_start
            while curr_v <= d_end:
                if start_date <= curr_v <= end_date:
                    dt_start = datetime.combine(curr_v, time.min)
                    dt_end = datetime.combine(curr_v, time.max)
                    vacations_by_user[uid].append(TimeRange(dt_start, dt_end))
                curr_v += timedelta(days=1)

        avail_by_user = defaultdict(lambda: defaultdict(list))
        for a in self.db_availabilities:
            d = self._parse_date_safe(a.get("date"))
            if not d: continue
            uid = str(a.get("user_id"))
            avail_by_user[uid][d].append(a)

        prev_assigned_by_user = defaultdict(list)
        boundary_slots_by_user = defaultdict(list)
        b_win_before = start_date - timedelta(days=6)
        b_win_after = end_date + timedelta(days=6)
        for uid, out_list in self.outside_emp_shifts.items():
            for (d_obj, s_type_norm, es, ee, _) in out_list:
                if (b_win_before <= d_obj < start_date) or (end_date < d_obj <= b_win_after):
                    try:
                        s_dt = datetime.combine(d_obj, self._parse_time(es))
                        e_dt = datetime.combine(d_obj, self._parse_time(ee))
                        if e_dt <= s_dt:
                            e_dt += timedelta(days=1)
                        prev_assigned_by_user[uid].append(
                            ShiftDemand(
                                id=f"prev_{d_obj.isoformat()}_{s_type_norm}",
                                time_range=TimeRange(s_dt, e_dt),
                                required_employees=0,
                                shift_type=s_type_norm,
                            )
                        )
                        solver_b_type = "ZAMKNIECIE" if s_type_norm == "promo" else s_type_norm
                        boundary_slots_by_user[uid].append(
                            schemas.BoundaryShiftSlot(
                                date=d_obj,
                                shift_type=solver_b_type,
                                start_time=es,
                                end_time=ee,
                            )
                        )
                    except Exception:
                        pass

        for db_emp in self.db_employees:
            is_franchisee = str(db_emp.get("_id")) == str(self.franchisee.get("_id"))
            
            raw_contract = str(db_emp.get("contract_type", "UZ")).strip()
            is_uop = raw_contract.lower() in [
                "uop", "umowa o pracę", "umowa o prace", 
                models.ContractType.UOP.value.lower()
            ]
            
            if is_franchisee:
                raw_fh = self.store_settings.get("franchisee_monthly_hours")
                fte_or_target = float(raw_fh) if raw_fh is not None and raw_fh != '' else 0.0
                contract = "FRANCHISEE"
            elif is_uop:
                fte_or_target = float(db_emp.get("fte") or 1.0)
                contract = "UOP"
            else:
                fte_or_target = float(db_emp.get("monthly_hours_target") or 120)
                contract = "UZ"

            raw_prefs = db_emp.get("preferences", {}) or {}
            normalized_prefs = self._normalize_preferences(raw_prefs)

            emp = Employee(
                id=str(db_emp["_id"]),
                db_id=db_emp["_id"],
                first_name=db_emp.get("first_name", ""),
                last_name=db_emp.get("last_name", ""),
                contract_type=contract,
                fte_or_target=fte_or_target,
                is_uop=is_uop,
                is_franchisee=is_franchisee,
                store_roles=db_emp.get("store_roles", []),
                preferences=normalized_prefs
            )

            emp_id_str = str(db_emp["_id"])

            # 1. Unavailabilities z Urlopów (Bezwzględna ochrona)
            emp.unavailabilities.extend(vacations_by_user[emp_id_str])
            
            # 1a. Zmiany z dni sąsiednich spoza generowanego okresu (dla 11h/35h/5 dni ciągłości KP)
            emp.assigned_shifts.extend(prev_assigned_by_user[emp_id_str])
            emp.boundary_shifts.extend(boundary_slots_by_user[emp_id_str])
            
            # 2. Unavailabilities i Requesty z Dyspozycyjności
            for d, avail_list in avail_by_user[emp_id_str].items():
                for a in avail_list:
                    p_type = str(a.get("period_type", "")).lower().strip()
                    start_t = a.get("start_time")
                    end_t = a.get("end_time")
                    
                    # 1. Wyraźne zgłoszenie WOLNEGO / NIEDOSTĘPNOŚCI
                    if p_type in ["wolne", "urlop", "niedostępny", "unavailable", "day_off", "w", "off", "l4", "remove"]:
                        dt_start = datetime.combine(d, time.min)
                        dt_end = datetime.combine(d, time.max)
                        if start_t and end_t:
                            dt_start = datetime.combine(d, self._parse_time(start_t))
                            dt_end = datetime.combine(d, self._parse_time(end_t))
                            if dt_end <= dt_start: dt_end += timedelta(days=1)
                        emp.unavailabilities.append(TimeRange(dt_start, dt_end))
                    else:
                        # 2. Zgłoszenie dyspozycji na konkretną zmianę
                        mapped = None
                        if p_type in ["rano", "morning", "r", "ranki", schemas.ShiftType.MORNING.value]: 
                            mapped = schemas.ShiftType.MORNING.value
                        elif p_type in ["środek", "middle", "m", "pośrednia", "zmiana środkowa", schemas.ShiftType.MIDDLE.value]: 
                            mapped = schemas.ShiftType.MIDDLE.value
                        elif p_type in ["wieczór", "zamknięcie", "closing", "z", "zamknięcia", "zetki", schemas.ShiftType.CLOSING.value]: 
                            mapped = schemas.ShiftType.CLOSING.value
                        elif "|" in p_type or "\n" in p_type:
                            if "mid" in p_type or "middle" in p_type: mapped = schemas.ShiftType.MIDDLE.value
                            elif "morn" in p_type or "r" in p_type: mapped = schemas.ShiftType.MORNING.value
                            elif "clos" in p_type or "z" in p_type: mapped = schemas.ShiftType.CLOSING.value
                        
                        if mapped:
                            emp.requested_shifts[d] = mapped
                            # Sprawdź, czy pracownik/ajent podał konkretne własne godziny (np. 12:00 - 20:00)
                            custom_s_str, custom_e_str = None, None
                            if start_t and end_t:
                                custom_s_str = start_t.strftime("%H:%M") if isinstance(start_t, time) else str(start_t)[:5]
                                custom_e_str = end_t.strftime("%H:%M") if isinstance(end_t, time) else str(end_t)[:5]
                            elif "\n" in p_type:
                                try:
                                    t_part = p_type.split("|")[0].strip()
                                    s_p, e_p = t_part.split("\n", 1)
                                    custom_s_str = s_p.strip()[:5]
                                    custom_e_str = e_p.strip()[:5]
                                except Exception:
                                    pass

                            if custom_s_str and custom_e_str and custom_s_str != "00:00":
                                start_str, end_str = custom_s_str, custom_e_str
                                emp.requested_shift_hours[d] = (start_str, end_str)
                            # Uwaga: Zgłoszenie preferowanej zmiany (R, M, Z) zapisujemy w emp.requested_shifts[d].
                            # NIE dodajemy sztucznych blokad TimeRange do emp.unavailabilities na resztę dnia,
                            # ponieważ w niedziele (10:00-15:00) blokowało to zmianę RANEK (06:00-14:30),
                            # a przy kolizji dwóch osób zgłaszających R zostawiało pustą zmianę ZAMKNIECIE!

            self.employees.append(emp)

        # 3. Zapotrzebowanie pracodawcy (Shift Demand)
        curr = start_date
        while curr <= end_date:
            date_str = curr.strftime("%Y-%m-%d")
            holiday_info = self.holidays_map.get(date_str, {})
            if holiday_info.get("is_closed"):
                curr += timedelta(days=1)
                continue

            is_promo_change_day = (curr - PROMO_REFERENCE_DATE).days % 14 == 0
            closing_needs = self.store_settings.get("employees_per_closing_shift", 1)
            promo_needs = int(self.store_settings.get("employees_on_promo_change", 2)) if is_promo_change_day else 0
            
            is_sunday = curr.weekday() == 6
            opening_hours = self.store_settings.get("opening_hours", {})
            if hasattr(opening_hours, "dict"): opening_hours = opening_hours.dict(by_alias=True)
            is_commercial_sun = opening_hours.get("is_commercial_sunday", False) and curr in STATUTORY_COMMERCIAL_SUNDAYS
            
            middle_count = int(self.store_settings.get("employees_per_middle_shift", 0))
            if is_sunday and not is_commercial_sun:
                # W niedziele niehandlowe nie tworzymy międzyzmiany chyba że jest jawnie wymagana
                middle_count = max(0, middle_count)
            
            needs = {
                schemas.ShiftType.MORNING.value: max(1, int(self.store_settings.get("employees_per_morning_shift", 1))),
                schemas.ShiftType.MIDDLE.value: max(0, middle_count),
                schemas.ShiftType.CLOSING.value: max(1, int(closing_needs)),
                schemas.ShiftType.PROMO.value: max(0, promo_needs)
            }

            for shift_name, count in needs.items():
                if count > 0:
                    st, et = self._get_shift_datetime_range(curr, shift_name)
                    self.demands.append(ShiftDemand(
                        id=f"{date_str}_{shift_name}",
                        time_range=TimeRange(st, et),
                        required_employees=count,
                        shift_type=shift_name
                    ))

            curr += timedelta(days=1)

    def _normalize_shift_name(self, name: str) -> Optional[str]:
        """Normalizuje nazwę zmiany z różnych formatów do wartości enum ShiftType."""
        if not name or not isinstance(name, str):
            return None
        n = name.lower().strip()
        if n in ["morning", "rano", "ranek", "poranna", "ranki", "zmiana poranna", "r", "prefer_ranek"]:
            return schemas.ShiftType.MORNING.value
        if n in ["middle", "mid", "środek", "srodek", "środki", "srodki", "pośrednia", "posrednia", "zmiana środkowa", "zmiana srodkowa", "międzyzmiana", "miedzyzmiana", "m", "prefer_srodek"]:
            return schemas.ShiftType.MIDDLE.value
        if n in ["closing", "wieczór", "wieczor", "zamykająca", "zamykajaca", "zamknięcia", "zamkniecia", "zamknięcie", "zamkniecie", "zetki", "zetka", "zmiana zamykająca", "zmiana zamykajaca", "popołudnie", "popoludnie", "z", "prefer_zamkniecie"]:
            return schemas.ShiftType.CLOSING.value
        # Spróbuj dopasować bezpośrednio do wartości enuma
        for st in schemas.ShiftType:
            if st.value == n:
                return st.value
        return None

    def _normalize_preferences(self, raw_prefs: Any) -> dict:
        """Normalizuje surowe preferencje z bazy danych do spójnego formatu."""
        if isinstance(raw_prefs, str):
            import json
            try:
                raw_prefs = json.loads(raw_prefs)
            except Exception:
                raw_prefs = {}
        if not isinstance(raw_prefs, dict):
            raw_prefs = {}

        normalized = dict(raw_prefs)

        # Normalizacja preferred_shifts (obsługa snake_case, camelCase oraz pojedynczego stringa)
        raw_shifts = (
            raw_prefs.get("preferred_shifts")
            or raw_prefs.get("preferredShifts")
            or raw_prefs.get("preferred_shift")
            or raw_prefs.get("shift_preference")
            or []
        )
        if isinstance(raw_shifts, str):
            raw_shifts = [raw_shifts]
        if isinstance(raw_shifts, list):
            norm_shifts = []
            for s in raw_shifts:
                mapped = self._normalize_shift_name(str(s))
                if mapped and mapped not in norm_shifts:
                    norm_shifts.append(mapped)
            normalized["preferred_shifts"] = norm_shifts
        else:
            normalized["preferred_shifts"] = []

        # Normalizacja day_preference
        raw_day = raw_prefs.get("day_preference") or raw_prefs.get("preferred_days")
        if isinstance(raw_day, list):
            raw_day = raw_day[0] if raw_day else None
        if raw_day and isinstance(raw_day, str):
            d = raw_day.lower().strip()
            if d in ["pn-pt", "weekdays", "dni robocze"]:
                normalized["day_preference"] = schemas.DayPreference.WEEKDAYS.value
            elif d in ["sb-nd", "weekends", "weekendy"]:
                normalized["day_preference"] = schemas.DayPreference.WEEKENDS.value
            elif d in ["cały tydzień", "whole week", "wszystkie dni"]:
                normalized["day_preference"] = schemas.DayPreference.WHOLE_WEEK.value

        return normalized

    def _count_consecutive_days(self, emp: Employee, shift_date: date) -> int:
        """Liczy ile kolejnych dni pracy (wliczając shift_date) miałby pracownik."""
        worked_dates = set(a.time_range.start.date() for a in emp.assigned_shifts)
        worked_dates.add(shift_date)
        
        consecutive = 1
        # Sprawdź wstecz
        d = shift_date - timedelta(days=1)
        while d in worked_dates:
            consecutive += 1
            d -= timedelta(days=1)
        # Sprawdź do przodu (na wypadek wypełnionych przyszłych slotów)
        d = shift_date + timedelta(days=1)
        while d in worked_dates:
            consecutive += 1
            d += timedelta(days=1)
        
        return consecutive

    def _check_weekly_rest(self, emp: Employee, shift: ShiftDemand) -> bool:
        """
        Art. 133 KP: Pracownik ma prawo do co najmniej 35h nieprzerwanego
        odpoczynku w każdym tygodniu (7-dniowym oknie).
        Sprawdza czy dodanie tej zmiany nie naruszy tego wymogu.
        """
        shift_date = shift.time_range.start.date()
        
        # Zbierz wszystkie zmiany w oknie 7 dni wokół nowej zmiany
        window_start = shift_date - timedelta(days=6)
        window_end = shift_date + timedelta(days=6)
        
        relevant_shifts = [a for a in emp.assigned_shifts 
                          if window_start <= a.time_range.start.date() <= window_end]
        relevant_shifts.append(shift)  # Dodaj proponowaną zmianę
        relevant_shifts.sort(key=lambda s: s.time_range.start)
        
        # Dla każdego 7-dniowego okna, sprawdź czy jest przerwa >= 35h
        for week_start_offset in range(-6, 1):
            week_start = shift_date + timedelta(days=week_start_offset)
            week_end = week_start + timedelta(days=6)
            
            week_shifts = sorted(
                [s for s in relevant_shifts if week_start <= s.time_range.start.date() <= week_end],
                key=lambda s: s.time_range.start
            )
            
            if len(week_shifts) <= 1:
                continue  # Wystarczająco dużo odpoczynku
            
            # Sprawdź najdłuższą przerwę między zmianami w tym tygodniu
            max_gap_hours = 0.0
            
            # Przerwa przed pierwszą zmianą w tygodniu
            week_start_dt = datetime.combine(week_start, time.min)
            first_gap = (week_shifts[0].time_range.start - week_start_dt).total_seconds() / 3600.0
            max_gap_hours = max(max_gap_hours, first_gap)
            
            # Przerwy między zmianami
            for i in range(len(week_shifts) - 1):
                gap = (week_shifts[i+1].time_range.start - week_shifts[i].time_range.end).total_seconds() / 3600.0
                max_gap_hours = max(max_gap_hours, gap)
            
            # Przerwa po ostatniej zmianie w tygodniu
            week_end_dt = datetime.combine(week_end + timedelta(days=1), time.min)
            last_gap = (week_end_dt - week_shifts[-1].time_range.end).total_seconds() / 3600.0
            max_gap_hours = max(max_gap_hours, last_gap)
            
            if max_gap_hours < 35.0:
                return False  # Brak wystarczającego odpoczynku tygodniowego
        
        return True

    def _check_non_hour_constraints(self, emp: Employee, shift: ShiftDemand) -> bool:
        """Sprawdza wszystkie twarde reguły Kodeksu Pracy poza limitem godzin."""
        for unav in emp.unavailabilities:
            if unav.overlaps(shift.time_range):
                return False
                
        for assigned in emp.assigned_shifts:
            if assigned.time_range.overlaps(shift.time_range):
                return False
            # Max 1 zmiana dziennie (Art. 129/132 KP)
            if assigned.time_range.start.date() == shift.time_range.start.date():
                return False

        # Art. 132 KP: Przerwa dobowa min. 11h
        for assigned in emp.assigned_shifts:
            if assigned.time_range.end <= shift.time_range.start:
                gap = (shift.time_range.start - assigned.time_range.end).total_seconds() / 3600.0
                if gap < 11.0: return False
            elif shift.time_range.end <= assigned.time_range.start:
                gap = (assigned.time_range.start - shift.time_range.end).total_seconds() / 3600.0
                if gap < 11.0: return False

        # Art. 147 KP: Maksymalna liczba kolejnych dni pracy
        shift_date = shift.time_range.start.date()
        consecutive = self._count_consecutive_days(emp, shift_date)
        if emp.is_uop:
            if consecutive > 5:  # UOP: max 5 kolejnych dni (Art. 147 KP)
                return False
        else:
            if consecutive > 6:  # UZ/Franczyzobiorca: max 6 kolejnych dni
                return False

        # Art. 133 KP: 35h nieprzerwanego odpoczynku tygodniowego (tylko UOP)
        if emp.is_uop:
            if not self._check_weekly_rest(emp, shift):
                return False

        return True

    def _check_hard_constraints(self, emp: Employee, shift: ShiftDemand) -> bool:
        if not self._check_non_hour_constraints(emp, shift):
            return False

        # Limity godzin: UOP = 100% (Art. 130 KP) + opcjonalne nadgodziny, Franczyzobiorca = +10%, UZ = próg %
        max_hours = self._get_max_hours(emp)
        if max_hours <= 0 and shift.time_range.hours > 0:
            return False
        if round(emp.worked_hours + shift.time_range.hours, 2) > round(max_hours, 2):
            return False

        return True

    def _get_max_hours(self, emp: Employee) -> float:
        """Zwraca maksymalny dopuszczalny wymiar godzin dla pracownika na podstawie ustawień nadgodzin (%)."""
        if emp.max_hours_override is not None:
            return round(max(0.0, float(emp.max_hours_override)), 2)
        if emp.target_hours <= 0:
            return 0.0
        if emp.is_uop:
            uop_pct = float(self.store_settings.get("uop_overtime_percent") or 0)
            if uop_pct > 0:
                return round(emp.target_hours * (1.0 + uop_pct / 100.0), 2)
            # Gdy 0% nadgodzin UoP, dopuszczamy Próg 1 do +1 zmiany (+8.5h), aby pracownik zawsze wyrobił >= 100% etatu
            return round(emp.target_hours + 8.5, 2)
        if emp.is_franchisee:
            return round(emp.target_hours * 1.1, 2)
        uz_pct_raw = self.store_settings.get("uz_overtime_percent")
        if uz_pct_raw is None:
            uz_pct = 0.0
        else:
            uz_pct = max(0.0, float(uz_pct_raw))
        return round(emp.target_hours * (1.0 + uz_pct / 100.0), 2)

    def _is_day_closed(self, d_obj: date) -> bool:
        return bool(self.holidays_map.get(d_obj.isoformat(), {}).get("is_closed"))

    def _compute_period_targets_and_caps(
        self,
        start_date: date,
        end_date: date,
        pl_holidays: Any,
        all_leave_dates_by_user: Dict[str, Set[date]],
    ) -> None:
        """
        Wylicza docelowe i maksymalne godziny dla każdego pracownika w zadanym okresie [start_date, end_date]:
        - Dla pełnego miesiąca: 100% normy miesięcznej (identycznie jak dotychczas).
        - Dla pierwszego etapu miesiąca (np. 01-14, gdy 15-31 nie ma jeszcze grafiku): proporcjonalny ułamek normy.
        - Dla kolejnego etapu miesiąca (np. 15-31, gdy 01-14 ma już grafik): dokładna pozostała reszta godzin do końca miesiąca
          (norma_miesiąca - godziny_już_zaplanowane_w_01_14 - urlopy).
        - Obsługuje również okresy przechodzące przez granicę dwóch miesięcy (np. grafik tygodniowy 29.12 - 04.01).
        """
        months_in_period: List[Tuple[int, int]] = []
        cur_m = (start_date.year, start_date.month)
        end_m = (end_date.year, end_date.month)
        while cur_m <= end_m:
            months_in_period.append(cur_m)
            if cur_m[1] == 12:
                cur_m = (cur_m[0] + 1, 1)
            else:
                cur_m = (cur_m[0], cur_m[1] + 1)

        uop_pct = max(0.0, float(self.store_settings.get("uop_overtime_percent") or 0))
        uz_pct_raw = self.store_settings.get("uz_overtime_percent")
        uz_pct = max(0.0, float(uz_pct_raw)) if uz_pct_raw is not None else 0.0

        for emp in self.employees:
            emp_all_leaves = all_leave_dates_by_user.get(emp.id, set())

            # Specjalny przypadek franczyzobiorcy bez stałego limitu godzin, który podał konkretne dni dyspozycji
            if emp.is_franchisee and emp.fte_or_target <= 0:
                if len(emp.requested_shifts) > 0:
                    emp.target_hours = round(float(len(emp.requested_shifts)) * 8.5, 2)
                    emp.max_hours_override = round(emp.target_hours * 1.1, 2)
                else:
                    emp.target_hours = 0.0
                    emp.max_hours_override = 0.0
                continue

            total_target = 0.0
            total_max = 0.0

            for (y, m) in months_in_period:
                m_first = date(y, m, 1)
                _, m_num_days = calendar.monthrange(y, m)
                m_last = date(y, m, m_num_days)
                all_m_days = [m_first + timedelta(days=i) for i in range(m_num_days)]

                in_period = {d for d in all_m_days if start_date <= d <= end_date}
                sched_other = {
                    d for d in all_m_days if d not in in_period and d in self.scheduled_dates_outside
                }
                unsched_other = {
                    d for d in all_m_days if d not in in_period and d not in self.scheduled_dates_outside
                }

                already_worked_h = sum(
                    hrs
                    for (d_obj, _, _, _, hrs) in self.outside_emp_shifts.get(emp.id, [])
                    if d_obj in sched_other
                )

                avail_in_period = sum(
                    1 for d in in_period if not self._is_day_closed(d) and d not in emp_all_leaves
                )
                avail_in_unsched = sum(
                    1 for d in unsched_other if not self._is_day_closed(d) and d not in emp_all_leaves
                )

                if len(unsched_other) == 0:
                    frac = 1.0 if avail_in_period > 0 else 0.0
                elif avail_in_period + avail_in_unsched > 0:
                    frac = avail_in_period / float(avail_in_period + avail_in_unsched)
                else:
                    frac = 0.0

                if emp.is_uop:
                    m_nominal = calculate_uop_hours(y, m, emp.fte_or_target)
                    m_weekday_leaves = {
                        d
                        for d in emp_all_leaves
                        if m_first <= d <= m_last and d.weekday() < 5 and d not in pl_holidays
                    }
                    m_leave_h = len(m_weekday_leaves) * 8.0 * emp.fte_or_target
                    net_m_target = max(0.0, m_nominal - m_leave_h)
                    net_m_max = (
                        net_m_target * (1.0 + uop_pct / 100.0)
                        if uop_pct > 0
                        else (net_m_target + 8.5 if net_m_target > 0 else 0.0)
                    )
                    rem_target = max(0.0, net_m_target - already_worked_h)
                    rem_max = max(0.0, net_m_max - already_worked_h)
                    t_share = rem_target * frac
                    if len(unsched_other) == 0:
                        max_share = max(t_share, rem_max)
                    else:
                        max_share = min(rem_max, max(rem_max * frac, t_share + 8.5)) if t_share > 0 else 0.0
                elif emp.is_franchisee:
                    m_target = emp.fte_or_target
                    m_max = m_target * 1.1
                    rem_target = max(0.0, m_target - already_worked_h)
                    rem_max = max(0.0, m_max - already_worked_h)
                    t_share = rem_target * frac
                    max_share = (
                        max(t_share, rem_max)
                        if len(unsched_other) == 0
                        else (min(rem_max, max(rem_max * frac, t_share + 8.5)) if t_share > 0 else 0.0)
                    )
                else:
                    m_target = emp.fte_or_target
                    m_max = m_target * (1.0 + uz_pct / 100.0)
                    rem_target = max(0.0, m_target - already_worked_h)
                    rem_max = max(0.0, m_max - already_worked_h)
                    t_share = rem_target * frac
                    if len(unsched_other) == 0:
                        max_share = max(t_share, rem_max)
                    else:
                        extra_buf = 8.5 if uz_pct > 0 else 4.5
                        max_share = min(rem_max, max(rem_max * frac, t_share + extra_buf)) if t_share > 0 else 0.0

                total_target += t_share
                total_max += max_share

            emp.target_hours = round(total_target, 2)
            emp.max_hours_override = round(total_max, 2)

    def _assign(self, emp: Employee, shift: ShiftDemand):
        emp.assigned_shifts.append(shift)
        emp.worked_hours += shift.time_range.hours
        shift.required_employees -= 1

    def _calculate_soft_score(self, emp: Employee, shift: ShiftDemand) -> float:
        score = 0.0
        shift_date = shift.time_range.start.date()
        
        # 1. Requested shift na konkretny dzień (najwyższy priorytet)
        if emp.requested_shifts.get(shift_date) == shift.shift_type:
            score += 200.0

        # 2. Preferencje typu zmiany (KLUCZOWE, w tym preferencje ajenta np. na środek)
        prefs = emp.preferences.get("preferred_shifts", [])
        if prefs:
            if shift.shift_type in prefs:
                score += 60.0   # BONUS za preferowaną zmianę (np. środek/middle)
            else:
                score -= 30.0   # KARA za nie-preferowaną zmianę

        # 3. Preferencje dni tygodnia
        day_pref = emp.preferences.get("day_preference")
        is_weekend = shift.time_range.start.weekday() >= 5
        if day_pref == schemas.DayPreference.WEEKDAYS.value:
            if not is_weekend:
                score += 10.0
            else:
                score -= 5.0
        elif day_pref == schemas.DayPreference.WEEKENDS.value:
            if is_weekend:
                score += 10.0
            else:
                score -= 5.0

        # 4. Kara za klasteryzację — rozkład zmian równomiernie w miesiącu
        worked_dates = set(a.time_range.start.date() for a in emp.assigned_shifts)
        
        # 4a. Progresywna kara za kolejne dni pracy z rzędu
        consecutive_before = 0
        d = shift_date - timedelta(days=1)
        while d in worked_dates:
            consecutive_before += 1
            d -= timedelta(days=1)
        score -= consecutive_before * (consecutive_before + 1) * 2.5

        # 4b. Kara za brak dnia wolnego w ostatnich 7 dniach
        recent_work_days = sum(1 for i in range(1, 7) if (shift_date - timedelta(days=i)) in worked_dates)
        if recent_work_days >= 5:
            score -= 40.0
        elif recent_work_days >= 4:
            score -= 15.0

        # 5. Punktacja za przypisane role (Kasa, Sklep)
        roles = emp.store_roles or []
        has_kasa = 'kasa' in roles
        has_sklep = 'sklep' in roles

        if has_kasa and has_sklep:
            if shift.shift_type in [schemas.ShiftType.MORNING.value, schemas.ShiftType.CLOSING.value]:
                score += 37.5
            elif shift.shift_type == schemas.ShiftType.MIDDLE.value:
                score += 12.5
        elif has_kasa:
            if shift.shift_type in [schemas.ShiftType.MORNING.value, schemas.ShiftType.CLOSING.value]:
                score += 50.0
        elif has_sklep:
            if shift.shift_type in [schemas.ShiftType.MORNING.value, schemas.ShiftType.CLOSING.value]:
                score -= 50.0
            elif shift.shift_type == schemas.ShiftType.MIDDLE.value:
                score += 50.0

        # 6. Preferuj nieprzekraczanie bazowego celu godzinowego (bufor nadgodzin tylko w razie potrzeby)
        if not emp.is_franchisee and emp.target_hours > 0:
            projected_ratio = (emp.worked_hours + shift.time_range.hours) / emp.target_hours
            if projected_ratio > 1.0:
                score -= 200.0 + (projected_ratio - 1.0) * 100.0

        # 7. Równomierne obciążenie zespołu (Load Balancing) — priorytet dla osób z niższym % realizacji normy
        if emp.target_hours > 0:
            burn_rate = emp.worked_hours / emp.target_hours
            score += (1.0 - burn_rate) * 150.0

        # 8. Priorytet UOP do osiągnięcia 100% normy etatu przed umowami zlecenie
        if emp.is_uop and emp.target_hours > 0 and emp.worked_hours < emp.target_hours:
            score += 120.0

        return score

    async def generate(self, start_date: date, end_date: date):
        await self._gather_data(start_date, end_date)
        self._map_to_domain(start_date, end_date)

        # Wyliczenie Puli (Art. 130 KP) z uwzględnieniem godzin urlopu / L4 oraz już zaplanowanych części miesiąca
        full_uop_hours = calculate_uop_hours(start_date.year, start_date.month, 1.0)
        pl_holidays = holidays.Poland(years=list({start_date.year, end_date.year}))
        leave_dates_by_user = defaultdict(set)
        all_leave_dates_by_user = defaultdict(set)
        for v in self.db_vacations:
            d_s = self._parse_date_safe(v.get("start_date"))
            d_e = self._parse_date_safe(v.get("end_date")) or d_s
            if not d_s or not d_e:
                continue
            uid = str(v.get("user_id"))
            cur_all = d_s
            while cur_all <= d_e:
                all_leave_dates_by_user[uid].add(cur_all)
                if start_date <= cur_all <= end_date and cur_all.weekday() < 5 and cur_all not in pl_holidays:
                    leave_dates_by_user[uid].add(cur_all)
                cur_all += timedelta(days=1)

        self._compute_period_targets_and_caps(start_date, end_date, pl_holidays, all_leave_dates_by_user)

        # Filtruj pracowników/ajenta z 0 godzin docelowych i maksymalnych — nie biorą udziału w grafiku
        zero_hour_employees = [
            e for e in self.employees if e.target_hours <= 0 and self._get_max_hours(e) <= 0
        ]
        for e in zero_hour_employees:
            self.logs.append(f"[INFO] Pracownik/Ajent {e.first_name} {e.last_name} pominięty — docelowe godziny = 0.")
        self.employees = [
            e for e in self.employees if e.target_hours > 0 or self._get_max_hours(e) > 0
        ]

        # KROK 1: Deterministyczny silnik optymalizacyjny Google OR-Tools (CP-SAT)
        cp_sat_succeeded = self._run_ortools_cp_sat(start_date, end_date, leave_dates_by_user, full_uop_hours)

        if not cp_sat_succeeded:
            # Fallback do klasycznego przydziału slotowego tylko jeśli CP-SAT zgłosił twardy brak rozwiązania
            slots = []
            for demand in self.demands:
                for _ in range(demand.required_employees):
                    slots.append(ShiftDemand(
                        id=demand.id,
                        time_range=demand.time_range,
                        required_employees=1,
                        shift_type=demand.shift_type
                    ))

            critical_types = [schemas.ShiftType.MORNING.value, schemas.ShiftType.CLOSING.value]
            critical_slots = sorted([s for s in slots if s.shift_type in critical_types], key=lambda x: x.time_range.start)
            non_critical_slots = sorted([s for s in slots if s.shift_type not in critical_types], key=lambda x: x.time_range.start)
            slots = critical_slots + non_critical_slots

            # KROK 2: Pre-assign (Requested Shifts z dyspozycji)
            for shift in slots:
                if shift.required_employees <= 0: continue

                shift_date = shift.time_range.start.date()
                candidates = [
                    e for e in self.employees 
                    if e.requested_shifts.get(shift_date) == shift.shift_type 
                    and self._check_hard_constraints(e, shift)
                ]
                if candidates:
                    valid_candidates = []
                    for e in candidates:
                        burn_rate = e.worked_hours / e.target_hours if e.target_hours > 0 else 1.0
                        valid_candidates.append((e, burn_rate))

                    if valid_candidates:
                        valid_candidates.sort(key=lambda x: x[1])
                        chosen = valid_candidates[0][0]
                        self._assign(chosen, shift)

            # KROK 3: Główny Przydział Zmian
            for shift in slots:
                if shift.required_employees <= 0: continue

                candidates = [
                    e for e in self.employees
                    if self._check_hard_constraints(e, shift)
                ]

                if candidates:
                    scored_candidates = []
                    for e in candidates:
                        burn_rate = e.worked_hours / e.target_hours if e.target_hours > 0 else 1.0
                        score = self._calculate_soft_score(e, shift)
                        scored_candidates.append((e, score, burn_rate))

                    scored_candidates.sort(key=lambda x: x[1], reverse=True)
                    top_score = scored_candidates[0][1]
                    top_candidates = [item for item in scored_candidates if item[1] == top_score]

                    top_candidates.sort(key=lambda x: x[2])
                    min_burn_rate = top_candidates[0][2]
                    best_candidates = [item for item in top_candidates if item[2] == min_burn_rate]

                    chosen = random.choice(best_candidates)[0]
                    if chosen: self._assign(chosen, shift)

            # KROK 5: Fallback & Alerty
            for shift in slots:
                if shift.required_employees > 0:
                    fallback_candidates = []
                    for e in self.employees:
                        can_work = True
                        for unav in e.unavailabilities:
                            if unav.overlaps(shift.time_range): can_work = False
                        for assigned in e.assigned_shifts:
                            if assigned.time_range.overlaps(shift.time_range): can_work = False
                            if assigned.time_range.start.date() == shift.time_range.start.date(): can_work = False
                            if assigned.time_range.end <= shift.time_range.start:
                                if (shift.time_range.start - assigned.time_range.end).total_seconds() / 3600.0 < 11.0: can_work = False
                            elif shift.time_range.end <= assigned.time_range.start:
                                if (assigned.time_range.start - shift.time_range.end).total_seconds() / 3600.0 < 11.0: can_work = False

                        if can_work:
                            shift_date = shift.time_range.start.date()
                            consecutive = self._count_consecutive_days(e, shift_date)
                            max_consecutive = 6 if e.is_uop else 7
                            if consecutive > max_consecutive:
                                can_work = False

                        if can_work and e.target_hours <= 0:
                            can_work = False

                        if can_work and not e.is_uop and not e.is_franchisee:
                            if round(e.worked_hours + shift.time_range.hours, 2) > round(self._get_max_hours(e), 2):
                                can_work = False

                        if can_work:
                            fallback_candidates.append(e)

                    within_limit = [
                        e for e in fallback_candidates
                        if round(e.worked_hours + shift.time_range.hours, 2) <= round(self._get_max_hours(e), 2)
                    ]
                    pool_to_choose = within_limit
                    # Dla kluczowych zmian (RANEK i ZAMKNIECIE), jeśli wszyscy przekroczyli już limit godzin,
                    # wybierz dostępnego pracownika z najmniejszym obciążeniem, aby NIGDY nie zostawić pustej zmiany!
                    if not pool_to_choose and shift.shift_type in critical_types and fallback_candidates:
                        pool_to_choose = fallback_candidates

                    if pool_to_choose:
                        pool_to_choose.sort(
                            key=lambda e: (
                                0 if e.worked_hours < e.target_hours else 1,
                                e.worked_hours / e.target_hours if e.target_hours > 0 else float("inf"),
                                e.worked_hours,
                            )
                        )
                        chosen = pool_to_choose[0]
                        self._assign(chosen, shift)
                        self.logs.append(f"[KRYTYCZNE - WYMUSZONO] Awaryjnie przypisano pracownika {chosen.first_name} {chosen.last_name} do zmiany '{shift.shift_type}' ({shift.time_range.start.date()}).")
                    else:
                        date_str = shift.time_range.start.strftime("%Y-%m-%d")
                        self.logs.append(f"[KRYTYCZNE - FATAL] Nie można obsadzić zmiany '{shift.shift_type}' w dniu {date_str} – brak dostępnego personelu (wszyscy na urlopie lub dniu wolnym).")

            # KROK 6: Wyrównanie godzin UOP
            self._rebalance_uop_hours(start_date, end_date)

        # Mapowanie z powrotem do docelowego formatu JSON
        final_schedule_for_json = {}
        curr = start_date
        while curr <= end_date:
            date_str = curr.isoformat()
            final_schedule_for_json[date_str] = {}
            
            holiday_info = self.holidays_map.get(date_str, {})
            if holiday_info.get("is_closed"):
                final_schedule_for_json[date_str] = {"is_closed": True}
                curr += timedelta(days=1)
                continue
            
            for shift_type in [schemas.ShiftType.MORNING.value, schemas.ShiftType.MIDDLE.value, schemas.ShiftType.CLOSING.value, schemas.ShiftType.PROMO.value]:
                emp_list = []
                assigned_time_range = None
                for emp in self.employees:
                    for assigned in emp.assigned_shifts:
                        if assigned.time_range.start.date() == curr and assigned.shift_type == shift_type:
                            assigned_time_range = assigned.time_range
                            emp_list.append({
                                "id": emp.id,
                                "first_name": emp.first_name,
                                "last_name": emp.last_name,
                                "start_time": assigned.time_range.start.strftime("%H:%M"),
                                "end_time": assigned.time_range.end.strftime("%H:%M"),
                            })
                
                if emp_list:
                    if assigned_time_range is not None:
                        start_str = assigned_time_range.start.strftime("%H:%M")
                        end_str = assigned_time_range.end.strftime("%H:%M")
                    else:
                        start_str, end_str = resolve_shift_hours(curr, shift_type, self.store_settings, self.holidays_map)
                    final_schedule_for_json[date_str][shift_type] = {
                        "start_time": start_str,
                        "end_time": end_str,
                        "employees": emp_list
                    }

            vacation_employees = []
            for v in self.db_vacations:
                d_start = self._parse_date_safe(v.get("start_date"))
                d_end = self._parse_date_safe(v.get("end_date")) or d_start
                if d_start and d_end and d_start <= curr <= d_end:
                    uid = str(v.get("user_id"))
                    emp_data = next((e for e in self.db_employees if str(e["_id"]) == uid), None)
                    if emp_data and not any(ve["id"] == uid for ve in vacation_employees):
                        vacation_employees.append({
                            "id": uid,
                            "first_name": emp_data.get("first_name", ""),
                            "last_name": emp_data.get("last_name", "")
                        })
            
            if vacation_employees:
                final_schedule_for_json[date_str]["vacations"] = {
                    "employees": vacation_employees,
                    "is_vacation": True
                }

            curr += timedelta(days=1)

        merged_draft_schedule = dict(self.preserved_draft_schedule_days)
        merged_draft_schedule.update(final_schedule_for_json)
        sorted_draft_schedule = dict(sorted(merged_draft_schedule.items(), key=lambda kv: kv[0]))

        all_draft_dates = [self._parse_date_safe(k) for k in sorted_draft_schedule.keys()]
        valid_draft_dates = [d for d in all_draft_dates if d is not None]
        draft_start_date = min(valid_draft_dates) if valid_draft_dates else start_date
        draft_end_date = max(valid_draft_dates) if valid_draft_dates else end_date

        await self.db.schedule_drafts.delete_many({"franchise_code": self.franchise_code})
        draft_document = {
            "franchise_code": self.franchise_code,
            "start_date": datetime.combine(draft_start_date, time.min),
            "end_date": datetime.combine(draft_end_date, time.min),
            "schedule": sorted_draft_schedule,
            "conflicts": self.logs,
            "status": "DRAFT",
            "created_at": datetime.utcnow()
        }
        result = await self.db.schedule_drafts.insert_one(draft_document)
        logger.info(f"Zapisano nowy grafik roboczy z architekturą CP-SAT / Dataclass dla {self.franchise_code} z ID: {result.inserted_id}")

    def _run_ortools_cp_sat(
        self,
        start_date: date,
        end_date: date,
        leave_dates_by_user: Dict[str, Set[date]],
        full_uop_hours: float,
    ) -> bool:
        """
        Buduje obiekt ScheduleGenerationRequest z danych domeny MongoDB i uruchamia
        deterministyczny silnik optymalizacyjny Google OR-Tools (CP-SAT).
        Zwraca True, jeśli solver wygenerował rozwiązanie (OPTIMAL, FEASIBLE lub RELAXED).
        """
        try:
            closed_dates: List[date] = []
            daily_shift_hours: Dict[str, Dict[str, Tuple[str, str]]] = {}
            daily_min_staff: Dict[str, Dict[str, int]] = {}
            closing_base_staff = max(1, int(self.store_settings.get("employees_per_closing_shift", 1)))
            promo_staff_cfg = int(self.store_settings.get("employees_on_promo_change", 2) or 2)
            curr = start_date
            while curr <= end_date:
                d_str = curr.strftime("%Y-%m-%d")
                if self.holidays_map.get(d_str, {}).get("is_closed"):
                    closed_dates.append(curr)
                else:
                    r_s, r_e = resolve_shift_hours(curr, "morning", self.store_settings, self.holidays_map)
                    m_s, m_e = resolve_shift_hours(curr, "middle", self.store_settings, self.holidays_map)
                    z_s, z_e = resolve_shift_hours(curr, "closing", self.store_settings, self.holidays_map)
                    daily_shift_hours[d_str] = {
                        schemas.SolverShiftType.RANEK.value: (r_s, r_e),
                        schemas.SolverShiftType.SRODEK.value: (m_s, m_e),
                        schemas.SolverShiftType.ZAMKNIECIE.value: (z_s, z_e),
                    }
                    # W dni zmiany promocji (co 14 dni) zwiększamy wymaganą obsadę zmiany ZAMKNIECIE (np. 14:30-23:00 x 2)
                    is_promo_change_day = (curr - PROMO_REFERENCE_DATE).days % 14 == 0
                    if is_promo_change_day and promo_staff_cfg > closing_base_staff:
                        daily_min_staff[d_str] = {
                            schemas.SolverShiftType.ZAMKNIECIE.value: promo_staff_cfg
                        }
                curr += timedelta(days=1)

            shift_hours_cfg = self.store_settings.get("shift_hours", {})
            m_cfg = shift_hours_cfg.get("morning", {})
            mid_cfg = shift_hours_cfg.get("middle", {})
            c_cfg = shift_hours_cfg.get("closing", {})

            def _fmt_t(val: Any, default_str: str) -> str:
                if not val:
                    return default_str
                if isinstance(val, time):
                    return val.strftime("%H:%M")
                return str(val)[:5]

            deliveries: List[schemas.DeliverySlot] = []
            for d_entry in self.store_settings.get("deliveries", []) or []:
                if isinstance(d_entry, dict):
                    dow = d_entry.get("day_of_week")
                    d_dates = d_entry.get("dates") or []
                    d_time = d_entry.get("delivery_time")
                    d_type = d_entry.get("delivery_type")
                    if dow is not None:
                        deliveries.append(
                            schemas.DeliverySlot(
                                day_of_week=int(dow),
                                delivery_time=d_time,
                                delivery_type=d_type,
                                required_middle_staff=max(1, int(self.store_settings.get("employees_per_middle_shift", 1))),
                            )
                        )
                    for d_iso in d_dates:
                        try:
                            deliveries.append(
                                schemas.DeliverySlot(
                                    date=date.fromisoformat(str(d_iso)[:10]),
                                    delivery_time=d_time,
                                    delivery_type=d_type,
                                    required_middle_staff=max(1, int(self.store_settings.get("employees_per_middle_shift", 1))),
                                )
                            )
                        except Exception:
                            pass

            # Jeśli w sklepie zdefiniowano konkretny harmonogram dostaw, zmiana SRODEK jest wymagana w dni dostaw,
            # a w pozostałe dni jej min_staff wynosi 0 (chyba że pula godzin pracowników przekracza zapotrzebowanie R+Z+dostawy)
            raw_mid_min = max(0, int(self.store_settings.get("employees_per_middle_shift", 0)))
            base_mid_min = 0 if deliveries else raw_mid_min

            shifts = [
                schemas.ShiftConfig(
                    shift_type=schemas.SolverShiftType.RANEK,
                    start_time=_fmt_t(m_cfg.get("start_time"), "06:00"),
                    end_time=_fmt_t(m_cfg.get("end_time"), "14:30"),
                    min_staff=max(1, int(self.store_settings.get("employees_per_morning_shift", 1))),
                ),
                schemas.ShiftConfig(
                    shift_type=schemas.SolverShiftType.SRODEK,
                    start_time=_fmt_t(mid_cfg.get("start_time"), "12:00"),
                    end_time=_fmt_t(mid_cfg.get("end_time"), "20:00"),
                    min_staff=base_mid_min,
                ),
                schemas.ShiftConfig(
                    shift_type=schemas.SolverShiftType.ZAMKNIECIE,
                    start_time=_fmt_t(c_cfg.get("start_time"), "14:30"),
                    end_time=_fmt_t(c_cfg.get("end_time"), "23:00"),
                    min_staff=max(1, int(self.store_settings.get("employees_per_closing_shift", 1))),
                ),
            ]

            req_shift_map = {
                schemas.ShiftType.MORNING.value: schemas.SolverShiftType.RANEK,
                schemas.ShiftType.MIDDLE.value: schemas.SolverShiftType.SRODEK,
                schemas.ShiftType.CLOSING.value: schemas.SolverShiftType.ZAMKNIECIE,
            }

            solver_employees: List[schemas.EmployeeInput] = []
            for emp in self.employees:
                c_type = schemas.SolverContractType.UOP if emp.is_uop else schemas.SolverContractType.UZ
                pref_list = emp.preferences.get("preferred_shifts", []) or []

                emp_req_shifts: Dict[str, schemas.SolverShiftType] = {}
                for r_date, r_shift_str in (emp.requested_shifts or {}).items():
                    mapped_s = req_shift_map.get(r_shift_str)
                    if mapped_s is not None:
                        emp_req_shifts[r_date.isoformat()] = mapped_s

                mapped_pref_shifts: List[schemas.SolverShiftType] = []
                for p_str in pref_list:
                    ms = req_shift_map.get(p_str)
                    if ms is not None and ms not in mapped_pref_shifts:
                        mapped_pref_shifts.append(ms)

                # Jeśli pracownik nie zapisał globalnych preferencji w profilu, ale w kalendarzu dyspozycji
                # zgłaszał wyłącznie jedną zmianę (np. same ZAMKNIECIE lub same RANEK), wywnioskuj tę preferencję!
                if not mapped_pref_shifts and emp_req_shifts:
                    unique_req_types = set(emp_req_shifts.values())
                    if len(unique_req_types) == 1:
                        mapped_pref_shifts = [next(iter(unique_req_types))]

                pref_enum = schemas.ShiftPreference.NO_PREFERENCE
                if len(mapped_pref_shifts) == 1:
                    only_p = mapped_pref_shifts[0]
                    if only_p == schemas.SolverShiftType.RANEK:
                        pref_enum = schemas.ShiftPreference.PREFER_RANEK
                    elif only_p == schemas.SolverShiftType.SRODEK:
                        pref_enum = schemas.ShiftPreference.PREFER_SRODEK
                    elif only_p == schemas.SolverShiftType.ZAMKNIECIE:
                        pref_enum = schemas.ShiftPreference.PREFER_ZAMKNIECIE
                elif len(mapped_pref_shifts) == 2:
                    # Ostatnio dodana preferencja jako główna, a pełna lista 2 zmian trafia do preferred_shifts
                    last_p = mapped_pref_shifts[-1]
                    if last_p == schemas.SolverShiftType.RANEK:
                        pref_enum = schemas.ShiftPreference.PREFER_RANEK
                    elif last_p == schemas.SolverShiftType.SRODEK:
                        pref_enum = schemas.ShiftPreference.PREFER_SRODEK
                    elif last_p == schemas.SolverShiftType.ZAMKNIECIE:
                        pref_enum = schemas.ShiftPreference.PREFER_ZAMKNIECIE

                emp_leaves = sorted(leave_dates_by_user.get(emp.id, set()))
                emp_unav: List[schemas.UnavailabilitySlot] = []
                for tr in emp.unavailabilities:
                    u_date = tr.start.date()
                    if u_date in emp_leaves:
                        continue
                    if tr.start.time() == time.min and tr.end.time() >= time(23, 59):
                        emp_unav.append(schemas.UnavailabilitySlot(date=u_date))
                    else:
                        emp_unav.append(
                            schemas.UnavailabilitySlot(
                                date=u_date,
                                start_time=tr.start.strftime("%H:%M"),
                                end_time=tr.end.strftime("%H:%M"),
                            )
                        )

                solver_employees.append(
                    schemas.EmployeeInput(
                        id=emp.id,
                        first_name=emp.first_name,
                        last_name=emp.last_name,
                        contract_type=c_type,
                        fte=emp.fte_or_target if emp.is_uop else None,
                        target_hours=emp.target_hours,
                        min_hours=0.0 if not emp.is_uop else None,
                        max_hours=self._get_max_hours(emp),
                        role_permissions=emp.store_roles or "KASA_I_SKLEP",
                        leaves=emp_leaves,
                        unavailability=emp_unav,
                        boundary_shifts=emp.boundary_shifts,
                        preferences=pref_enum,
                        preferred_shifts=mapped_pref_shifts,
                        requested_shifts=emp_req_shifts,
                    )
                )

            req = schemas.ScheduleGenerationRequest(
                start_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
                closed_dates=closed_dates,
                shifts=shifts,
                deliveries=deliveries,
                employees=solver_employees,
                nominal_monthly_hours=full_uop_hours,
                daily_shift_hours=daily_shift_hours,
                daily_min_staff=daily_min_staff,
                strict_audit=False,
            )

            engine = ScheduleOptimizerEngine(req)
            res = engine.generate()

            for c_msg in res.conflicts:
                self.logs.append(f"[KONFLIKT CP-SAT] {c_msg}")
            for w_msg in res.warnings:
                self.logs.append(f"[OSTRZEŻENIE CP-SAT] {w_msg}")

            if not res.is_feasible:
                return False

            shift_type_map = {
                schemas.SolverShiftType.RANEK: schemas.ShiftType.MORNING.value,
                schemas.SolverShiftType.SRODEK: schemas.ShiftType.MIDDLE.value,
                schemas.SolverShiftType.ZAMKNIECIE: schemas.ShiftType.CLOSING.value,
            }
            emp_by_id = {e.id: e for e in self.employees}
            for assign in res.assignments:
                emp_obj = emp_by_id.get(assign.employee_id)
                if not emp_obj:
                    continue
                mapped_type = shift_type_map[assign.shift_type]
                # Jeśli pracownik złożył na ten dzień własne godziny dyspozycji (np. 12:00-20:00), zachowaj je!
                if assign.date in emp_obj.requested_shift_hours:
                    req_s, req_e = emp_obj.requested_shift_hours[assign.date]
                    st_dt = datetime.combine(assign.date, self._parse_time(req_s))
                    et_dt = datetime.combine(assign.date, self._parse_time(req_e))
                else:
                    st_dt = datetime.combine(assign.date, self._parse_time(assign.start_time))
                    et_dt = datetime.combine(assign.date, self._parse_time(assign.end_time))
                if et_dt <= st_dt:
                    et_dt += timedelta(days=1)
                sd = ShiftDemand(
                    id=f"{assign.date.isoformat()}_{mapped_type}",
                    time_range=TimeRange(st_dt, et_dt),
                    required_employees=0,
                    shift_type=mapped_type,
                )
                emp_obj.assigned_shifts.append(sd)
                emp_obj.worked_hours += sd.time_range.hours

            logger.info(
                f"Silnik OR-Tools CP-SAT wygenerował grafik ze statusem {res.status} w {res.solve_time_seconds}s"
            )
            return True
        except Exception as e:
            logger.error(f"Błąd podczas wykonywania silnika CP-SAT: {e}", exc_info=True)
            return False

    def _check_rebalance_fallback_constraints(self, emp: Employee, shift: ShiftDemand) -> bool:
        """Sprawdza podstawowe bezpieczeństwo (urlopy, 1 zmiana/dzień, 11h odpoczynku, max 6 dni) przy wyrównywaniu po KROKU 5."""
        for unav in emp.unavailabilities:
            if unav.overlaps(shift.time_range):
                return False
        for assigned in emp.assigned_shifts:
            if assigned.time_range.overlaps(shift.time_range):
                return False
            if assigned.time_range.start.date() == shift.time_range.start.date():
                return False
            if assigned.time_range.end <= shift.time_range.start:
                if (shift.time_range.start - assigned.time_range.end).total_seconds() / 3600.0 < 11.0:
                    return False
            elif shift.time_range.end <= assigned.time_range.start:
                if (assigned.time_range.start - shift.time_range.end).total_seconds() / 3600.0 < 11.0:
                    return False
        if self._count_consecutive_days(emp, shift.time_range.start.date()) > 6:
            return False
        return True

    def _rebalance_uop_hours(self, start_date: date, end_date: date):
        """Przenosi zmiany od pracowników UZ (w nadgodzinach) lub UOP z nadmiarem do UOP poniżej celu."""
        uop_emps = [e for e in self.employees if e.is_uop and e.target_hours > 0]
        if not uop_emps:
            return

        # Faza A: Jeśli jakikolwiek UOP ma poniżej etatu, przejmij nadmiarowe zmiany od UZ (> target_hours)
        uz_emps = [e for e in self.employees if not e.is_uop and not e.is_franchisee and e.target_hours > 0]
        for _ in range(50):
            moved = False
            under_uops = sorted([e for e in uop_emps if e.worked_hours < e.target_hours], key=lambda e: e.worked_hours / e.target_hours)
            if not under_uops or not uz_emps:
                break
            uz_sorted = sorted(uz_emps, key=lambda e: e.worked_hours / e.target_hours, reverse=True)
            for strict_kp in (True, False):
                for under in under_uops:
                    under_cap = max(self._get_max_hours(under), under.target_hours + 8.5)
                    for uz_over in uz_sorted:
                        if uz_over.worked_hours <= uz_over.target_hours:
                            continue
                        for shift in list(uz_over.assigned_shifts):
                            if shift.id.startswith("prev_"):
                                continue
                            s_date = shift.time_range.start.date()
                            if not (start_date <= s_date <= end_date):
                                continue
                            s_hrs = shift.time_range.hours
                            if round(under.worked_hours + s_hrs, 2) > round(under_cap, 2):
                                continue
                            ok = self._check_non_hour_constraints(under, shift) if strict_kp else self._check_rebalance_fallback_constraints(under, shift)
                            if ok:
                                uz_over.assigned_shifts.remove(shift)
                                uz_over.worked_hours -= s_hrs
                                under.assigned_shifts.append(shift)
                                under.worked_hours += s_hrs
                                moved = True
                                break
                        if moved:
                            break
                    if moved:
                        break
                if moved:
                    break
            if not moved:
                break

        if len(uop_emps) < 2:
            return

        for _ in range(50):
            moved = False
            uop_emps.sort(key=lambda e: (0 if e.worked_hours < e.target_hours else 1, e.worked_hours / e.target_hours))
            under = uop_emps[0]
            over = uop_emps[-1]
            both_at_or_above_target = under.worked_hours >= under.target_hours and over.worked_hours >= over.target_hours
            if both_at_or_above_target and (over.worked_hours / over.target_hours) - (under.worked_hours / under.target_hours) <= 0.04:
                break

            for strict_kp in (True, False):
                if not strict_kp and not (over.worked_hours > over.target_hours and under.worked_hours < under.target_hours):
                    continue
                for shift in list(over.assigned_shifts):
                    if shift.id.startswith("prev_"):
                        continue
                    s_date = shift.time_range.start.date()
                    if not (start_date <= s_date <= end_date):
                        continue
                    s_hrs = shift.time_range.hours
                    under_cap = max(self._get_max_hours(under), under.target_hours + 5.0)
                    if round(under.worked_hours + s_hrs, 2) > round(under_cap, 2):
                        continue
                    if (over.worked_hours - s_hrs) < over.target_hours and under.worked_hours >= under.target_hours:
                        continue
                    if (over.worked_hours - s_hrs) / over.target_hours < (under.worked_hours + s_hrs) / under.target_hours - 0.01:
                        continue
                    ok = self._check_non_hour_constraints(under, shift) if strict_kp else self._check_rebalance_fallback_constraints(under, shift)
                    if ok:
                        over.assigned_shifts.remove(shift)
                        over.worked_hours -= s_hrs
                        under.assigned_shifts.append(shift)
                        under.worked_hours += s_hrs
                        moved = True
                        break
                if moved:
                    break

            if not moved:
                break

async def generate_schedule_for_period(db: motor.motor_asyncio.AsyncIOMotorDatabase, current_user: dict, year: int = None, month: int = None, start_date_str: str = None, end_date_str: str = None):
    franchise_code = current_user.get("franchise_code")
    if not franchise_code:
        raise ValueError("Użytkownik nie jest przypisany do żadnego sklepu.")

    if start_date_str and end_date_str:
        start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
        end_date = datetime.strptime(end_date_str, "%Y-%m-%d").date()
    else:
        start_date = date(year, month, 1)
        _, num_days = calendar.monthrange(year, month)
        end_date = date(year, month, num_days)

    generator = ScheduleGenerator(db, current_user)
    await generator.generate(start_date, end_date)
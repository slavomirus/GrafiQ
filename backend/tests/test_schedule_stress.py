# Plik: backend/tests/test_schedule_stress.py
"""
Testy obciążeniowe (Stress Tests) oraz skrajne przypadki brzegowe dla silnika
optymalizacyjnego Google OR-Tools CP-SAT (ScheduleOptimizerEngine).
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
import sys
import time
import pytest

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.schemas import (
    DeliverySlot,
    EmployeeInput,
    RolePermission,
    ScheduleGenerationRequest,
    ShiftConfig,
    ShiftPreference,
    SolverContractType,
    SolverShiftType,
    UnavailabilitySlot,
)
from app.services.schedule_solver import (
    ScheduleOptimizerEngine,
    time_str_to_minutes,
)


def _assert_universal_invariants(response, employees_by_id):
    """Sprawdza niezmienniki absolutne: max 1 zmiana/dzień, brak SKLEP na RANEK/ZAMKNIECIE, >=11h odpoczynku."""
    by_emp = {eid: [] for eid in employees_by_id}
    for a in response.assignments:
        emp = employees_by_id[a.employee_id]
        # 1. Zakaz RANEK/ZAMKNIECIE dla roli wyłącznie SKLEP
        if emp.role_permissions == RolePermission.SKLEP:
            assert a.shift_type == SolverShiftType.SRODEK, (
                f"Pracownik SKLEP {a.employee_id} dostał {a.shift_type} w {a.date}"
            )
        # 2. Zakaz przypisania w dniu urlopu
        assert a.date not in emp.leaves, (
            f"Pracownik {a.employee_id} przypisany w dniu urlopu {a.date}"
        )
        by_emp[a.employee_id].append(a)

    for eid, alist in by_emp.items():
        alist.sort(key=lambda x: x.date)
        dates = [x.date for x in alist]
        assert len(dates) == len(set(dates)), f"Pracownik {eid} ma >1 zmianę w tym samym dniu!"

        for i in range(len(alist) - 1):
            c_a, n_a = alist[i], alist[i + 1]
            if (n_a.date - c_a.date).days == 1:
                s_min = time_str_to_minutes(c_a.start_time)
                e_min = time_str_to_minutes(c_a.end_time)
                if e_min <= s_min:
                    e_min += 1440
                n_s_min = time_str_to_minutes(n_a.start_time)
                rest_min = (1440 + n_s_min) - e_min
                assert rest_min >= 11 * 60, (
                    f"Naruszenie 11h odpoczynku dla {eid}: {rest_min/60:.2f}h ({c_a.date} -> {n_a.date})"
                )


def test_stress_large_store_25_employees_31_days_heavy_conflicts_speed():
    """
    Test obciążeniowy: duży sklep (25 pracowników, 31 dni, min_staff=2 na R/Z,
    dni promocyjne Z=3, dostawy 5x/tyg, urlopy, blokady godzinowe i sprzeczne dyspozycje).
    Weryfikuje czas wykonania (< 15s) oraz spełnienie wszystkich niezmienników KP i ról.
    """
    shifts = [
        ShiftConfig(shift_type=SolverShiftType.RANEK, start_time="06:00", end_time="14:30", min_staff=2),
        ShiftConfig(shift_type=SolverShiftType.SRODEK, start_time="12:00", end_time="20:00", min_staff=0),
        ShiftConfig(shift_type=SolverShiftType.ZAMKNIECIE, start_time="14:30", end_time="23:00", min_staff=2),
    ]
    deliveries = [DeliverySlot(day_of_week=d, delivery_time="ranek", required_middle_staff=1) for d in (0, 1, 2, 4, 5)]
    daily_min_staff = {"2027-03-09": {"ZAMKNIECIE": 3}, "2027-03-23": {"ZAMKNIECIE": 3}}

    employees = []
    for i in range(25):
        is_uop = i < 15
        role = RolePermission.SKLEP if i in (20, 21, 22) else (RolePermission.KASA if i < 5 else RolePermission.KASA_I_SKLEP)
        pref = (
            ShiftPreference.PREFER_RANEK if i % 3 == 0
            else ShiftPreference.PREFER_ZAMKNIECIE if i % 3 == 1
            else ShiftPreference.NO_PREFERENCE
        )
        leaves = [date(2027, 3, 10 + (i % 10)), date(2027, 3, 11 + (i % 10))] if i % 4 == 0 else []
        unav = [
            UnavailabilitySlot(date=date(2027, 3, 1 + (i % 28)), start_time="06:00", end_time="14:30"),
            UnavailabilitySlot(date=date(2027, 3, 2 + (i % 27))),
        ]
        req_shifts = {f"2027-03-{5 + (i % 10):02d}": SolverShiftType.RANEK} if i % 2 == 0 else {}

        employees.append(
            EmployeeInput(
                id=f"emp_{i:02d}",
                first_name=f"Pracownik{i}",
                last_name="Testowy",
                contract_type=SolverContractType.UOP if is_uop else SolverContractType.UZ,
                fte=(1.0 if i < 10 else 0.75) if is_uop else None,
                target_hours=(176.0 if i < 10 else 132.0) if is_uop else float(80 + (i % 5) * 15),
                min_hours=0.0 if not is_uop else None,
                max_hours=(176.0 * 1.25 if i < 10 else 132.0 * 1.25) if is_uop else float(80 + (i % 5) * 15) * 1.2,
                role_permissions=role,
                leaves=leaves,
                unavailability=unav,
                preferences=pref,
                requested_shifts=req_shifts,
            )
        )

    req = ScheduleGenerationRequest(
        period="2027-03",
        shifts=shifts,
        deliveries=deliveries,
        daily_min_staff=daily_min_staff,
        employees=employees,
        nominal_monthly_hours=176.0,
        strict_audit=False,
        max_solve_time_seconds=10.0,
    )

    t0 = time.perf_counter()
    res = ScheduleOptimizerEngine(req).generate()
    elapsed = time.perf_counter() - t0

    assert res.is_feasible is True
    assert elapsed < 15.0, f"Solver dla 25 pracowników trwał zbyt długo: {elapsed:.2f}s"
    _assert_universal_invariants(res, {e.id: e for e in employees})

    for d_str, d_map in res.daily_schedule.items():
        assert len(d_map["RANEK"]) >= 2, f"Brak pełnej obsady RANEK w {d_str}"
        assert len(d_map["ZAMKNIECIE"]) >= 2, f"Brak pełnej obsady ZAMKNIECIE w {d_str}"


def test_stress_everyone_wants_morning_and_weekend_off():
    """
    Skrajny konflikt preferencji: 100% załogi chce wyłącznie RANEK i zgłasza wolne w weekendy.
    Solver musi mimo to obsadzić 100% zmian ZAMKNIECIE oraz weekendy bez błędu INFEASIBLE.
    """
    shifts = [
        ShiftConfig(shift_type=SolverShiftType.RANEK, start_time="06:00", end_time="14:30", min_staff=1),
        ShiftConfig(shift_type=SolverShiftType.SRODEK, start_time="12:00", end_time="20:00", min_staff=0),
        ShiftConfig(shift_type=SolverShiftType.ZAMKNIECIE, start_time="14:30", end_time="23:00", min_staff=1),
    ]
    # Pierwsze 2 osoby zgłaszają niedostępność w soboty, kolejne 2 w niedziele, a wszystkie chcą RANEK
    employees = []
    for i in range(5):
        unav = []
        for day_num in range(1, 32):
            d = date(2027, 1, day_num)
            if i < 2 and d.weekday() == 5:
                unav.append(UnavailabilitySlot(date=d))
            elif i in (2, 3) and d.weekday() == 6:
                unav.append(UnavailabilitySlot(date=d))
        employees.append(
            EmployeeInput(
                id=f"morn_only_{i}",
                first_name=f"Jan{i}",
                last_name="Poranny",
                contract_type=SolverContractType.UOP,
                fte=1.0,
                target_hours=152.0,
                role_permissions=RolePermission.KASA_I_SKLEP,
                preferences=ShiftPreference.PREFER_RANEK,
                preferred_shifts=[SolverShiftType.RANEK],
                unavailability=unav,
                requested_shifts={"2027-01-04": SolverShiftType.RANEK, "2027-01-05": SolverShiftType.RANEK},
            )
        )

    req = ScheduleGenerationRequest(
        period="2027-01",
        shifts=shifts,
        employees=employees,
        nominal_monthly_hours=152.0,
        strict_audit=False,
        max_solve_time_seconds=5.0,
    )
    res = ScheduleOptimizerEngine(req).generate()

    assert res.is_feasible is True
    _assert_universal_invariants(res, {e.id: e for e in employees})
    for d_str, d_map in res.daily_schedule.items():
        assert len(d_map["RANEK"]) == 1, f"Brak RANEK w {d_str}"
        assert len(d_map["ZAMKNIECIE"]) == 1, f"Brak ZAMKNIECIE w {d_str}"


def test_stress_simultaneous_l4_vacations_crisis_understaffing():
    """
    Kryzys kadrowy: 4 pracowników, z czego 2 jednocześnie wypada na 14-dniowe L4 w środku miesiąca.
    Przez 2 tygodnie zostają tylko 2 osoby na 3 zmiany (w tym dostawy).
    Weryfikuje, że solver nie łamie 11h odpoczynku, utrzymuje 100% RANEK i ZAMKNIECIE,
    a rezygnuje z opcjonalnych zmian SRODEK z czytelnym ostrzeżeniem.
    """
    shifts = [
        ShiftConfig(shift_type=SolverShiftType.RANEK, start_time="06:00", end_time="14:30", min_staff=1),
        ShiftConfig(shift_type=SolverShiftType.SRODEK, start_time="12:00", end_time="20:00", min_staff=0),
        ShiftConfig(shift_type=SolverShiftType.ZAMKNIECIE, start_time="14:30", end_time="23:00", min_staff=1),
    ]
    l4_days = [date(2027, 1, d) for d in range(8, 22)]
    deliveries = [DeliverySlot(day_of_week=dow, delivery_time="ranek", required_middle_staff=1) for dow in (0, 2, 4)]

    employees = [
        EmployeeInput(
            id="l4_1", first_name="Anna", last_name="L4",
            contract_type=SolverContractType.UOP, fte=1.0,
            leaves=l4_days, role_permissions=RolePermission.KASA_I_SKLEP,
        ),
        EmployeeInput(
            id="l4_2", first_name="Piotr", last_name="Urlop",
            contract_type=SolverContractType.UOP, fte=1.0,
            leaves=l4_days, role_permissions=RolePermission.KASA_I_SKLEP,
        ),
        EmployeeInput(
            id="hero_1", first_name="Kasia", last_name="Dyżurna",
            contract_type=SolverContractType.UOP, fte=1.0, target_hours=152.0,
            max_hours=190.0, role_permissions=RolePermission.KASA_I_SKLEP,
        ),
        EmployeeInput(
            id="hero_2", first_name="Marek", last_name="Zlecenie",
            contract_type=SolverContractType.UZ, min_hours=0.0, max_hours=200.0, target_hours=150.0,
            role_permissions=RolePermission.KASA_I_SKLEP,
        ),
    ]

    req = ScheduleGenerationRequest(
        period="2027-01",
        shifts=shifts,
        deliveries=deliveries,
        employees=employees,
        nominal_monthly_hours=152.0,
        strict_audit=False,
        max_solve_time_seconds=5.0,
    )
    res = ScheduleOptimizerEngine(req).generate()

    assert res.is_feasible is True
    _assert_universal_invariants(res, {e.id: e for e in employees})
    for d_str, d_map in res.daily_schedule.items():
        assert len(d_map["RANEK"]) >= 1, f"Kluczowa zmiana RANEK pusta w {d_str}"
        assert len(d_map["ZAMKNIECIE"]) >= 1, f"Kluczowa zmiana ZAMKNIECIE pusta w {d_str}"


def test_stress_all_sklep_no_kasa_conflict_audit_and_fallback():
    """
    Przypadek skrajny: wszyscy pracownicy mają wyłącznie rolę SKLEP (zero kasjerów).
    - strict_audit=True musi natychmiast zwrócić czytelny konflikt o braku uprawnień KASA.
    - strict_audit=False nie może wywalić wyjątku i nie może przypisać SKLEP na RANEK/ZAMKNIECIE.
    """
    shifts = [
        ShiftConfig(shift_type=SolverShiftType.RANEK, start_time="06:00", end_time="14:30", min_staff=1),
        ShiftConfig(shift_type=SolverShiftType.SRODEK, start_time="12:00", end_time="20:00", min_staff=0),
        ShiftConfig(shift_type=SolverShiftType.ZAMKNIECIE, start_time="14:30", end_time="23:00", min_staff=1),
    ]
    employees = [
        EmployeeInput(
            id=f"sklep_{i}", first_name=f"S{i}", last_name="Magazyn",
            contract_type=SolverContractType.UZ, min_hours=0.0, max_hours=120.0, target_hours=80.0,
            role_permissions=RolePermission.SKLEP,
        )
        for i in range(3)
    ]

    strict_req = ScheduleGenerationRequest(
        start_date="2027-01-04", end_date="2027-01-10",
        shifts=shifts, employees=employees, strict_audit=True,
    )
    strict_res = ScheduleOptimizerEngine(strict_req).generate()
    assert strict_res.is_feasible is False
    assert any("KASA" in c for c in strict_res.conflicts)

    relaxed_req = strict_req.model_copy(update={"strict_audit": False})
    relaxed_res = ScheduleOptimizerEngine(relaxed_req).generate()
    assert relaxed_res.is_feasible is True
    _assert_universal_invariants(relaxed_res, {e.id: e for e in employees})
    assert len(relaxed_res.warnings) > 0


def test_stress_overnight_closing_and_closed_holidays_11h_rest():
    """
    Przypadek brzegowy: zamknięcie po północy (16:00-00:30, przejście przez północ)
    + dni zamknięte (2027-01-01, 2027-01-06) + krótkie niedziele.
    Weryfikuje brak zmian w dni zamknięte, poprawną długość zmiany nocnej (8.5h) i 11h odpoczynku.
    """
    closed_dates = [date(2027, 1, 1), date(2027, 1, 6)]
    daily_shift_hours = {}
    for day_num in range(1, 15):
        d = date(2027, 1, day_num)
        if d.weekday() == 6:
            daily_shift_hours[d.isoformat()] = {
                "RANEK": ("09:00", "15:00"),
                "SRODEK": ("12:00", "18:00"),
                "ZAMKNIECIE": ("15:00", "21:00"),
            }
        else:
            daily_shift_hours[d.isoformat()] = {
                "RANEK": ("06:00", "14:30"),
                "SRODEK": ("12:00", "20:00"),
                "ZAMKNIECIE": ("16:00", "00:30"),  # Przejście przez północ!
            }

    employees = [
        EmployeeInput(
            id=f"emp_{i}", first_name=f"E{i}", last_name="Nocny",
            contract_type=SolverContractType.UOP, fte=1.0, target_hours=80.0,
            role_permissions=RolePermission.KASA_I_SKLEP,
        )
        for i in range(4)
    ]

    req = ScheduleGenerationRequest(
        start_date="2027-01-01",
        end_date="2027-01-14",
        closed_dates=closed_dates,
        shifts=[
            ShiftConfig(shift_type=SolverShiftType.RANEK, start_time="06:00", end_time="14:30", min_staff=1),
            ShiftConfig(shift_type=SolverContractType if False else SolverShiftType.SRODEK, start_time="12:00", end_time="20:00", min_staff=0),
            ShiftConfig(shift_type=SolverShiftType.ZAMKNIECIE, start_time="16:00", end_time="00:30", min_staff=1),
        ],
        daily_shift_hours=daily_shift_hours,
        employees=employees,
        strict_audit=False,
        max_solve_time_seconds=5.0,
    )
    res = ScheduleOptimizerEngine(req).generate()

    assert res.is_feasible is True
    _assert_universal_invariants(res, {e.id: e for e in employees})

    for cd in closed_dates:
        d_map = res.daily_schedule[cd.isoformat()]
        assert d_map["RANEK"] == [] and d_map["SRODEK"] == [] and d_map["ZAMKNIECIE"] == [], (
            f"W dzień zamknięty {cd} nie mogą zostać przypisane żadne zmiany!"
        )

    for a in res.assignments:
        if a.shift_type == SolverShiftType.ZAMKNIECIE and a.date.weekday() != 6:
            assert a.duration_hours == 8.5, f"Zmiana nocna 16:00-00:30 powinna trwać 8.5h, a nie {a.duration_hours}h"


def _build_store_request(store_idx: int, num_stores: int, emps_per_store: int = 6, max_time: float = 4.0):
    """Buduje niezależny wniosek grafiku dla i-tego sklepu jednego franczyzobiorcy z konfliktami i rotacją ajenta."""
    shifts = [
        ShiftConfig(shift_type=SolverShiftType.RANEK, start_time="06:00", end_time="14:30", min_staff=1),
        ShiftConfig(shift_type=SolverShiftType.SRODEK, start_time="12:00", end_time="20:00", min_staff=0),
        ShiftConfig(shift_type=SolverShiftType.ZAMKNIECIE, start_time="14:30", end_time="23:00", min_staff=1),
    ]
    deliveries = [
        DeliverySlot(day_of_week=(store_idx + d) % 7, delivery_time="ranek", required_middle_staff=1)
        for d in (0, 2, 4)
    ]
    daily_min_staff = {"2027-01-05": {"ZAMKNIECIE": 2}, "2027-01-19": {"ZAMKNIECIE": 2}}

    employees = []
    # 1. Franczyzobiorca dzielący swój czas między num_stores sklepów (unikalne dni per sklep, brak kolizji między sklepami)
    franchisee_unav = [
        UnavailabilitySlot(date=date(2027, 1, day_num))
        for day_num in range(1, 32)
        if (day_num - 1) % num_stores != store_idx
    ]
    employees.append(
        EmployeeInput(
            id=f"franchisee_s{store_idx}",
            first_name="Jan",
            last_name=f"Ajent_S{store_idx}",
            contract_type=SolverContractType.UZ,
            min_hours=0.0,
            max_hours=max(17.0, round(150.0 / num_stores, 1)),
            target_hours=max(17.0, round(130.0 / num_stores, 1)),
            role_permissions=RolePermission.KASA_I_SKLEP,
            unavailability=franchisee_unav,
        )
    )

    # 2. Załoga sklepu (UoP + UZ, role KASA/SKLEP/KASA_I_SKLEP, urlopy, blokady i preferencje)
    for e_i in range(emps_per_store):
        is_uop = e_i < (emps_per_store // 2 + 1)
        role = (
            RolePermission.SKLEP
            if e_i == emps_per_store - 1
            else (RolePermission.KASA if e_i == 0 else RolePermission.KASA_I_SKLEP)
        )
        pref = (
            ShiftPreference.PREFER_RANEK
            if e_i == 0
            else ShiftPreference.PREFER_ZAMKNIECIE
            if e_i == 1
            else ShiftPreference.NO_PREFERENCE
        )
        leaves = [date(2027, 1, 10 + e_i), date(2027, 1, 11 + e_i)] if e_i % 3 == 0 else []
        unav = [
            UnavailabilitySlot(date=date(2027, 1, 3 + ((store_idx + e_i) % 20)), start_time="06:00", end_time="14:30"),
            UnavailabilitySlot(date=date(2027, 1, 15 + ((store_idx + e_i) % 10))),
        ]
        employees.append(
            EmployeeInput(
                id=f"s{store_idx}_emp_{e_i}",
                first_name=f"S{store_idx}_P{e_i}",
                last_name="Sklepowy",
                contract_type=SolverContractType.UOP if is_uop else SolverContractType.UZ,
                fte=1.0 if is_uop else None,
                target_hours=152.0 if is_uop else float(80 + (e_i % 3) * 20),
                min_hours=0.0 if not is_uop else None,
                max_hours=(152.0 * 1.25) if is_uop else float(80 + (e_i % 3) * 20) * 1.5,
                role_permissions=role,
                leaves=leaves,
                unavailability=unav,
                preferences=pref,
            )
        )

    req = ScheduleGenerationRequest(
        period="2027-01",
        shifts=shifts,
        deliveries=deliveries,
        daily_min_staff=daily_min_staff,
        employees=employees,
        nominal_monthly_hours=152.0,
        strict_audit=False,
        max_solve_time_seconds=max_time,
    )
    return req, employees


@pytest.mark.parametrize("num_stores", [2, 3, 4, 5])
def test_stress_single_franchisee_multi_store_2_to_5_stores(num_stores: int):
    """
    Test multi-store dla jednego franczyzobiorcy zarządzającego 2, 3, 4 oraz 5 sklepami jednocześnie:
    - Równoległe generowanie grafików dla wszystkich sklepów (ThreadPoolExecutor),
    - Brak wycieków pracowników pomiędzy sklepami,
    - 100% obsady RANEK i ZAMKNIECIE oraz spełnienie wszystkich twardych niezmienników KP w każdym sklepie.
    """
    store_inputs = [_build_store_request(s_idx, num_stores, emps_per_store=6, max_time=4.0) for s_idx in range(num_stores)]

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=num_stores) as pool:
        results = list(pool.map(lambda item: ScheduleOptimizerEngine(item[0]).generate(), store_inputs))
    elapsed = time.perf_counter() - t0

    assert elapsed < 20.0, f"Równoległe generowanie {num_stores} sklepów trwało zbyt długo: {elapsed:.2f}s"

    for s_idx, ((_, emps), res) in enumerate(zip(store_inputs, results)):
        assert res.is_feasible is True, f"Sklep {s_idx} (z {num_stores}) zwrócił INFEASIBLE!"
        emp_map = {e.id: e for e in emps}
        _assert_universal_invariants(res, emp_map)

        # Weryfikacja izolacji sklepów (brak wycieku ID z innego sklepu)
        for a in res.assignments:
            assert a.employee_id in emp_map, f"Wyciek pracownika {a.employee_id} do sklepu {s_idx}!"

        for d_str, d_map in res.daily_schedule.items():
            assert len(d_map["RANEK"]) >= 1, f"Sklep {s_idx}, dzień {d_str}: brak RANEK"
            assert len(d_map["ZAMKNIECIE"]) >= 1, f"Sklep {s_idx}, dzień {d_str}: brak ZAMKNIECIE"


def test_stress_5_stores_heavy_concurrent_load_50_employees_total():
    """
    Ciężki test obciążeniowy: 5 sklepów jednego franczyzobiorcy po 10 pracowników każdy
    (łącznie 50 pracowników + 5 slotów ajenta, 155 dni-sklepów, dostawy i dni promocyjne)
    generowanych równolegle w jednym momencie.
    """
    store_inputs = [_build_store_request(s_idx, 5, emps_per_store=10, max_time=5.0) for s_idx in range(5)]

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda item: ScheduleOptimizerEngine(item[0]).generate(), store_inputs))
    elapsed = time.perf_counter() - t0

    assert elapsed < 25.0, f"Obciążeniowe generowanie 5×10 pracowników trwało zbyt długo: {elapsed:.2f}s"
    for s_idx, ((_, emps), res) in enumerate(zip(store_inputs, results)):
        assert res.is_feasible is True, f"Sklep {s_idx} nie wygenerował grafiku pod obciążeniem!"
        _assert_universal_invariants(res, {e.id: e for e in emps})



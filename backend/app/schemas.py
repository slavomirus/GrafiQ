# Plik: backend/app/schemas.py

from pydantic import BaseModel, EmailStr, SecretStr, Field, field_validator, model_validator, field_serializer, ConfigDict
from enum import Enum
from datetime import date, time, datetime, timedelta
from typing import Optional, List, Dict, Any, Union, Tuple
from bson import ObjectId

# ====================================================================
# Helper do poprawnej obsługi ObjectId z MongoDB w Pydantic
# ====================================================================
from pydantic_core import core_schema

class PyObjectId(ObjectId):
    @classmethod
    def __get_pydantic_core_schema__(cls, source_type, handler):
        return core_schema.json_or_python_schema(
            json_schema=core_schema.str_schema(),
            python_schema=core_schema.union_schema([
                core_schema.is_instance_schema(ObjectId),
                core_schema.no_info_after_validator_function(
                    cls.validate,
                    core_schema.str_schema(),
                ),
            ]),
            serialization=core_schema.to_string_ser_schema(),
        )

    @classmethod
    def validate(cls, v):
        if not ObjectId.is_valid(v):
            raise ValueError("Invalid objectid")
        return ObjectId(v)


# ====================================================================
# Enumy
# ====================================================================
class UserRole(str, Enum):
    FRANCHISEE = "franchisee"
    EMPLOYEE = "employee"
    ADMIN = "admin"


class UserStatus(str, Enum):
    PENDING = "pending"
    ACTIVE = "active"
    SUSPENDED = "suspended"
    NEEDS_PASSWORD_CHANGE = "needs_password_change"


class ContractType(str, Enum):
    UOP = "umowa o pracę"
    UZ = "umowa zlecenie"
    UOD = "umowa o dzieło"
    B2B = "kontrakt B2B"


class PeriodType(str, Enum):
    WEEKLY = "weekly"
    MONTHLY = "monthly"


class VacationStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"

class ShiftType(str, Enum):
    MORNING = "morning"
    MIDDLE = "middle"
    CLOSING = "closing"
    PROMO = "promo"

class DayPreference(str, Enum):
    WEEKDAYS = "pn-pt"
    WEEKENDS = "sb-nd"
    WHOLE_WEEK = "cały tydzień"

class WorkScope(str, Enum):
    SINGLE_STORE = "jeden sklep"
    MULTIPLE_STORES = "więcej sklepów"

class HolidayWorkPreference(str, Enum):
    CAN_WORK = "mogę"
    CANNOT_WORK = "nie mogę"

class Platform(str, Enum):
    ANDROID = "android"
    IOS = "ios"

# ====================================================================
# Wspólna konfiguracja dla modeli MongoDB
# ====================================================================
class MongoConfig:
    from_attributes = True
    populate_by_name = True
    arbitrary_types_allowed = True
    json_encoders = {ObjectId: str}

# ====================================================================
# Schematy Zgód (EULA/RODO)
# ====================================================================
class AgreementInfo(BaseModel):
    acceptedAt: Optional[datetime] = None
    version: Optional[str] = None

class Agreements(BaseModel):
    eula: Optional[AgreementInfo] = None
    rodo: Optional[AgreementInfo] = None
    ipAddress: Optional[str] = None

class AcceptAgreementsRequest(BaseModel):
    eula_version: Optional[str] = None
    rodo_version: Optional[str] = None

# ====================================================================
# Schematy Sklepów
# ====================================================================
class StoreBase(BaseModel):
    franchise_code: str
    province: str
    city: str
    postal_code: str
    street: str
    building_number: str

class StoreCreate(StoreBase):
    pass

class Store(StoreBase):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")
    owner_id: PyObjectId

    class Config(MongoConfig):
        pass

# ====================================================================
# Schematy Ustawień Grafiku
# ====================================================================
class ShiftHours(BaseModel):
    start_time: time
    end_time: time

class OpeningHoursDay(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    start_time: time = Field(alias="from")
    end_time: time = Field(alias="to")

    @model_validator(mode="before")
    @classmethod
    def resolve_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            st = data.get("start_time")
            fr = data.get("from")
            # Jeśli start_time został podany/zaktualizowany, priorytetyzujemy go nad starym 'from'
            if st is not None and (fr is None or str(st).strip() != str(fr).strip()):
                data["from"] = st
            elif fr is not None:
                data["start_time"] = fr

            et = data.get("end_time")
            to_val = data.get("to")
            # Jeśli end_time został podany/zaktualizowany, priorytetyzujemy go nad starym 'to'
            if et is not None and (to_val is None or str(et).strip() != str(to_val).strip()):
                data["to"] = et
            elif to_val is not None:
                data["end_time"] = to_val
        return data

class OpeningHoursHoliday(BaseModel):
    open_time: time = Field(alias="open")
    close_time: time = Field(alias="close")

    class Config:
        populate_by_name = True

class StoreOpeningHours(BaseModel):
    weekday: OpeningHoursDay
    sunday: OpeningHoursDay
    is_commercial_sunday: Optional[bool] = False
    holiday: Dict[str, OpeningHoursHoliday] = {}

class DeliveryType(str, Enum):
    COLD = "chłodnia-mroźnia"
    DRY = "palety-suche"

class DeliveryTime(str, Enum):
    MORNING = "ranek"
    EVENING = "wieczór"

class DeliverySchedule(BaseModel):
    day_of_week: Optional[int] = Field(default=None, ge=0, le=6, description="0=Poniedziałek, 6=Niedziela (opcjonalnie, wsteczna kompatybilność)")
    dates: Optional[List[str]] = Field(default_factory=list, description="Tablica dat dostaw w formacie YYYY-MM-DD")
    delivery_time: DeliveryTime
    delivery_type: DeliveryType

class StoreSettingsBase(BaseModel):
    franchise_code: str
    employees_per_morning_shift: int = Field(default=1, ge=1, le=5)
    employees_per_middle_shift: int = Field(default=1, ge=0, le=5)
    employees_per_closing_shift: int = Field(default=1, ge=1, le=5)
    employees_on_promo_change: int = Field(default=2, ge=2, le=5)
    allow_overtime: bool = True
    uop_overtime_percent: int = Field(default=0, ge=0, le=100, description="Dozwolone nadgodziny dla UOP (%) - np. 0, 25, 50, 60")
    uz_overtime_percent: int = Field(default=50, ge=0, le=100, description="Dozwolone nadgodziny dla UZL (%) - np. 0, 25, 50, 60")
    allow_inter_store_work: bool = False
    require_swap_approval: bool = True

    franchisee_monthly_hours: Optional[int] = Field(default=None, ge=0, description="Liczba godzin pracy franczyzobiorcy w miesiącu (opcjonalna)")

    shift_hours: Dict[str, ShiftHours] = Field(
        default={
            "morning": {"start_time": "06:00", "end_time": "14:30"},
            "middle": {"start_time": "12:00", "end_time": "20:00"},
            "closing": {"start_time": "14:30", "end_time": "23:00"},
            "promo": {"start_time": "14:30", "end_time": "23:00"}
        }
    )

    opening_hours: StoreOpeningHours = Field(
        default_factory=lambda: StoreOpeningHours(
            weekday=OpeningHoursDay(start_time="06:00", end_time="23:00"),
            sunday=OpeningHoursDay(start_time="10:00", end_time="20:00")
        )
    )

    # Dzień miesiąca (1-31), do którego pracownicy muszą złożyć wniosek urlopowy
    vacation_deadline_day: int = Field(default=20, ge=1, le=31, description="Dzień miesiąca - termin składania wniosków urlopowych")
    
    # Dzień miesiąca (1-31) - termin przyjmowania dyspozycji na następny miesiąc
    availability_deadline_day: int = Field(default=20, ge=1, le=31, description="Dzień miesiąca - termin przyjmowania dyspozycji")

    schedule_type: str = Field(default="monthly", description="Typ grafiku: monthly lub weekly")
    weekly_availability_deadline_day: int = Field(default=3, ge=1, le=7, description="Dzień tygodnia (1=Pon, 7=Niedz) - termin przyjmowania dyspozycji tygodniowych")

    deliveries: List[DeliverySchedule] = Field(default_factory=list)

class StoreSettingsCreate(StoreSettingsBase):
    pass

class StoreSettings(StoreSettingsBase):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")

    class Config(MongoConfig):
        pass

class SpecialOpeningHoursBase(BaseModel):
    franchise_code: str
    date: date
    open_time: Optional[time] = None
    close_time: Optional[time] = None
    is_closed: bool = False

class SpecialOpeningHoursCreate(SpecialOpeningHoursBase):
    pass

class SpecialOpeningHours(SpecialOpeningHoursBase):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")

    class Config(MongoConfig):
        pass

# ====================================================================
# Schematy Użytkowników
# ====================================================================
class UserPreferences(BaseModel):
    # Mapowanie pól na nazwy oczekiwane przez frontend
    work_scope: WorkScope = Field(default=WorkScope.SINGLE_STORE, alias="multiple_stores")
    preferred_shifts: List[ShiftType] = []
    day_preference: DayPreference = Field(default=DayPreference.WEEKDAYS, alias="preferred_days")
    holiday_preference: HolidayWorkPreference = Field(default=HolidayWorkPreference.CANNOT_WORK, alias="holidays")

    class Config:
        populate_by_name = True

    # --- VALIDATORS (INPUT) ---

    @field_validator('day_preference', mode='before')
    @classmethod
    def validate_day_preference(cls, v):
        # Obsługa listy stringów (frontend) -> pojedynczy Enum (backend)
        if isinstance(v, list):
            if not v: return DayPreference.WEEKDAYS
            v = v[0] # Bierzemy pierwszy element

        if not v or not isinstance(v, str):
            return DayPreference.WEEKDAYS

        v_lower = v.lower()
        if v_lower in ["pn-pt", "weekdays", "dni robocze"]:
            return DayPreference.WEEKDAYS
        if v_lower in ["sb-nd", "weekends", "weekendy"]:
            return DayPreference.WEEKENDS
        if v_lower in ["cały tydzień", "whole week", "wszystkie dni"]:
            return DayPreference.WHOLE_WEEK

        for e in DayPreference:
            if e.value == v_lower: return e
        return DayPreference.WEEKDAYS

    @field_validator('holiday_preference', mode='before')
    @classmethod
    def validate_holiday_preference(cls, v):
        # Obsługa boolean (frontend) -> Enum (backend)
        if isinstance(v, bool):
            return HolidayWorkPreference.CAN_WORK if v else HolidayWorkPreference.CANNOT_WORK

        if not v or not isinstance(v, str):
            return HolidayWorkPreference.CANNOT_WORK

        v_lower = v.lower()
        if v_lower in ["mogę", "can_work", "can work", "tak", "yes", "true"]:
            return HolidayWorkPreference.CAN_WORK
        if v_lower in ["nie mogę", "cannot_work", "cannot work", "nie", "no", "false"]:
            return HolidayWorkPreference.CANNOT_WORK

        for e in HolidayWorkPreference:
            if e.value == v_lower: return e
        return HolidayWorkPreference.CANNOT_WORK

    @field_validator('work_scope', mode='before')
    @classmethod
    def validate_work_scope(cls, v):
        # Obsługa boolean (frontend) -> Enum (backend)
        if isinstance(v, bool):
            return WorkScope.MULTIPLE_STORES if v else WorkScope.SINGLE_STORE

        if not v or not isinstance(v, str):
            return WorkScope.SINGLE_STORE

        v_lower = v.lower()
        if v_lower in ["jeden sklep", "single_store", "single store", "jeden"]:
            return WorkScope.SINGLE_STORE
        if v_lower in ["więcej sklepów", "multiple_stores", "multiple stores", "więcej", "wiele"]:
            return WorkScope.MULTIPLE_STORES

        for e in WorkScope:
            if e.value == v_lower: return e
        return WorkScope.SINGLE_STORE

    @field_validator('preferred_shifts', mode='before')
    @classmethod
    def validate_preferred_shifts(cls, v):
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list):
            return []

        mapped_list = []
        for item in v:
            if isinstance(item, str):
                item_lower = item.strip().lower()
                if item_lower in ["rano", "ranek", "poranna", "morning", "zmiana poranna", "ranki", "r", "prefer_ranek"]:
                    mapped_list.append(ShiftType.MORNING)
                elif item_lower in ["środek", "srodek", "środki", "srodki", "pośrednia", "posrednia", "middle", "mid", "zmiana środkowa", "zmiana srodkowa", "międzyzmiana", "miedzyzmiana", "m", "prefer_srodek"]:
                    mapped_list.append(ShiftType.MIDDLE)
                elif item_lower in ["wieczór", "wieczor", "zamykająca", "zamykajaca", "closing", "zmiana zamykająca", "zmiana zamykajaca", "zamknięcie", "zamkniecie", "zetki", "zetka", "zamknięcia", "zamkniecia", "popołudnie", "popoludnie", "z", "prefer_zamkniecie"]:
                    mapped_list.append(ShiftType.CLOSING)
                else:
                    for e in ShiftType:
                        if e.value == item_lower:
                            mapped_list.append(e)
                            break
            elif isinstance(item, ShiftType):
                mapped_list.append(item)
        return mapped_list

    # --- SERIALIZERS (OUTPUT) ---

    @field_serializer('work_scope')
    def serialize_work_scope(self, v: WorkScope, _info):
        return v == WorkScope.MULTIPLE_STORES

    @field_serializer('holiday_preference')
    def serialize_holiday_preference(self, v: HolidayWorkPreference, _info):
        return v == HolidayWorkPreference.CAN_WORK

    @field_serializer('day_preference')
    def serialize_day_preference(self, v: DayPreference, _info):
        # Frontend oczekuje listy stringów
        return [v.value]

    @field_serializer('preferred_shifts')
    def serialize_preferred_shifts(self, v: List[ShiftType], _info):
        # Mapowanie Enum -> Polskie nazwy (dla UI)
        mapping = {
            ShiftType.MORNING: "Ranki",
            ShiftType.MIDDLE: "Środek",
            ShiftType.CLOSING: "Zamknięcia",
            ShiftType.PROMO: "Promocja"
        }
        return [mapping.get(shift, shift.value) for shift in v]

class UserBase(BaseModel):
    first_name: str
    last_name: str
    preferences: Optional[UserPreferences] = Field(default_factory=UserPreferences)
    fte: Optional[float] = Field(default=1.0, ge=0.1, le=1.0, description="Wymiar etatu (np. 1.0, 0.5)")
    seniority_years: Optional[int] = Field(default=0, ge=0, description="Staż pracy w latach (do obliczania urlopu)")
    leave_entitlement: Optional[int] = Field(default=None, description="Przysługujący urlop (dni). Jeśli null, obliczany automatycznie.")
    store_roles: Optional[List[str]] = Field(default_factory=list, description="Role: kasa, sklep")

class UserCreateFranchisee(UserBase):
    email: EmailStr
    password: SecretStr
    franchise_code: str
    franchise_codes: Optional[List[str]] = [] # Lista kodów sklepów, do których ma dostęp
    province: str
    city: str
    postal_code: str
    street: str
    building_number: str
    phone: Optional[str] = None
    referral_code: Optional[str] = None
    planned_stores_count: Optional[int] = Field(default=1, ge=1, le=5)
    selected_plan: Optional[str] = None
    acceptEula: bool
    acceptRodo: bool
    acceptDpa: bool = True


class UserCreateByAdmin(UserBase):
    email: EmailStr
    employment_type: str = Field(alias="employment_type")


class UserUpdate(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: Optional[EmailStr] = None
    contract_type: Optional[ContractType] = None
    fte: Optional[float] = None
    seniority_years: Optional[int] = None
    monthly_hours_target: Optional[int] = None
    employment_start_date: Optional[datetime] = None
    leave_entitlement: Optional[int] = None
    preferences: Optional[UserPreferences] = None
    store_roles: Optional[List[str]] = None


class UserStatusUpdate(BaseModel):
    status: UserStatus


class UserResponse(UserBase):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")
    email: Optional[EmailStr] = None
    role: Optional[UserRole] = None
    status: Optional[UserStatus] = None
    franchise_code: Optional[str] = None
    franchise_codes: Optional[List[str]] = []
    store_location: Optional[str] = None
    email_verified: Optional[bool] = None
    vacation_days_left: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    username: Optional[str] = None
    contract_type: Optional[ContractType] = None
    monthly_hours_target: Optional[int] = None
    employment_start_date: Optional[datetime] = None
    agreements: Optional[Agreements] = None
    free_access_until: Optional[datetime] = None
    subscription_valid_until: Optional[datetime] = None
    is_subscription_active: Optional[bool] = False
    isPremium: Optional[bool] = False
    subscription_plan: Optional[str] = None
    is_lifetime_free: Optional[bool] = False
    subscription_expired: Optional[bool] = False
    planned_stores_count: Optional[int] = 1
    selected_plan: Optional[str] = None

    class Config(MongoConfig):
        pass

class UserPublicProfile(BaseModel):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")
    first_name: str
    last_name: str

    class Config(MongoConfig):
        pass

# ====================================================================
# Schematy Autentykacji i Generyczne
# ====================================================================
class LoginRequest(BaseModel):
    email: str
    password: str

class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    refresh_token: Optional[str] = None

class RefreshTokenRequest(BaseModel):
    refresh_token: str

class LoginResponse(Token):
    requires_agreement_update: Optional[bool] = False


class MessageResponse(BaseModel):
    message: str


class RegistrationResponse(MessageResponse):
    user_id: str


class EmailRequest(BaseModel):
    email: EmailStr


class VerificationCodeSchema(BaseModel):
    email: str
    code: str


class PasswordReset(BaseModel):
    token: str
    new_password: SecretStr

class SetInitialPasswordRequest(BaseModel):
    new_password: SecretStr

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ForgotPasswordResponse(MessageResponse):
    pass

class ResetPasswordRequest(BaseModel):
    email: EmailStr
    otp_code: str
    new_password: SecretStr

# ====================================================================
# Schematy Aplikacji (Dostępność, Grafik, Urlopy, etc.)
# ====================================================================

class L4LeaveRequest(BaseModel):
    startDate: date
    endDate: date

    @model_validator(mode='after')
    def validate_dates(self):
        if self.startDate > self.endDate:
            raise ValueError("Data zakończenia nie może być wcześniejsza niż data rozpoczęcia.")
        return self

class AvailabilityBase(BaseModel):
    date: date
    start_time: Optional[time] = None
    end_time: Optional[time] = None
    period_type: str

class AvailabilityCreate(AvailabilityBase):
    pass

class Availability(AvailabilityBase):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")
    user_id: PyObjectId
    submitted_at: datetime

    class Config(MongoConfig): pass

class ShiftEmployeeResponse(BaseModel):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")
    first_name: str
    last_name: str

    class Config(MongoConfig):
        pass

class ShiftDetailResponse(BaseModel):
    employees: List[ShiftEmployeeResponse] = []
    start_time: Optional[time] = None
    end_time: Optional[time] = None
    is_custom: Optional[bool] = False
    is_holiday: Optional[bool] = False

    class Config:
        extra = "allow"

class ScheduleDayResponse(BaseModel):
    date: date
    shifts: Dict[str, ShiftDetailResponse]

class ScheduleResponse(BaseModel):
    id: Optional[PyObjectId] = Field(default=None, alias="_id", serialization_alias="_id")
    franchise_code: str
    store_name: Optional[str] = None
    start_date: date
    end_date: date
    schedule: Dict[str, Any]
    shifts_by_date: Optional[Dict[str, Any]] = None # Dodano pole dla frontendu
    status: Optional[str] = "published"
    created_at: Optional[datetime] = None

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def coerce_date(cls, v):
        if isinstance(v, datetime):
            return v.date()
        if isinstance(v, str):
            try:
                return datetime.fromisoformat(v.replace("Z", "")).date()
            except Exception:
                return date.fromisoformat(v[:10])
        return v

    @field_validator("status", mode="before")
    @classmethod
    def default_status(cls, v):
        return v or "published"

    class Config(MongoConfig):
        pass

class ScheduleDraftResponse(BaseModel):
    id: Optional[PyObjectId] = Field(default=None, alias="_id", serialization_alias="_id")
    franchise_code: str
    start_date: date
    end_date: date
    schedule: Dict[str, Any]
    conflicts: Optional[List[str]] = None
    shifts_by_date: Optional[Dict[str, Any]] = None
    status: Optional[str] = "DRAFT"
    created_at: Optional[datetime] = None

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def coerce_date(cls, v):
        if isinstance(v, datetime):
            return v.date()
        if isinstance(v, str):
            try:
                return datetime.fromisoformat(v.replace("Z", "")).date()
            except Exception:
                return date.fromisoformat(v[:10])
        return v

    @field_validator("status", mode="before")
    @classmethod
    def default_status(cls, v):
        return v or "DRAFT"

    class Config(MongoConfig):
        pass

class ShiftUpdate(BaseModel):
    date: date
    shift_name: str
    employee_ids: List[PyObjectId]

class EmployeeAssignment(BaseModel):
    employee_id: PyObjectId

class ShiftHoursUpdate(BaseModel):
    start_time: Any
    end_time: Any
    shift_type: Optional[str] = None
    user_id: Optional[str] = None
    date: Optional[str] = None

class DraftShiftUpdate(BaseModel):
    date: date
    shift_name: str
    start_time: time
    end_time: time
    employee_id: Optional[PyObjectId] = None

class VacationBase(BaseModel):
    start_date: date
    end_date: date
    reason: Optional[str] = None


class VacationCreate(VacationBase):
    pass


class Vacation(VacationBase):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")
    user_id: PyObjectId
    status: VacationStatus
    approved_by_id: Optional[PyObjectId] = None
    submitted_at: datetime
    reviewed_at: Optional[datetime] = None

    # Dodano pola dla frontendu (wszystkie możliwe warianty)
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    firstName: Optional[str] = None
    lastName: Optional[str] = None
    employee: Optional[Dict[str, Any]] = None
    user: Optional[Dict[str, Any]] = None

    # FIX: Dodano created_at jako alias dla submitted_at
    created_at: Optional[datetime] = None

    @model_validator(mode='before')
    @classmethod
    def set_created_at(cls, data: Any) -> Any:
        if isinstance(data, dict):
            # Jeśli mamy submitted_at a nie mamy created_at, kopiujemy
            if 'submitted_at' in data and 'created_at' not in data:
                data['created_at'] = data['submitted_at']
            # Na wypadek gdyby obiekt przychodził z created_at (np. z bazy) a nie submitted_at
            elif 'created_at' in data and 'submitted_at' not in data:
                 data['submitted_at'] = data['created_at']
        return data

    class Config(MongoConfig): pass


class DeadlineBase(BaseModel):
    period_type: PeriodType
    deadline_date: date


class DeadlineCreate(DeadlineBase):
    pass


class Deadline(DeadlineBase):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")

    class Config(MongoConfig): pass


# ====================================================================
# Schematy dla Raportów (PRZYWRÓCONE)
# ===================================================================
class HoursReportRequest(BaseModel):
    start_date: date
    end_date: date
    user_id: Optional[str] = None

class ReportItem(BaseModel):
    user_id: Union[str, PyObjectId]
    first_name: str
    last_name: str
    date: Union[datetime, date]
    start_time: Union[time, str]
    end_time: Union[time, str]
    hours: float
    franchise_code: Optional[str] = None
    store_id: Optional[str] = None
    store_name: Optional[str] = None
    shift_name: Optional[str] = None

    class Config(MongoConfig):
        pass


class VacationReportRequest(BaseModel):
    start_date: date
    end_date: date


class AvailabilityReportRequest(BaseModel):
    start_date: date
    end_date: date

# ====================================================================
# Schematy dla L4 (Sick Leave)
# ====================================================================
class SickLeaveRequest(BaseModel):
    employee_id: PyObjectId
    start_date: date
    end_date: date

    @model_validator(mode='after')
    def validate_dates(self):
        if self.start_date > self.end_date:
            raise ValueError("Data zakończenia nie może być wcześniejsza niż data rozpoczęcia.")
        return self

class ReplacementInfo(BaseModel):
    date: date
    shift_name: str
    original_employee_id: PyObjectId
    replacement_employee_id: Optional[PyObjectId] = None
    status: str # "replaced", "no_candidate", "manual_intervention_needed"

class SickLeaveResponse(BaseModel):
    message: str
    replacements: List[ReplacementInfo]

class VacationPDFResponse(BaseModel):
    pdf_base64: str
    filename: str

# ====================================================================
# Schematy dla Wymian (Shift Swaps)
# ====================================================================
class SwapStatus(str, Enum):
    REQUESTED = "requested"
    AVAILABLE = "available"
    PENDING_APPROVAL = "pending_approval"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CANCELLED = "cancelled"

class ShiftSwapRequest(BaseModel):
    my_date: date
    my_shift_name: str
    target_user_id: PyObjectId
    target_date: date
    target_shift_name: str

class SwapResponseRequest(BaseModel):
    response: str # "accepted" or "rejected"

class ShiftSwapResponse(BaseModel):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")
    requester_id: PyObjectId
    requester_name: Optional[str] = None
    target_user_id: Optional[PyObjectId] = None
    franchise_code: str

    my_date: date
    my_shift_name: str

    target_date: Optional[date] = None
    target_shift_name: Optional[str] = None

    status: SwapStatus
    created_at: datetime
    updated_at: Optional[datetime] = None

class ShiftOfferCreate(BaseModel):
    my_date: date
    my_shift_name: str

    class Config(MongoConfig):
        pass

class FCMTokenRequest(BaseModel):
    token: str

class ShiftChangeRequestCreate(BaseModel):
    date: date
    current_shift_name: Optional[str] = None
    requested_start_time: time
    requested_end_time: time
    reason: Optional[str] = None

class ShiftChangeRequestResponse(BaseModel):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")
    user_id: PyObjectId
    franchise_code: str
    date: date
    current_shift_name: Optional[str] = None
    requested_start_time: time
    requested_end_time: time
    reason: Optional[str] = None
    status: str
    created_at: datetime
    responded_at: Optional[datetime] = None

    class Config(MongoConfig):
        pass

class ShiftChangeResponseRequest(BaseModel):
    response: str # "accepted" or "rejected"

# ====================================================================
# Schematy dla Aktualizacji Aplikacji
# ====================================================================
class AppVersionCreate(BaseModel):
    version: str
    platform: Platform
    release_notes: Optional[str] = None
    force_update: bool = False

class AppVersionResponse(BaseModel):
    id: PyObjectId = Field(alias="_id", serialization_alias="_id")
    version: str
    platform: Platform
    release_notes: Optional[str] = None
    force_update: bool = False
    created_at: datetime

    class Config(MongoConfig):
        pass

class ShiftCreate(BaseModel):
    user_id: str
    date: str # YYYY-MM-DD
    shift_type: str # "morning" | "mid" | "closing"
    start_time: str # HH:MM
    end_time: str # HH:MM

class ReferralCodeResponse(BaseModel):
    code: str
    owner_id: Optional[PyObjectId] = None
    uses_left: int
    max_uses: int
    reward_type: Optional[str] = "referral"
    reward_days: Optional[int] = 90
    active_referrals_count: Optional[int] = 0
    free_access_until: Optional[datetime] = None

    class Config(MongoConfig):
        pass


class PromoCodeCreateRequest(BaseModel):
    code: Optional[str] = None
    reward_type: str = Field(default="lifetime", description="'lifetime' (darmowy na zawsze) lub 'referral' / 'custom_days'")
    reward_days: Optional[int] = Field(default=90, ge=1)
    max_uses: int = Field(default=10, ge=1, le=10000)


class PromoCodeValidationResponse(BaseModel):
    valid: bool
    code: str
    reward_type: Optional[str] = None
    reward_days: Optional[int] = None
    message: str


# ====================================================================
# Schematy dla Silnika Optymalizacyjnego CP-SAT (OR-Tools)
# ====================================================================
class SolverShiftType(str, Enum):
    RANEK = "RANEK"
    SRODEK = "SRODEK"
    ZAMKNIECIE = "ZAMKNIECIE"


class RolePermission(str, Enum):
    KASA = "KASA"
    SKLEP = "SKLEP"
    KASA_I_SKLEP = "KASA_I_SKLEP"


class SolverContractType(str, Enum):
    UOP = "UOP"
    UZ = "UZ"


class ShiftPreference(str, Enum):
    PREFER_RANEK = "PREFER_RANEK"
    PREFER_SRODEK = "PREFER_SRODEK"
    PREFER_ZAMKNIECIE = "PREFER_ZAMKNIECIE"
    NO_PREFERENCE = "NO_PREFERENCE"


class ShiftConfig(BaseModel):
    shift_type: SolverShiftType
    start_time: str = Field(..., description="Godzina rozpoczęcia w formacie HH:MM, np. 05:30")
    end_time: str = Field(..., description="Godzina zakończenia w formacie HH:MM, np. 14:00")
    min_staff: int = Field(default=1, ge=0, description="Minimalna obsada zmiany")
    min_staff_by_weekday: Optional[Dict[int, int]] = Field(
        default=None,
        description="Opcjonalne nadpisanie minimalnej obsady dla konkretnych dni tygodnia (0=Pon..6=Niedz)"
    )

    @field_validator("shift_type", mode="before")
    @classmethod
    def normalize_shift_type(cls, v: Any) -> SolverShiftType:
        if isinstance(v, SolverShiftType):
            return v
        s = str(v).strip().upper()
        mapping = {
            "RANEK": SolverShiftType.RANEK,
            "RANO": SolverShiftType.RANEK,
            "MORNING": SolverShiftType.RANEK,
            "R": SolverShiftType.RANEK,
            "SRODEK": SolverShiftType.SRODEK,
            "ŚRODEK": SolverShiftType.SRODEK,
            "MIDDLE": SolverShiftType.SRODEK,
            "MID": SolverShiftType.SRODEK,
            "M": SolverShiftType.SRODEK,
            "ZAMKNIECIE": SolverShiftType.ZAMKNIECIE,
            "ZAMKNIĘCIE": SolverShiftType.ZAMKNIECIE,
            "CLOSING": SolverShiftType.ZAMKNIECIE,
            "WIECZOR": SolverShiftType.ZAMKNIECIE,
            "WIECZÓR": SolverShiftType.ZAMKNIECIE,
            "Z": SolverShiftType.ZAMKNIECIE,
        }
        if s in mapping:
            return mapping[s]
        raise ValueError(f"Nieznany typ zmiany: {v}")

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def normalize_time_str(cls, v: Any) -> str:
        if isinstance(v, time):
            return v.strftime("%H:%M")
        s = str(v).strip()
        if len(s) >= 5:
            return s[:5]
        return s


from datetime import date as DateType


class DeliverySlot(BaseModel):
    day_of_week: Optional[int] = Field(default=None, ge=0, le=6, description="Dzień tygodnia: 0=Poniedziałek .. 6=Niedziela")
    date: Optional[DateType] = Field(default=None, description="Opcjonalna konkretna data dostawy YYYY-MM-DD")
    start_time: Optional[str] = Field(default=None, description="Opcjonalny początek okna dostawy HH:MM")
    end_time: Optional[str] = Field(default=None, description="Opcjonalny koniec okna dostawy HH:MM")
    delivery_time: Optional[str] = Field(default=None, description="Pora dostawy z panelu admina: 'ranek' lub 'wieczór'")
    delivery_type: Optional[str] = Field(default=None, description="Typ dostawy: 'chłodnia-mroźnia' lub 'palety-suche'")
    required_middle_staff: int = Field(default=1, ge=1, description="Wymagana liczba pracowników na zmianie SRODEK podczas dostawy")
    shift_start_override: Optional[str] = Field(default=None, description="Opcjonalne dostosowanie startu zmiany SRODEK w dzień dostawy")
    shift_end_override: Optional[str] = Field(default=None, description="Opcjonalne dostosowanie końca zmiany SRODEK w dzień dostawy")

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def normalize_time_str(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, time):
            return v.strftime("%H:%M")
        s = str(v).strip()
        return s[:5] if s else None


class UnavailabilitySlot(BaseModel):
    date: DateType
    start_time: Optional[str] = Field(default=None, description="Początek niedostępności HH:MM (brak = cały dzień)")
    end_time: Optional[str] = Field(default=None, description="Koniec niedostępności HH:MM (brak = cały dzień)")

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def normalize_optional_time(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, time):
            return v.strftime("%H:%M")
        s = str(v).strip()
        return s[:5] if s else None


class BoundaryShiftSlot(BaseModel):
    date: DateType
    shift_type: Optional[SolverShiftType] = Field(default=None, description="Typ zmiany na styku okresów (opcjonalny)")
    start_time: str = Field(..., description="Godzina rozpoczęcia zmiany HH:MM")
    end_time: str = Field(..., description="Godzina zakończenia zmiany HH:MM")

    @field_validator("shift_type", mode="before")
    @classmethod
    def normalize_optional_shift_type(cls, v: Any) -> Optional[SolverShiftType]:
        if v is None or v == "":
            return None
        try:
            return ShiftConfig.normalize_shift_type(v)
        except ValueError:
            return None

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def normalize_boundary_time(cls, v: Any) -> str:
        if isinstance(v, time):
            return v.strftime("%H:%M")
        s = str(v).strip()
        return s[:5] if len(s) >= 5 else s


class EmployeeInput(BaseModel):
    id: str
    first_name: str = ""
    last_name: str = ""
    contract_type: SolverContractType = SolverContractType.UOP
    fte: Optional[float] = Field(default=1.0, ge=0.0, le=1.0, description="Wymiar etatu dla UoP (np. 1.0, 0.75, 0.5, 0.25)")
    target_hours: Optional[float] = Field(default=None, ge=0.0, description="Cel godzinowy w miesiącu lub wybranym podokresie (dla UoP wyliczany automatycznie jeśli None)")
    min_hours: Optional[float] = Field(default=None, ge=0.0, description="Minimalny limit godzin dla UZ")
    max_hours: Optional[float] = Field(default=None, ge=0.0, description="Maksymalny limit godzin")
    role_permissions: RolePermission = RolePermission.KASA_I_SKLEP
    leaves: List[date] = Field(default_factory=list, description="Daty urlopów i zwolnień L4")
    unavailability: List[UnavailabilitySlot] = Field(default_factory=list, description="Dni lub przedziały godzinowe braku dyspozycyjności")
    boundary_shifts: List[BoundaryShiftSlot] = Field(
        default_factory=list,
        description="Zmiany z sąsiednich dni spoza generowanego okresu (np. 6 dni przed start_date lub po end_date) dla zachowania ciągłości KP"
    )
    preferences: ShiftPreference = ShiftPreference.NO_PREFERENCE
    preferred_shifts: List[SolverShiftType] = Field(
        default_factory=list,
        description="Lista preferowanych typów zmian pracownika (np. [ZAMKNIECIE] lub [RANEK])"
    )
    requested_shifts: Dict[str, SolverShiftType] = Field(
        default_factory=dict,
        description="Mapa data (YYYY-MM-DD) -> zgłoszona zmiana z ręcznej dyspozycji pracownika"
    )

    @field_validator("contract_type", mode="before")
    @classmethod
    def normalize_contract_type(cls, v: Any) -> SolverContractType:
        if isinstance(v, SolverContractType):
            return v
        s = str(v).strip().lower()
        if s in ("uop", "umowa o pracę", "umowa o prace"):
            return SolverContractType.UOP
        if s in ("uz", "umowa zlecenie", "zlecenie", "b2b", "kontrakt b2b", "uod", "umowa o dzieło"):
            return SolverContractType.UZ
        raise ValueError(f"Nieznany typ umowy: {v}")

    @field_validator("role_permissions", mode="before")
    @classmethod
    def normalize_role_permissions(cls, v: Any) -> RolePermission:
        if isinstance(v, RolePermission):
            return v
        if isinstance(v, (list, tuple, set)):
            roles_lower = {str(r).strip().lower() for r in v}
            has_kasa = "kasa" in roles_lower or "kasa_i_sklep" in roles_lower
            has_sklep = "sklep" in roles_lower or "kasa_i_sklep" in roles_lower
            if has_kasa and has_sklep:
                return RolePermission.KASA_I_SKLEP
            if has_kasa:
                return RolePermission.KASA
            if has_sklep:
                return RolePermission.SKLEP
            return RolePermission.KASA_I_SKLEP
        s = str(v).strip().upper()
        if s in ("KASA",):
            return RolePermission.KASA
        if s in ("SKLEP",):
            return RolePermission.SKLEP
        if s in ("KASA_I_SKLEP", "ALL", "UNIWERSALNY", "BOTH"):
            return RolePermission.KASA_I_SKLEP
        raise ValueError(f"Nieznane uprawnienia roli: {v}")

    @field_validator("unavailability", mode="before")
    @classmethod
    def normalize_unavailability(cls, v: Any) -> List[UnavailabilitySlot]:
        if not v:
            return []
        result = []
        for item in v:
            if isinstance(item, UnavailabilitySlot):
                result.append(item)
            elif isinstance(item, date) and not isinstance(item, datetime):
                result.append(UnavailabilitySlot(date=item))
            elif isinstance(item, datetime):
                result.append(UnavailabilitySlot(date=item.date()))
            elif isinstance(item, str):
                result.append(UnavailabilitySlot(date=date.fromisoformat(item[:10])))
            elif isinstance(item, dict):
                result.append(UnavailabilitySlot(**item))
            else:
                raise ValueError(f"Nieprawidłowy element unavailability: {item}")
        return result

    @field_validator("preferences", mode="before")
    @classmethod
    def normalize_preference(cls, v: Any) -> ShiftPreference:
        if v is None:
            return ShiftPreference.NO_PREFERENCE
        if isinstance(v, ShiftPreference):
            return v
        s = str(v).strip().upper()
        mapping = {
            "PREFER_RANEK": ShiftPreference.PREFER_RANEK,
            "RANEK": ShiftPreference.PREFER_RANEK,
            "MORNING": ShiftPreference.PREFER_RANEK,
            "RANO": ShiftPreference.PREFER_RANEK,
            "PREFER_SRODEK": ShiftPreference.PREFER_SRODEK,
            "SRODEK": ShiftPreference.PREFER_SRODEK,
            "ŚRODEK": ShiftPreference.PREFER_SRODEK,
            "MIDDLE": ShiftPreference.PREFER_SRODEK,
            "PREFER_ZAMKNIECIE": ShiftPreference.PREFER_ZAMKNIECIE,
            "ZAMKNIECIE": ShiftPreference.PREFER_ZAMKNIECIE,
            "ZAMKNIĘCIE": ShiftPreference.PREFER_ZAMKNIECIE,
            "CLOSING": ShiftPreference.PREFER_ZAMKNIECIE,
            "NO_PREFERENCE": ShiftPreference.NO_PREFERENCE,
            "NONE": ShiftPreference.NO_PREFERENCE,
            "": ShiftPreference.NO_PREFERENCE,
        }
        return mapping.get(s, ShiftPreference.NO_PREFERENCE)


class ScheduleGenerationRequest(BaseModel):
    year: Optional[int] = None
    month: Optional[int] = None
    period: Optional[str] = Field(default=None, description="Okres rozliczeniowy YYYY-MM, np. 2027-01")
    start_date: Optional[str] = None
    end_date: Optional[str] = None

    # Parametry bezpośredniego uruchomienia silnika CP-SAT
    opening_hours: Optional[Dict[str, str]] = Field(
        default_factory=lambda: {"open": "06:00", "close": "23:00"}
    )
    closed_dates: List[date] = Field(default_factory=list, description="Dni całkowicie zamknięte (święta)")
    open_all_sundays: bool = Field(default=True, description="Czy punkt jest otwarty w każdą niedzielę")
    commercial_sundays: List[date] = Field(default_factory=list, description="Lista niedziel handlowych (jeśli open_all_sundays=False)")
    shifts: List[ShiftConfig] = Field(default_factory=list, description="Konfiguracja 3 typów zmian: RANEK, SRODEK, ZAMKNIECIE")
    deliveries: List[DeliverySlot] = Field(default_factory=list, description="Harmonogram dostaw wymagających obsady zmiany SRODEK")
    employees: List[EmployeeInput] = Field(default_factory=list, description="Lista pracowników i ich parametrów")
    nominal_monthly_hours: Optional[float] = Field(default=None, description="Opcjonalne nadpisanie nominalnego wymiaru godzin pełnego etatu w miesiącu")
    max_solve_time_seconds: float = Field(default=10.0, ge=0.5, le=120.0)
    enforce_kp_for_uz: bool = Field(default=True, description="Czy wymuszać 11h odpoczynku i max 5 dni z rzędu również dla UZ")
    daily_shift_hours: Dict[str, Dict[str, Tuple[str, str]]] = Field(
        default_factory=dict,
        description="Opcjonalne nadpisanie godzin zmian dla konkretnych dat YYYY-MM-DD (np. niedziele i święta)"
    )
    daily_min_staff: Dict[str, Dict[str, int]] = Field(
        default_factory=dict,
        description="Opcjonalne nadpisanie minimalnej obsady zmian dla konkretnych dat YYYY-MM-DD (np. dni zmiany promocji)"
    )
    strict_audit: bool = Field(
        default=True,
        description="Czy zatrzymywać solver na Kroku 1 (Pre-walidacja) w razie wykrycia konfliktu. Gdy False, uruchamia Krok 3 (Fallback), aby zawsze obsadzić kluczowe zmiany."
    )


class ShiftAssignment(BaseModel):
    date: date
    shift_type: SolverShiftType
    employee_id: str
    employee_name: str = ""
    start_time: str
    end_time: str
    duration_hours: float
    duration_minutes: int


class EmployeeHoursSummary(BaseModel):
    employee_id: str
    employee_name: str = ""
    contract_type: SolverContractType
    fte: Optional[float] = None
    nominal_hours: float
    leave_days: int = 0
    leave_hours: float = 0.0
    target_hours: float
    worked_hours: float
    total_counted_hours: float
    difference_hours: float
    min_hours: Optional[float] = None
    max_hours: Optional[float] = None
    shifts_count: int = 0
    weekend_shifts_count: int = 0


class GeneratedScheduleResponse(BaseModel):
    status: str = Field(..., description="OPTIMAL, FEASIBLE, RELAXED lub INFEASIBLE")
    is_feasible: bool
    assignments: List[ShiftAssignment] = Field(default_factory=list)
    daily_schedule: Dict[str, Dict[str, List[str]]] = Field(default_factory=dict)
    hours_summary: Dict[str, EmployeeHoursSummary] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)
    conflicts: List[str] = Field(default_factory=list)
    objective_value: Optional[float] = None
    solve_time_seconds: float = 0.0

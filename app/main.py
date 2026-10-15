"""
Employee Attendance & Analytics API

Run:  uvicorn app.main:app --port 8000
Env:  MONGO_URI, MONGO_DB (read from environment, with fallback to local defaults / .env)
"""
import calendar
import os
import re
from contextlib import asynccontextmanager
from datetime import date as dt_date
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Literal, Optional

from bson import json_util
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Path, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from pymongo import MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

load_dotenv()

# Real environment variables take priority over .env
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.getenv("MONGO_DB", "attendance_db")

# PyMongo client configured with tz_aware=True to decode BSON datetimes as timezone-aware UTC
client: MongoClient = MongoClient(MONGO_URI, tz_aware=True)
db = client[MONGO_DB]

IST = timezone(timedelta(hours=5, minutes=30))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Ensures all indexes are created idempotently at application startup.
    """
    # 1. employees indexes
    db.employees.create_index([("emp_code", 1)], unique=True)
    db.employees.create_index([("department", 1), ("joined_on", 1)])

    # 2. attendance_logs indexes
    db.attendance_logs.create_index([("emp_code", 1), ("date", 1)], unique=True)
    db.attendance_logs.create_index([("date", -1), ("emp_code", 1)])
    db.attendance_logs.create_index([("emp_code", 1), ("punch_in", -1)])
    db.attendance_logs.create_index([("date", 1), ("late_minutes", 1)])
    yield


app = FastAPI(
    title="Employee Attendance & Analytics API",
    version="2.0.0",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# Helper Functions & Business Rules (R1 - R8)
# --------------------------------------------------------------------------- #
def round_half_up(val: Optional[float | Decimal], decimals: int = 2) -> Optional[float]:
    """R8: Mathematical half-up rounding (not banker's / round-to-even)."""
    if val is None:
        return None
    d = Decimal(str(val))
    target = Decimal("10") ** -decimals
    return float(d.quantize(target, rounding=ROUND_HALF_UP))


def truncate_to_seconds(epoch_ms: int) -> int:
    """R1: Instants are truncated to whole seconds before any calculation."""
    return (epoch_ms // 1000) * 1000


def get_attendance_date_and_shift(
    punch_in_ms: int,
    shift_start_str: str,
    shift_end_str: str,
) -> tuple[str, datetime, datetime]:
    """
    R1: Evaluates attendance date and shift window in IST.
    Overnight shift (shift_end <= shift_start): punch-in earlier than shift_end
    belongs to the shift that started the previous calendar day.
    """
    trunc_ms = truncate_to_seconds(punch_in_ms)
    dt_utc = datetime.fromtimestamp(trunc_ms / 1000, tz=timezone.utc)
    dt_ist = dt_utc.astimezone(IST)

    sh_h, sh_m = map(int, shift_start_str.split(":"))
    eh_h, eh_m = map(int, shift_end_str.split(":"))
    start_time = time(sh_h, sh_m)
    end_time = time(eh_h, eh_m)

    is_overnight = end_time <= start_time

    if is_overnight and dt_ist.time() < end_time:
        att_date = dt_ist.date() - timedelta(days=1)
    else:
        att_date = dt_ist.date()

    date_str = att_date.strftime("%Y-%m-%d")

    shift_start_dt = datetime.combine(att_date, start_time, tzinfo=IST)
    if is_overnight:
        shift_end_dt = datetime.combine(att_date + timedelta(days=1), end_time, tzinfo=IST)
    else:
        shift_end_dt = datetime.combine(att_date, end_time, tzinfo=IST)

    return date_str, shift_start_dt, shift_end_dt


def compute_late_minutes(punch_in_ms: int, shift_start_dt: datetime) -> int:
    """
    R2: Grace period is 10 minutes (600s).
    Late only if punch-in is strictly more than 10:00 after shift_start.
    Then late_minutes = whole minutes (floor) since shift_start; otherwise 0.
    """
    trunc_ms = truncate_to_seconds(punch_in_ms)
    dt_utc = datetime.fromtimestamp(trunc_ms / 1000, tz=timezone.utc)
    dt_ist = dt_utc.astimezone(IST)

    elapsed_sec = int((dt_ist - shift_start_dt).total_seconds())
    if elapsed_sec > 600:
        return elapsed_sec // 60
    return 0


def compute_work_hours(punch_in_ms: int, punch_out_ms: int) -> float:
    """
    R4: (punch_out - punch_in) in seconds / 3600, rounded to 2 decimals half-up.
    """
    diff_sec = (truncate_to_seconds(punch_out_ms) - truncate_to_seconds(punch_in_ms)) // 1000
    hours = Decimal(diff_sec) / Decimal(3600)
    rounded = hours.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(rounded)


def compute_overtime(punch_out_ms: int, shift_end_dt: datetime) -> int:
    """
    R3: Whole minutes (floor) between shift_end and punch_out,
    counted only if that is >= 30; otherwise 0.
    """
    trunc_ms = truncate_to_seconds(punch_out_ms)
    dt_utc = datetime.fromtimestamp(trunc_ms / 1000, tz=timezone.utc)
    dt_ist = dt_utc.astimezone(IST)

    overtime_sec = int((dt_ist - shift_end_dt).total_seconds())
    if overtime_sec >= 1800:
        return overtime_sec // 60
    return 0


def compute_half_day(work_hours: Optional[float]) -> bool:
    """
    R5: After punch-out, half_day is true when rounded work_hours < 4.50.
    """
    if work_hours is None:
        return False
    return work_hours < 4.50


def count_working_days(start_date_str: str, end_date_str: str) -> int:
    """
    R7: Counts Mon-Fri calendar days between start_date and end_date inclusive.
    """
    start_dt = datetime.strptime(start_date_str, "%Y-%m-%d").date()
    end_dt = datetime.strptime(end_date_str, "%Y-%m-%d").date()
    if start_dt > end_dt:
        return 0
    curr = start_dt
    days = 0
    while curr <= end_dt:
        if curr.weekday() < 5:  # Mon=0, Fri=4
            days += 1
        curr += timedelta(days=1)
    return days


# --------------------------------------------------------------------------- #
# Document Serializers (Clean Boundary Conversion)
# --------------------------------------------------------------------------- #
def serialize_employee(doc: Dict[str, Any]) -> Dict[str, Any]:
    created_at = doc.get("created_at")
    if isinstance(created_at, datetime):
        created_at_ms = int(created_at.timestamp() * 1000)
    else:
        created_at_ms = created_at

    return {
        "emp_code": doc["emp_code"],
        "name": doc["name"],
        "email": doc["email"],
        "department": doc["department"],
        "shift_start": doc["shift_start"],
        "shift_end": doc["shift_end"],
        "joined_on": doc["joined_on"],
        "created_at": created_at_ms,
    }


def serialize_attendance(doc: Dict[str, Any]) -> Dict[str, Any]:
    punch_in = doc.get("punch_in")
    punch_in_ms = int(punch_in.timestamp() * 1000) if isinstance(punch_in, datetime) else punch_in

    punch_out = doc.get("punch_out")
    punch_out_ms = int(punch_out.timestamp() * 1000) if isinstance(punch_out, datetime) else punch_out

    history_list = []
    for h in doc.get("history", []):
        at_val = h.get("at")
        at_ms = int(at_val.timestamp() * 1000) if isinstance(at_val, datetime) else at_val
        changes_dict = {}
        for k, v in h.get("changes", {}).items():
            from_v = v.get("from")
            to_v = v.get("to")
            if k in ("punch_in", "punch_out"):
                from_v = int(from_v.timestamp() * 1000) if isinstance(from_v, datetime) else from_v
                to_v = int(to_v.timestamp() * 1000) if isinstance(to_v, datetime) else to_v
            changes_dict[k] = {"from": from_v, "to": to_v}

        history_list.append({
            "at": at_ms,
            "by": h.get("by"),
            "reason": h.get("reason"),
            "changes": changes_dict,
        })

    return {
        "emp_code": doc["emp_code"],
        "date": doc["date"],
        "status": doc["status"],
        "punch_in": punch_in_ms,
        "punch_out": punch_out_ms,
        "work_hours": doc.get("work_hours"),
        "late_minutes": doc.get("late_minutes", 0),
        "overtime_minutes": doc.get("overtime_minutes", 0),
        "half_day": doc.get("half_day", False),
        "history": history_list,
    }


# --------------------------------------------------------------------------- #
# Pydantic Schemas
# --------------------------------------------------------------------------- #
class EmployeeCreate(BaseModel):
    emp_code: str = Field(..., pattern=r"^EMP\d{4,6}$")
    name: str = Field(..., min_length=1, max_length=100)
    email: str = Field(..., max_length=120, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    department: str = Field(..., min_length=1, max_length=50)
    shift_start: str = Field("09:30", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    shift_end: str = Field("18:30", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    joined_on: str = Field(...)

    @field_validator("joined_on")
    @classmethod
    def validate_joined_on(cls, v: str) -> str:
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError("joined_on must be YYYY-MM-DD")
        return v

    @model_validator(mode="after")
    def validate_shift_times(self) -> "EmployeeCreate":
        if self.shift_start == self.shift_end:
            raise ValueError("shift_start must differ from shift_end")
        return self


class PunchInRequest(BaseModel):
    emp_code: str
    punched_at: Optional[int] = Field(None, ge=100000000000, le=4102444800000)
    status: Literal["PRESENT", "WFH", "ON_DUTY"] = "PRESENT"


class PunchOutRequest(BaseModel):
    emp_code: str
    punched_at: Optional[int] = Field(None, ge=100000000000, le=4102444800000)


class RegularizeRequest(BaseModel):
    status: Optional[Literal["PRESENT", "ABSENT", "LEAVE", "WFH", "ON_DUTY"]] = None
    punch_in: Optional[int] = Field(None, ge=100000000000, le=4102444800000)
    punch_out: Optional[int] = Field(None, ge=100000000000, le=4102444800000)
    reason: str = Field(..., min_length=5, max_length=200)
    regularized_by: str = Field(..., min_length=1, max_length=50)


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
@app.get("/health", tags=["system"])
def health():
    """Readiness probe: 200 only if MongoDB answers a ping; else 503."""
    try:
        res = client.admin.command("ping")
        if res.get("ok"):
            return {"status": "ok"}
    except Exception:
        pass
    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="MongoDB is unavailable")


@app.post("/employees", status_code=status.HTTP_201_CREATED, tags=["employees"])
def create_employee(body: EmployeeCreate):
    """
    Creates an employee. Unique emp_code enforced via database unique index.
    Race-safe: concurrent duplicates yield exactly one 201 and the rest 409.
    """
    doc = body.model_dump()
    doc["created_at"] = datetime.now(timezone.utc)
    try:
        db.employees.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="emp_code already exists")

    return serialize_employee(doc)


@app.get("/employees", tags=["employees"])
def list_employees(
    department: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """
    List employees sorted by emp_code ascending. Total reflects applied filters.
    """
    q: Dict[str, Any] = {}
    if department:
        q["department"] = department

    total = db.employees.count_documents(q)
    skip = (page - 1) * page_size
    cursor = db.employees.find(q).sort("emp_code", 1).skip(skip).limit(page_size)
    items = [serialize_employee(d) for d in cursor]

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@app.post("/attendance/punch-in", status_code=status.HTTP_201_CREATED, tags=["attendance"])
def punch_in(body: PunchInRequest):
    """
    Creates the day's record (R1, R2). Status PRESENT, WFH, or ON_DUTY.
    Race-safe via unique compound index on (emp_code, date).
    """
    emp = db.employees.find_one({"emp_code": body.emp_code})
    if not emp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")

    raw_ts = body.punched_at if body.punched_at is not None else int(datetime.now(timezone.utc).timestamp() * 1000)
    punch_in_ms = truncate_to_seconds(raw_ts)

    att_date, shift_start_dt, _ = get_attendance_date_and_shift(
        punch_in_ms,
        emp["shift_start"],
        emp["shift_end"],
    )

    late_mins = compute_late_minutes(punch_in_ms, shift_start_dt)
    punch_in_dt = datetime.fromtimestamp(punch_in_ms / 1000, tz=timezone.utc)

    doc = {
        "emp_code": body.emp_code,
        "date": att_date,
        "status": body.status,
        "punch_in": punch_in_dt,
        "punch_out": None,
        "work_hours": None,
        "late_minutes": late_mins,
        "overtime_minutes": 0,
        "half_day": False,
        "history": [],
    }

    try:
        db.attendance_logs.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="already punched in for this date",
        )

    return serialize_attendance(doc)


@app.post("/attendance/punch-out", status_code=status.HTTP_200_OK, tags=["attendance"])
def punch_out(body: PunchOutRequest):
    """
    Closes employee's most recent record with punch_in <= punched_at (works across midnight).
    Concurrent punch-outs yield exactly one 200, loser gets 409.
    """
    emp = db.employees.find_one({"emp_code": body.emp_code})
    if not emp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")

    raw_ts = body.punched_at if body.punched_at is not None else int(datetime.now(timezone.utc).timestamp() * 1000)
    punch_out_ms = truncate_to_seconds(raw_ts)
    punch_out_dt = datetime.fromtimestamp(punch_out_ms / 1000, tz=timezone.utc)

    # Find the most recent unclosed punch record for the employee with punch_in <= punched_at
    record = db.attendance_logs.find_one(
        {
            "emp_code": body.emp_code,
            "punch_in": {"$lte": punch_out_dt},
        },
        sort=[("punch_in", -1)],
    )

    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="no punch-in record found to close",
        )

    if record.get("punch_out") is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="record already punched out",
        )

    punch_in_dt: datetime = record["punch_in"]
    punch_in_ms = int(punch_in_dt.timestamp() * 1000)

    if punch_out_ms <= punch_in_ms:
        raise HTTPException(
            status_code=422,
            detail="punched_at must be strictly after punch_in",
        )

    if punch_out_ms > punch_in_ms + (24 * 3600 * 1000):
        raise HTTPException(
            status_code=422,
            detail="punched_at cannot be more than 24 hours after punch_in",
        )

    # Calculate derived values (R3 - R5)
    _, _, shift_end_dt = get_attendance_date_and_shift(
        punch_in_ms,
        emp["shift_start"],
        emp["shift_end"],
    )

    work_hrs = compute_work_hours(punch_in_ms, punch_out_ms)
    ot_mins = compute_overtime(punch_out_ms, shift_end_dt)
    half_day = compute_half_day(work_hrs)

    # Atomic update to guarantee concurrency safety (race-safe)
    updated = db.attendance_logs.find_one_and_update(
        {
            "_id": record["_id"],
            "punch_out": None,
        },
        {
            "$set": {
                "punch_out": punch_out_dt,
                "work_hours": work_hrs,
                "overtime_minutes": ot_mins,
                "half_day": half_day,
            }
        },
        return_document=ReturnDocument.AFTER,
    )

    if not updated:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="record was already punched out concurrently",
        )

    return serialize_attendance(updated)


@app.get("/attendance", tags=["attendance"])
def list_attendance(
    emp_code: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    status_filter: Optional[str] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """
    List attendance records sorted by date descending, then emp_code ascending.
    Fast on 100k docs; backed by database index.
    """
    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=422,
            detail="date_from cannot be greater than date_to",
        )

    q: Dict[str, Any] = {}
    if emp_code:
        q["emp_code"] = emp_code
    if date_from or date_to:
        q["date"] = {}
        if date_from:
            q["date"]["$gte"] = date_from
        if date_to:
            q["date"]["$lte"] = date_to
    if status_filter:
        q["status"] = status_filter

    total = db.attendance_logs.count_documents(q)
    skip = (page - 1) * page_size

    cursor = (
        db.attendance_logs.find(q)
        .sort([("date", -1), ("emp_code", 1)])
        .skip(skip)
        .limit(page_size)
    )

    items = [serialize_attendance(d) for d in cursor]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@app.patch("/attendance/{emp_code}/{date}", tags=["attendance"])
def regularize_attendance(
    emp_code: str,
    date: str = Path(..., pattern=r"^\d{4}-\d{2}-\d{2}$"),
    body: RegularizeRequest = ...,
):
    """
    Regularize (manually correct) one day's record: recompute derived fields, append to history.
    Concurrent edits never lose each other's history.
    """
    emp = db.employees.find_one({"emp_code": emp_code})
    if not emp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")

    record = db.attendance_logs.find_one({"emp_code": emp_code, "date": date})
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attendance record not found")

    # 1. Validation rules
    if body.status in ("ABSENT", "LEAVE") and (body.punch_in is not None or body.punch_out is not None):
        raise HTTPException(
            status_code=422,
            detail="Cannot supply punch_in or punch_out when setting status to ABSENT or LEAVE",
        )

    target_status = body.status if body.status is not None else record["status"]

    if target_status in ("ABSENT", "LEAVE"):
        target_punch_in_ms = None
        target_punch_out_ms = None
    else:
        # Presence status requires a punch_in
        if body.punch_in is not None:
            target_punch_in_ms = truncate_to_seconds(body.punch_in)
        else:
            cur_in = record.get("punch_in")
            target_punch_in_ms = int(cur_in.timestamp() * 1000) if isinstance(cur_in, datetime) else cur_in

        if target_punch_in_ms is None:
            raise HTTPException(
                status_code=422,
                detail="Presence status requires a punch_in",
            )

        # R1: punch_in must stay on the record's attendance date
        calc_date, shift_start_dt, shift_end_dt = get_attendance_date_and_shift(
            target_punch_in_ms,
            emp["shift_start"],
            emp["shift_end"],
        )
        if calc_date != date:
            raise HTTPException(
                status_code=422,
                detail=f"punch_in belongs to attendance date {calc_date}, not {date}",
            )

        # Punch out
        if body.punch_out is not None:
            target_punch_out_ms = truncate_to_seconds(body.punch_out)
        else:
            cur_out = record.get("punch_out")
            target_punch_out_ms = int(cur_out.timestamp() * 1000) if isinstance(cur_out, datetime) else cur_out

        if target_punch_out_ms is not None:
            if target_punch_out_ms <= target_punch_in_ms:
                raise HTTPException(
                    status_code=422,
                    detail="punch_out must be strictly after punch_in",
                )
            if target_punch_out_ms > target_punch_in_ms + (24 * 3600 * 1000):
                raise HTTPException(
                    status_code=422,
                    detail="punch_out cannot be more than 24 hours after punch_in",
                )

    # 2. Recompute derived fields (R2 - R5)
    if target_status in ("ABSENT", "LEAVE"):
        new_work_hours = None
        new_late_minutes = 0
        new_overtime_minutes = 0
        new_half_day = False
    else:
        new_late_minutes = compute_late_minutes(target_punch_in_ms, shift_start_dt)
        if target_punch_out_ms is not None:
            new_work_hours = compute_work_hours(target_punch_in_ms, target_punch_out_ms)
            new_overtime_minutes = compute_overtime(target_punch_out_ms, shift_end_dt)
            new_half_day = compute_half_day(new_work_hours)
        else:
            new_work_hours = None
            new_overtime_minutes = 0
            new_half_day = False

    # 3. Detect actual changes
    cur_in = record.get("punch_in")
    cur_in_ms = int(cur_in.timestamp() * 1000) if isinstance(cur_in, datetime) else cur_in

    cur_out = record.get("punch_out")
    cur_out_ms = int(cur_out.timestamp() * 1000) if isinstance(cur_out, datetime) else cur_out

    old_vals = {
        "status": record["status"],
        "punch_in": cur_in_ms,
        "punch_out": cur_out_ms,
        "work_hours": record.get("work_hours"),
        "late_minutes": record.get("late_minutes", 0),
        "overtime_minutes": record.get("overtime_minutes", 0),
        "half_day": record.get("half_day", False),
    }

    new_vals = {
        "status": target_status,
        "punch_in": target_punch_in_ms,
        "punch_out": target_punch_out_ms,
        "work_hours": new_work_hours,
        "late_minutes": new_late_minutes,
        "overtime_minutes": new_overtime_minutes,
        "half_day": new_half_day,
    }

    changes_api = {}
    changes_bson = {}
    for k, v in new_vals.items():
        if v != old_vals[k]:
            changes_api[k] = {"from": old_vals[k], "to": v}
            if k in ("punch_in", "punch_out"):
                from_dt = datetime.fromtimestamp(old_vals[k] / 1000, tz=timezone.utc) if old_vals[k] else None
                to_dt = datetime.fromtimestamp(v / 1000, tz=timezone.utc) if v else None
                changes_bson[k] = {"from": from_dt, "to": to_dt}
            else:
                changes_bson[k] = {"from": old_vals[k], "to": v}

    if not changes_api:
        raise HTTPException(
            status_code=422,
            detail="Request changes nothing",
        )

    # 4. Atomic update with history append and optimistic concurrency control
    now_dt = datetime.now(timezone.utc)
    history_entry = {
        "at": now_dt,
        "by": body.regularized_by,
        "reason": body.reason,
        "changes": changes_bson,
    }

    update_fields = {
        "status": target_status,
        "punch_in": datetime.fromtimestamp(target_punch_in_ms / 1000, tz=timezone.utc) if target_punch_in_ms else None,
        "punch_out": datetime.fromtimestamp(target_punch_out_ms / 1000, tz=timezone.utc) if target_punch_out_ms else None,
        "work_hours": new_work_hours,
        "late_minutes": new_late_minutes,
        "overtime_minutes": new_overtime_minutes,
        "half_day": new_half_day,
    }

    history_len = len(record.get("history", []))
    if "history" in record:
        query = {"_id": record["_id"], "history": {"$size": history_len}}
    else:
        query = {"_id": record["_id"], "history": {"$exists": False}}

    updated = db.attendance_logs.find_one_and_update(
        query,
        {
            "$set": update_fields,
            "$push": {"history": history_entry},
        },
        return_document=ReturnDocument.AFTER,
    )

    if not updated:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Concurrent modification detected on record",
        )

    return serialize_attendance(updated)


# --------------------------------------------------------------------------- #
# Analytics Endpoints (MongoDB Aggregations)
# --------------------------------------------------------------------------- #
def build_employee_monthly_pipeline(emp_code: str, start_date: str, end_date: str) -> List[Dict[str, Any]]:
    return [
        {
            "$match": {
                "emp_code": emp_code,
                "date": {"$gte": start_date, "$lte": end_date},
            }
        },
        {
            "$project": {
                "status": 1,
                "late_minutes": {"$ifNull": ["$late_minutes", 0]},
                "overtime_minutes": {"$ifNull": ["$overtime_minutes", 0]},
                "half_day": {"$ifNull": ["$half_day", False]},
                "dayOfWeek": {
                    "$dayOfWeek": {
                        "$dateFromString": {
                            "dateString": "$date",
                            "format": "%Y-%m-%d",
                        }
                    }
                },
            }
        },
        {
            "$group": {
                "_id": None,
                "present_days": {
                    "$sum": {
                        "$cond": [
                            {
                                "$and": [
                                    {"$in": ["$dayOfWeek", [2, 3, 4, 5, 6]]},  # Mon-Fri
                                    {"$in": ["$status", ["PRESENT", "WFH", "ON_DUTY"]]},
                                ]
                            },
                            {"$cond": ["$half_day", 0.5, 1.0]},
                            0.0,
                        ]
                    }
                },
                "leave_days": {
                    "$sum": {"$cond": [{"$eq": ["$status", "LEAVE"]}, 1, 0]}
                },
                "late_count": {
                    "$sum": {"$cond": [{"$gt": ["$late_minutes", 0]}, 1, 0]}
                },
                "total_late_minutes": {"$sum": "$late_minutes"},
                "total_overtime_minutes": {"$sum": "$overtime_minutes"},
            }
        },
    ]


@app.get("/analytics/employees/{emp_code}/monthly", tags=["analytics"])
def employee_monthly(
    emp_code: str,
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
):
    """
    Monthly attendance summary for one employee backed by MongoDB aggregation.
    """
    emp = db.employees.find_one({"emp_code": emp_code})
    if not emp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")

    year, m_num = map(int, month.split("-"))
    _, last_day = calendar.monthrange(year, m_num)
    start_date = f"{month}-01"
    end_date = f"{month}-{last_day:02d}"

    # R7: Working days calculated from joined_on for mid-month joiners
    eff_start = max(start_date, emp["joined_on"])
    working_days = count_working_days(eff_start, end_date) if emp["joined_on"] <= end_date else 0

    pipeline = build_employee_monthly_pipeline(emp_code, start_date, end_date)
    results = list(db.attendance_logs.aggregate(pipeline))

    if results:
        res = results[0]
        present_days = float(res["present_days"])
        leave_days = int(res["leave_days"])
        late_count = int(res["late_count"])
        total_late = int(res["total_late_minutes"])
        total_ot = int(res["total_overtime_minutes"])
    else:
        present_days = 0.0
        leave_days = 0
        late_count = 0
        total_late = 0
        total_ot = 0

    if working_days > 0:
        att_pct = round_half_up((present_days / working_days) * 100, 2)
    else:
        att_pct = None

    return {
        "emp_code": emp_code,
        "month": month,
        "working_days": working_days,
        "present_days": present_days,
        "leave_days": leave_days,
        "late_count": late_count,
        "total_late_minutes": total_late,
        "total_overtime_minutes": total_ot,
        "attendance_pct": att_pct,
    }


def build_department_summary_pipeline(
    start_date: str, end_date: str, department: Optional[str] = None
) -> List[Dict[str, Any]]:
    pipeline: List[Dict[str, Any]] = [
        {
            "$match": {
                "joined_on": {"$lte": end_date},
                **({"department": department} if department else {}),
            }
        },
        {
            "$lookup": {
                "from": "attendance_logs",
                "let": {"emp": "$emp_code"},
                "pipeline": [
                    {
                        "$match": {
                            "$expr": {
                                "$and": [
                                    {"$eq": ["$emp_code", "$$emp"]},
                                    {"$gte": ["$date", start_date]},
                                    {"$lte": ["$date", end_date]},
                                ]
                            }
                        }
                    },
                    {
                        "$project": {
                            "status": 1,
                            "work_hours": 1,
                            "late_minutes": {"$ifNull": ["$late_minutes", 0]},
                            "half_day": {"$ifNull": ["$half_day", False]},
                            "dayOfWeek": {
                                "$dayOfWeek": {
                                    "$dateFromString": {
                                        "dateString": "$date",
                                        "format": "%Y-%m-%d",
                                    }
                                }
                            },
                        }
                    },
                ],
                "as": "logs",
            }
        },
        {
            "$group": {
                "_id": "$department",
                "headcount": {"$sum": 1},
                "all_logs": {"$push": "$logs"},
            }
        },
        {
            "$project": {
                "department": "$_id",
                "_id": 0,
                "headcount": 1,
                "logs": {
                    "$reduce": {
                        "input": "$all_logs",
                        "initialValue": [],
                        "in": {"$concatArrays": ["$$value", "$$this"]},
                    }
                },
            }
        },
        {
            "$project": {
                "department": 1,
                "headcount": 1,
                "present_days": {
                    "$sum": {
                        "$map": {
                            "input": "$logs",
                            "as": "l",
                            "in": {
                                "$cond": [
                                    {
                                        "$and": [
                                            {"$in": ["$$l.dayOfWeek", [2, 3, 4, 5, 6]]},
                                            {"$in": ["$$l.status", ["PRESENT", "WFH", "ON_DUTY"]]},
                                        ]
                                    },
                                    {"$cond": ["$$l.half_day", 0.5, 1.0]},
                                    0.0,
                                ]
                            },
                        }
                    }
                },
                "late_count": {
                    "$size": {
                        "$filter": {
                            "input": "$logs",
                            "as": "l",
                            "cond": {"$gt": ["$$l.late_minutes", 0]},
                        }
                    }
                },
                "total_late_minutes": {
                    "$sum": {
                        "$map": {
                            "input": "$logs",
                            "as": "l",
                            "in": "$$l.late_minutes",
                        }
                    }
                },
                "leave_count": {
                    "$size": {
                        "$filter": {
                            "input": "$logs",
                            "as": "l",
                            "cond": {"$eq": ["$$l.status", "LEAVE"]},
                        }
                    }
                },
                "on_duty_count": {
                    "$size": {
                        "$filter": {
                            "input": "$logs",
                            "as": "l",
                            "cond": {"$eq": ["$$l.status", "ON_DUTY"]},
                        }
                    }
                },
                "work_hours_list": {
                    "$map": {
                        "input": {
                            "$filter": {
                                "input": "$logs",
                                "as": "l",
                                "cond": {
                                    "$and": [
                                        {"$in": ["$$l.status", ["PRESENT", "WFH", "ON_DUTY"]]},
                                        {"$ne": ["$$l.work_hours", None]},
                                    ]
                                },
                            }
                        },
                        "as": "l",
                        "in": "$$l.work_hours",
                    }
                },
            }
        },
        {
            "$project": {
                "department": 1,
                "headcount": 1,
                "present_days": 1,
                "late_count": 1,
                "total_late_minutes": 1,
                "leave_count": 1,
                "on_duty_count": 1,
                "avg_work_hours": {
                    "$cond": [
                        {"$gt": [{"$size": "$work_hours_list"}, 0]},
                        {"$avg": "$work_hours_list"},
                        None,
                    ]
                },
            }
        },
        {"$sort": {"department": 1}},
    ]
    return pipeline


@app.get("/analytics/departments/summary", tags=["analytics"])
def department_summary(
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    department: Optional[str] = None,
):
    """
    Department summary for a month (cross-collection aggregation).
    Headcount per R9 includes employees with 0 logs and excludes post-period joiners.
    """
    year, m_num = map(int, month.split("-"))
    _, last_day = calendar.monthrange(year, m_num)
    start_date = f"{month}-01"
    end_date = f"{month}-{last_day:02d}"

    pipeline = build_department_summary_pipeline(start_date, end_date, department)
    docs = list(db.employees.aggregate(pipeline))

    items = []
    for d in docs:
        avg_wh = round_half_up(d["avg_work_hours"], 2) if d["avg_work_hours"] is not None else None
        items.append({
            "department": d["department"],
            "headcount": d["headcount"],
            "present_days": round_half_up(d["present_days"], 2),
            "avg_work_hours": avg_wh,
            "late_count": d["late_count"],
            "total_late_minutes": d["total_late_minutes"],
            "leave_count": d["leave_count"],
            "on_duty_count": d["on_duty_count"],
        })

    return {"month": month, "items": items}


def build_late_leaderboard_pipeline(
    start_date: str, end_date: str, limit: int, department: Optional[str] = None
) -> List[Dict[str, Any]]:
    pipeline: List[Dict[str, Any]] = [
        {
            "$match": {
                "date": {"$gte": start_date, "$lte": end_date},
                "late_minutes": {"$gt": 0},
            }
        },
        {
            "$group": {
                "_id": "$emp_code",
                "total_late_minutes": {"$sum": "$late_minutes"},
                "late_count": {"$sum": 1},
            }
        },
        {
            "$match": {
                "total_late_minutes": {"$gt": 0},
            }
        },
        {
            "$lookup": {
                "from": "employees",
                "localField": "_id",
                "foreignField": "emp_code",
                "as": "emp",
            }
        },
        {"$unwind": "$emp"},
    ]

    if department:
        pipeline.append({"$match": {"emp.department": department}})

    pipeline.extend([
        {
            "$setWindowFields": {
                "sortBy": {"total_late_minutes": -1},
                "output": {
                    "rank": {"$rank": {}}
                },
            }
        },
        {
            "$match": {
                "rank": {"$lte": limit}
            }
        },
        {
            "$sort": {
                "total_late_minutes": -1,
                "emp.emp_code": 1,
            }
        },
        {
            "$project": {
                "_id": 0,
                "rank": 1,
                "emp_code": "$emp.emp_code",
                "name": "$emp.name",
                "department": "$emp.department",
                "total_late_minutes": 1,
                "late_count": 1,
            }
        },
    ])
    return pipeline


@app.get("/analytics/leaderboard/late", tags=["analytics"])
def late_leaderboard(
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    limit: int = Query(10, ge=1, le=50),
    department: Optional[str] = None,
):
    """
    Late-comers leaderboard for a month using standard competition ranking ($rank).
    Limit applies after ranking: ties at rank <= limit are all returned.
    """
    year, m_num = map(int, month.split("-"))
    _, last_day = calendar.monthrange(year, m_num)
    start_date = f"{month}-01"
    end_date = f"{month}-{last_day:02d}"

    pipeline = build_late_leaderboard_pipeline(start_date, end_date, limit, department)
    items = list(db.attendance_logs.aggregate(pipeline))

    return {"month": month, "items": items}


def build_department_trend_pipeline(
    department: str,
    from_str: str,
    to_str: str,
    emp_codes: List[str],
) -> List[Dict[str, Any]]:
    from_dt = datetime.strptime(from_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    to_dt = datetime.strptime(to_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    upper_bound = to_dt + timedelta(days=1)

    return [
        {
            "$match": {
                "emp_code": {"$in": emp_codes},
                "date": {"$gte": from_str, "$lte": to_str},
            }
        },
        {
            "$project": {
                "date": 1,
                "status": 1,
                "late_minutes": {"$ifNull": ["$late_minutes", 0]},
                "half_day": {"$ifNull": ["$half_day", False]},
                "date_dt": {
                    "$dateFromString": {
                        "dateString": "$date",
                        "format": "%Y-%m-%d",
                        "timezone": "UTC",
                    }
                },
            }
        },
        {
            "$group": {
                "_id": "$date_dt",
                "present_count": {
                    "$sum": {
                        "$cond": [
                            {"$in": ["$status", ["PRESENT", "WFH", "ON_DUTY"]]},
                            {"$cond": ["$half_day", 0.5, 1.0]},
                            0.0,
                        ]
                    }
                },
                "late_count": {
                    "$sum": {"$cond": [{"$gt": ["$late_minutes", 0]}, 1, 0]}
                },
            }
        },
        {
            "$project": {
                "_id": 0,
                "date_dt": "$_id",
                "present_count": 1,
                "late_count": 1,
            }
        },
        {
            "$densify": {
                "field": "date_dt",
                "range": {
                    "step": 1,
                    "unit": "day",
                    "bounds": [from_dt, upper_bound],
                },
            }
        },
        {
            "$project": {
                "date_dt": 1,
                "date": {
                    "$dateToString": {
                        "date": "$date_dt",
                        "format": "%Y-%m-%d",
                        "timezone": "UTC",
                    }
                },
                "present_count": {"$ifNull": ["$present_count", 0.0]},
                "late_count": {"$ifNull": ["$late_count", 0]},
                "dayOfWeek": {"$dayOfWeek": "$date_dt"},
            }
        },
        {
            "$project": {
                "date_dt": 1,
                "date": 1,
                "present_count": 1,
                "late_count": 1,
                "is_working_day": {"$in": ["$dayOfWeek", [2, 3, 4, 5, 6]]},
            }
        },
        {
            "$lookup": {
                "from": "employees",
                "let": {"current_date": "$date"},
                "pipeline": [
                    {
                        "$match": {
                            "$expr": {
                                "$and": [
                                    {"$eq": ["$department", department]},
                                    {"$lte": ["$joined_on", "$$current_date"]},
                                ]
                            }
                        }
                    },
                    {"$count": "hc"},
                ],
                "as": "hc_doc",
            }
        },
        {
            "$project": {
                "date_dt": 1,
                "date": 1,
                "is_working_day": 1,
                "present_count": 1,
                "late_count": 1,
                "headcount": {"$ifNull": [{"$first": "$hc_doc.hc"}, 0]},
            }
        },
        {
            "$project": {
                "date_dt": 1,
                "date": 1,
                "is_working_day": 1,
                "present_count": 1,
                "late_count": 1,
                "headcount": 1,
                "attendance_rate": {
                    "$cond": [
                        {
                            "$and": [
                                "$is_working_day",
                                {"$gt": ["$headcount", 0]},
                            ]
                        },
                        {"$divide": ["$present_count", "$headcount"]},
                        None,
                    ]
                },
            }
        },
        {
            "$setWindowFields": {
                "sortBy": {"date_dt": 1},
                "output": {
                    "moving_avg_7d": {
                        "$avg": "$attendance_rate",
                        "window": {
                            "documents": [-6, "current"],
                        },
                    }
                },
            }
        },
        {"$sort": {"date": 1}},
        {
            "$project": {
                "_id": 0,
                "date": 1,
                "is_working_day": 1,
                "headcount": 1,
                "present_count": 1,
                "late_count": 1,
                "attendance_rate": 1,
                "moving_avg_7d": 1,
            }
        },
    ]


@app.get("/analytics/departments/{department}/trend", tags=["analytics"])
def department_trend(
    department: str,
    from_date: str = Query(..., alias="from", pattern=r"^\d{4}-\d{2}-\d{2}$"),
    to_date: str = Query(..., alias="to", pattern=r"^\d{4}-\d{2}-\d{2}$"),
):
    """
    Daily attendance trend for a department with gap-filling via $densify and 7-day moving average.
    """
    try:
        f_dt = datetime.strptime(from_date, "%Y-%m-%d").date()
        t_dt = datetime.strptime(to_date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid date format")

    if t_dt < f_dt:
        raise HTTPException(
            status_code=422,
            detail="'to' date cannot be earlier than 'from' date",
        )

    days_count = (t_dt - f_dt).days + 1
    if days_count > 92:
        raise HTTPException(
            status_code=422,
            detail="Date range cannot exceed 92 days",
        )

    # 404 for unknown department (no employees)
    dept_employees = list(db.employees.find({"department": department}, {"emp_code": 1}))
    if not dept_employees:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown department")

    emp_codes = [e["emp_code"] for e in dept_employees]
    pipeline = build_department_trend_pipeline(department, from_date, to_date, emp_codes)
    docs = list(db.attendance_logs.aggregate(pipeline))

    items = []
    for d in docs:
        att_rate = round_half_up(d["attendance_rate"], 4) if d["attendance_rate"] is not None else None
        m_avg = round_half_up(d["moving_avg_7d"], 4) if d["moving_avg_7d"] is not None else None
        items.append({
            "date": d["date"],
            "is_working_day": d["is_working_day"],
            "headcount": d["headcount"],
            "present_count": float(d["present_count"]),
            "late_count": int(d["late_count"]),
            "attendance_rate": att_rate,
            "moving_avg_7d": m_avg,
        })

    return {"department": department, "items": items}


# --------------------------------------------------------------------------- #
# Admin / Explain Endpoint
# --------------------------------------------------------------------------- #
def bson_to_json_dict(obj: Any) -> Any:
    """Helper to convert BSON types to standard JSON encodable structures."""
    return json_util.loads(json_util.dumps(obj))


@app.get("/admin/explain/{endpoint}", tags=["admin"])
def explain_endpoint(
    endpoint: Literal[
        "attendance_list",
        "employee_monthly",
        "department_summary",
        "late_leaderboard",
        "department_trend",
    ],
    emp_code: Optional[str] = None,
    month: Optional[str] = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    department: Optional[str] = None,
    limit: int = Query(10, ge=1, le=50),
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    status_filter: Optional[str] = Query(None, alias="status"),
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """
    Returns raw MongoDB explain executionStats for an endpoint's main query or pipeline.
    """
    if endpoint == "attendance_list":
        if date_from and date_to and date_from > date_to:
            raise HTTPException(status_code=422, detail="date_from > date_to")
        q: Dict[str, Any] = {}
        if emp_code:
            q["emp_code"] = emp_code
        if date_from or date_to:
            q["date"] = {}
            if date_from:
                q["date"]["$gte"] = date_from
            if date_to:
                q["date"]["$lte"] = date_to
        if status_filter:
            q["status"] = status_filter

        cmd = {
            "find": "attendance_logs",
            "filter": q,
            "sort": {"date": -1, "emp_code": 1},
            "skip": (page - 1) * page_size,
            "limit": page_size,
        }
        res = db.command({"explain": cmd, "verbosity": "executionStats"})
        return {
            "endpoint": endpoint,
            "collection": "attendance_logs",
            "explain": bson_to_json_dict(res),
        }

    elif endpoint == "employee_monthly":
        if not emp_code or not month:
            raise HTTPException(status_code=422, detail="emp_code and month are required")
        year, m_num = map(int, month.split("-"))
        _, last_day = calendar.monthrange(year, m_num)
        start_date = f"{month}-01"
        end_date = f"{month}-{last_day:02d}"

        pipeline = build_employee_monthly_pipeline(emp_code, start_date, end_date)
        cmd = {
            "aggregate": "attendance_logs",
            "pipeline": pipeline,
            "cursor": {},
        }
        res = db.command({"explain": cmd, "verbosity": "executionStats"})
        return {
            "endpoint": endpoint,
            "collection": "attendance_logs",
            "explain": bson_to_json_dict(res),
        }

    elif endpoint == "department_summary":
        if not month:
            raise HTTPException(status_code=422, detail="month is required")
        year, m_num = map(int, month.split("-"))
        _, last_day = calendar.monthrange(year, m_num)
        start_date = f"{month}-01"
        end_date = f"{month}-{last_day:02d}"

        pipeline = build_department_summary_pipeline(start_date, end_date, department)
        cmd = {
            "aggregate": "employees",
            "pipeline": pipeline,
            "cursor": {},
        }
        res = db.command({"explain": cmd, "verbosity": "executionStats"})
        return {
            "endpoint": endpoint,
            "collection": "employees",
            "explain": bson_to_json_dict(res),
        }

    elif endpoint == "late_leaderboard":
        if not month:
            raise HTTPException(status_code=422, detail="month is required")
        year, m_num = map(int, month.split("-"))
        _, last_day = calendar.monthrange(year, m_num)
        start_date = f"{month}-01"
        end_date = f"{month}-{last_day:02d}"

        pipeline = build_late_leaderboard_pipeline(start_date, end_date, limit, department)
        cmd = {
            "aggregate": "attendance_logs",
            "pipeline": pipeline,
            "cursor": {},
        }
        res = db.command({"explain": cmd, "verbosity": "executionStats"})
        return {
            "endpoint": endpoint,
            "collection": "attendance_logs",
            "explain": bson_to_json_dict(res),
        }

    elif endpoint == "department_trend":
        if not department or not from_date or not to_date:
            raise HTTPException(status_code=422, detail="department, from, and to are required")
        try:
            f_dt = datetime.strptime(from_date, "%Y-%m-%d").date()
            t_dt = datetime.strptime(to_date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid date format")

        if t_dt < f_dt or ((t_dt - f_dt).days + 1 > 92):
            raise HTTPException(status_code=422, detail="Invalid date range")

        dept_employees = list(db.employees.find({"department": department}, {"emp_code": 1}))
        emp_codes = [e["emp_code"] for e in dept_employees] if dept_employees else ["__NON_EXISTENT__"]

        pipeline = build_department_trend_pipeline(department, from_date, to_date, emp_codes)
        cmd = {
            "aggregate": "attendance_logs",
            "pipeline": pipeline,
            "cursor": {},
        }
        res = db.command({"explain": cmd, "verbosity": "executionStats"})
        return {
            "endpoint": endpoint,
            "collection": "attendance_logs",
            "explain": bson_to_json_dict(res),
        }

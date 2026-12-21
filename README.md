# Employee Attendance & Analytics API

A FastAPI and MongoDB service that records employee shifts, keeps a history of attendance corrections and aggregates monthly reports. The implementation handles overnight shifts, late arrivals and duplicate punches.

[API implementation](app/main.py) · [Indexing and concurrency decisions](DECISIONS.md) · [Starter code review](REVIEW.md)

## A shift at the grace-period boundary

For a shift starting at **09:30 IST**, a 09:40 punch falls within the ten-minute grace period. Try 09:41 on a different workday to see the late flag change. The service counts all 11 minutes from shift start once the grace period expires. The API accepts Unix timestamps in milliseconds and evaluates the shift in Indian Standard Time.

| Rule | Why it matters |
| --- | --- |
| Shift date | An overnight shift can end on the next calendar day. |
| Hours worked | Duration is rounded half-up to two decimal places before the 4.50-hour half-day check. |
| Corrections | A manual change requires a reason and the identity of the person making it. |
| Reports | MongoDB aggregation pipelines compute monthly and departmental results. Query plans are available through `/admin/explain/{endpoint}`. |

## Run locally

Use Python 3.11+ and MongoDB 6.0+ with a dedicated test database. On Windows PowerShell, activate the environment with `.venv\Scripts\Activate.ps1` in place of the second command.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --port 8000
```

The default connection is `mongodb://localhost:27017` and the default database is `attendance_db`. Set `MONGO_URI` and `MONGO_DB` before startup to override them. Startup creates the indexes. Check [database health](http://127.0.0.1:8000/health) and open [Swagger UI](http://127.0.0.1:8000/docs).

## Exercise the API

Use synthetic data in a fresh database. Start with `POST /employees` in Swagger UI.

```json
{
  "emp_code": "EMP1001",
  "name": "Demo Employee",
  "email": "demo@example.org",
  "department": "Engineering",
  "shift_start": "09:30",
  "shift_end": "18:30",
  "joined_on": "2025-01-01"
}
```

1. Repeat the employee request. A duplicate employee code should return **409 Conflict**.
2. Send `{"emp_code":"EMP1001"}` to `POST /attendance/punch-in` and later to `POST /attendance/punch-out`. Omitting `punched_at` uses server time.
3. Inspect `GET /attendance?emp_code=EMP1001`. Use the returned date with `PATCH /attendance/{emp_code}/{date}` to record a correction.
4. Pass the corresponding month as `YYYY-MM` to `GET /analytics/employees/EMP1001/monthly`. Compare it with `GET /analytics/departments/summary` for the same month.

## Review scope

This repository contains the HROne technical assessment. The [review](REVIEW.md) documents failure cases and fixes. The [decision notes](DECISIONS.md) explain the trade-offs behind the implementation. Use fictional employee data for local demonstrations.

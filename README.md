# Employee Attendance & Analytics API

A FastAPI and MongoDB service implementing employee attendance lifecycle tracking, punch-in/punch-out with business rules (R1–R10), manual regularizations with an audit trail, and analytics aggregation pipelines.

## Prerequisites
- Python 3.11+
- MongoDB 6.0+ (Local instance or MongoDB Atlas)

## Setup & Running
```bash
# 1. Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure environment variables (optional, defaults to localhost:27017 and attendance_db)
export MONGO_URI="mongodb://localhost:27017"
export MONGO_DB="attendance_db"

# 4. Start the application
uvicorn app.main:app --port 8000
```

All indexes are created idempotently at application startup during the FastAPI lifespan event.

## Repository Contents
- `app/main.py`: Complete FastAPI application implementation.
- `requirements.txt`: Python package dependencies.
- `REVIEW.md`: Detailed code review of the starter application defects, reproducing scenarios, and fixes.
- `DECISIONS.md`: Architectural decisions, indexing strategy, concurrency design, and scalability notes.
- `README.md`: Project overview and run instructions.

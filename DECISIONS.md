# DECISIONS.md

1. **Indexes.**
   On `employees`, I created `{emp_code: 1}` (unique) to guarantee identity uniqueness and power point lookups, plus `{department: 1, joined_on: 1}` to optimize department filtering and headcount queries. On `attendance_logs`, I created `{emp_code: 1, date: 1}` (unique) to enforce one record per employee/day and prevent duplicate punch races, `{date: -1, emp_code: 1}` to back sorted pagination in `/attendance` without in-memory sorting, `{emp_code: 1, punch_in: -1}` to locate open punches across midnight for punch-out, and `{date: 1, late_minutes: 1}` for the late leaderboard. I considered and rejected an index on `status` alone because low cardinality (5 values) yields poor selectivity and adds unnecessary write overhead.

2. **Punch-in race.**
   Both requests parse the instant, truncate to seconds, and determine the IST attendance date. Instead of check-then-insert, both issue an `insert_one`. The database-level unique index on `(emp_code, date)` guarantees atomic mutual exclusion: one insert commits and returns 201 Created; the concurrent insert raises a `DuplicateKeyError`, which the application catches and converts into HTTP 409 Conflict.

3. **Ties.**
   The leaderboard uses MongoDB's `$rank` window function for standard competition ranking (1, 2, 2, 4). Per the contract, `limit` filters on `rank <= limit`. If two employees tie at the cutoff rank, both are returned (exceeding `limit` total rows), ordered deterministically by `total_late_minutes` descending then `emp_code` ascending.

4. **Headcount.**
   The aggregation pipeline starts from `employees` rather than `attendance_logs`, matching all employees with `joined_on <= end_of_month`. It then performs a `$lookup` to join attendance records. Employees with zero logs preserve their document with an empty logs array (`[]`), accurately contributing 1 to department headcount and 0 to present days.

5. **One thing you would change for 100x data.**
   At 100x volume (millions of records), on-the-fly cross-collection aggregations become expensive. I would maintain an incremental daily/monthly rollup collection updated at punch-out and regularization via change streams or transactional writes, enabling O(1) read latency, and shard `attendance_logs` by `emp_code`.

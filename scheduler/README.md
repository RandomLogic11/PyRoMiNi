# Scheduler Module (`scheduler/`)

## Responsibility & Scope

The `scheduler` module handles **automated periodic tasks** for the Ishmael Guild Management System using `APScheduler`.

### Key Features
1. **Automated 12:00 AM IST Daily Reset (`scheduler/daily_reset.py`)**:
   - Timezone: `Asia/Kolkata` (IST - UTC+5:30)
   - Trigger: `CronTrigger(hour=0, minute=0, second=0)`
   - Purges old daily mob and damage records so fresh daily dungeons can be crawled.

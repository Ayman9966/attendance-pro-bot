# Attendance Pro
Render Background Worker (paid)
Build: pip install -r requirements.txt
Start: python bot.py
Set ATTENDANCE_BOT_TOKEN, ATTENDANCE_ADMIN_ID, ATTENDANCE_WALLET in Environment.
Attach persistent disk at /var/data and set ATTENDANCE_DB_PATH=/var/data/attendance_bot.db.
Stop local bot before deploying. Never commit credentials or employee files.
Local run: python bot.py (with environment variables set).

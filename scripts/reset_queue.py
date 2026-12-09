import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import sqlite3
from farming.repository import init_boss_farming_tables, get_all_enrolled_players

db_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "ishmael.db"))
conn = sqlite3.connect(db_path)
init_boss_farming_tables(conn)
cursor = conn.cursor()

# Set Randomman as #1 in queue
cursor.execute("UPDATE boss_farm_accounts SET registered_at = CURRENT_TIMESTAMP WHERE discord_id = '770622164621721611'")

# Clear registered_at for all other accounts so they queue up FIFO as they register
cursor.execute("UPDATE boss_farm_accounts SET registered_at = NULL WHERE discord_id != '770622164621721611'")

# Delete old configs and presets for other accounts per user request
cursor.execute("DELETE FROM boss_farm_configs WHERE discord_id != '770622164621721611'")
cursor.execute("DELETE FROM boss_farm_presets WHERE discord_id != '770622164621721611'")

conn.commit()

enrolled = get_all_enrolled_players(conn)
print(f"Total enrolled players: {len(enrolled)}")
for idx, p in enumerate(enrolled, 1):
    print(f"{idx}. {p['ign']} ({p['discord_id']}) - Configured: {bool(p.get('boss_settings_json'))}")

conn.close()

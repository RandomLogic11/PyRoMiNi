# HAVOC Bot — Project Memory & System Reference

## 1. Game Overview (Veyra / `demonicscans.org`)
- **Platform**: Browser RPG hosted at `https://demonicscans.org`, authenticated via session cookies (`demon`, `demontemp`, `cf_clearance`) or username/password login (`signin.php`).
- **Guild System**: Guild roster (`guild_members.php`), pending join applications (`guild_applications.php`), guild bank/treasury donations, and guild-wide dungeon & boss events. *(Originally built for Casual AHAB / Guild ID 4; update guild ID, name, Discord guild/channel/role IDs, and branding for HAVOC.)*
- **Timezone & Reset**: Game/guild schedule is anchored to **IST (`UTC+05:30`)**.

### Guild Dungeons (Daily Cycle)
- **Three Dungeon Tiers**:
  1. **Normal Dungeon (ND)** — *Shadowbridge Warrens*: Locations `1–5`, capped around `Gribble Junk-Magus` (15 Gribbles).
  2. **Hard Dungeon (HD)** — *Castle of the Fallen Prince*: Locations `6–10` (`4` mini-bosses: *The Goblin Royal Vizier*, *Vorrak the Bloodbound Berserker*, *Grimgrowl the Chimera*, *Drazhul The Broken Crown*, plus Hard Dungeon Boss *Khaal Sovereign of the Shattered Bloodline* at location `10`).
  3. **Cube Dungeon (CD)** — *Polyhedral Crucible*:
     - **PvE Sections**: *Gate Prism* (Node 2 / loc 11), *Ash Lane* (Node 3 / loc 12), *Crown Lens* (Node 10 / loc 13).
     - **PvP Arena**: Section 1 (Node 7) and Section 2 (Node 8) — players join 4-slot PvP matches on a cooldown (`2h` between joins, default `4` match limit per section).
     - **Cube Dungeon Boss (CDB)**: *The Polyhedral Apex* at Node 12 / loc 14.
- **Weekly Dungeon Open Schedule (IST)**:
  - **Mon**: `06:00` | **Tue**: `10:00` | **Wed**: `14:00` | **Thu**: `18:00` | **Fri**: `22:00` | **Sat**: `20:30` | **Sun**: `17:30` (*Sunday Fast Run — ND Gribbs only, skip HD & CD*).
- **Default Dungeon Multipliers**:
  - **ND**: `1.5x` | **HD**: `5x` | **CD**: `3x` (*Cataclysm Tier 5*)
- **Pre-FFA vs FFA**:
  - **Mon–Sat**:
    - **CD PvE FFA**: `+3h` after opening.
    - **ND Gribbs & HD Minis FFA**: `+6h` after opening (strike check `-10m` before FFA).
    - **HDB & CDB FFA**: `+12h` after opening (strike check `-10m` before FFA).
  - **Sun (`17:30 IST` Fast Run)**: Only **ND Gribbs** strike check (`-10m` before FFA, `23:20`) & FFA (`+6h` after opening, `23:30`); HD & CD skipped.
- **HAVOC Damage Caps & Strike Rules (No Fine System / No Minor-Major)**:
  - **Normal Dungeon (ND — Gribbs / *Gribble Junk-Magus*)**: `10M` (`10,000,000`)
  - **Hard Dungeon (HD — All 5 bosses: HD Minis & HDB evaluated separately)**: `7B` (`7,000,000,000`)
  - **Cube Dungeon (CD — Only CDB / *The Polyhedral Apex*, no CD PvE strike)**: `1.5B` (`1,500,000,000`)
  - **No Minor/Major & No Fines**: HAVOC does not use a fine system or minor/major tiers — strike reports only list linked `<@discord_id>` or unlinked hyperlinked in-game names who exceeded the cap (without exceeded-damage brackets).

### Wave Bosses & World Spawns
- **Wave Boss Categories** (tracked by live Boss Radar):
  - **Old / Starter Waves**: *Oceanus*, *Old Poseidon*, etc.
  - **Baron & Generals**: *Baron Drakzareth*, *General Skarn*, *General Vessir*, *General Hrazz* (Phase 2 opens at `05:00 AM` / `05:00 PM IST`).
  - **Olympus Heralds** (Waves 10–17): *Pan* (Hermes), *Orion* (Artemis), *Triton* (Poseidon), *Deimos* (Ares), *Asclepius* (Apollo), *Nike* (Athena), *Nemesis* (Hera), *Aeolus* (Zeus).
  - **Olympus Gods**: *Hermes*, *Artemis*, *Poseidon*, *Ares*, *Apollo*, *Athena*, *Hera*, *Zeus* (Phase 2 involves a PvP duel room before Phase 3 PvE unlocks).

### Colosseum
- In-game team PvP / tournament mode with LFG queue, team creation/joining/management, member slots, and automated status/announcement embeds in Discord.

---

## 2. Scope of HAVOC Bot (No Auto-Farming)
This project excludes **Boss Farming**, **Quests Farming**, and **Dungeon Farming** automation engines. It focuses on:
1. **Live Boss Radar & Wave Alerts** (pinging roles on boss spawns/deaths/phase changes)
2. **Dungeon Crawling, Strike Evaluation & Fine Management** (ND, HD, CD rule enforcement)
3. **Colosseum LFG & Team Management**
4. **Centralized Player Linking, Registration & Guild Applications**
5. **Guild Roster Sync, Treasury Monitoring & Automated Daily IST Reset**

---

## 3. Copied Modules & What Each File Does

### Entry Point & Config
- `main.py` — Bootstraps logging, `GuildSession` HTTP transport, SQLite schema initialization, `DailyResetScheduler`, startup guild roster crawl, and the Discord bot (`discord_bot/bot.py`). Enforces single-instance lock.
- `core/config.py` & `core/logging_setup.py` — Loads `config.yaml` + `.env` secrets (`DISCORD_BOT_TOKEN`, DB path, HTTP timeout/UA, encryption key) and configures rotating file/console logging (`logs/app.log`).
- `config.yaml`, `config.example.yaml`, `.env.example`, `requirements.txt` — Runtime config, environment template, and Python dependencies (`discord.py`, `beautifulsoup4`, `requests`, `pyyaml`, `cryptography`, `apscheduler`/async helpers).

### Auth & HTTP Transport
- `auth/session.py` — `GuildSession` wrapper around `requests.Session` managing target-site cookies (`demon`, `demontemp`, `cf_clearance`), `User-Agent`, SSL handling, and HTTP GET/POST helpers with retry/timeout support.

### Database (`database/`)
- `database/connection.py` — SQLite connection helper (`WAL` mode, `timeout=30.0`, row factory).
- `database/schema.py` — Creates core tables: `players`, `mobs`, `damage_records`, `strikes`, `nd_strikes`, `hd_strikes`, `cd_strikes`, `nd_pre6pm_hits`, `daily_fine_summaries`, `treasury_donations`, `guild_applications`, `roster_departures`, `system_metadata`.
- `database/repository.py` — CRUD helpers for guild roster (`players` with `pid`, `player_name`, `level`, `player_class`, `discord_id`, `in_guild`), dungeon damage records, strike/fine history, departures, treasury logs, and metadata.
- `database/colosseum_repository.py` — Schema & CRUD for `colosseum_lfg`, `colosseum_teams`, `colosseum_team_members`, and `colosseum_config`.

### Crawlers & Dungeon Parsing (`crawler/`, `dungeon/`)
- `crawler/pipeline.py` — Crawls `guild_members.php` to sync member IGNs, PIDs, levels, classes, and departures (`roster_departures`), plus coordinates dungeon instance crawling.
- `crawler/applications.py` — Polls `guild_applications.php` for pending guild join requests so Discord officers can review/approve/reject them.
- `crawler/ffa_monitor.py` — Tracks dungeon open timestamps and `+6h` FFA windows so strike evaluators know whether hits occurred pre-FFA or post-FFA.
- `crawler/treasury.py` — Monitors guild treasury donation pages/records (`treasury_donations`) to track fine payments and clear/reconcile member fines.
- `dungeon/models.py` & `dungeon/parser.py` — HTML parsers (`BeautifulSoup`) and data models for `guild_dungeon.php`, `guild_dungeon_location.php`, `battle.php`, mob HP/damage leaderboards, and dungeon type classification (`ND`, `HD`, `CD`).

### Strikes & Fine Enforcement (`strike/`)
- `strike/manager.py` — Orchestrates post-dungeon evaluation runs across ND, HD, and CD evaluators and persists strike records.
- `strike/nd_evaluator.py` — Evaluates Normal Dungeon hits/damage against guild rules (e.g., pre-FFA damage limits / `nd_pre6pm_hits` / `nd_strikes`).
- `strike/hd_evaluator.py` — Evaluates Hard Dungeon mini-boss & Khaal damage caps and over-damage/rule violations (`hd_strikes`).
- `strike/cd_evaluator.py` — Evaluates Cube Dungeon damage/participation rules (`cd_strikes`).
- `strike/fine_manager.py` — Computes daily/cumulative fines (`daily_fine_summaries`), posts fine summaries/notifications to Discord, and tracks payment status against `treasury_donations`.

### Automated Scheduling (`scheduler/`)
- `scheduler/daily_reset.py` — Automated IST scheduler handling daily reset tasks, scheduled dungeon/roster crawls, fine/strike catch-up checks, and maintenance windows.

### Discord Bot & Cogs (`discord_bot/`)
- `discord_bot/bot.py` — Core `commands.Bot` setup, slash command syncing, persistent view registration, guild member/role helpers, strike/fine/application/leaderboard views & channels, and background task orchestration. *(Note: remove imports/registration for `quests` and `dungeon_farming` cogs, and strip farming-only views from `boss_farming.py` when adapting for HAVOC.)*
- `discord_bot/cogs/registration.py` — Centralized **Account Linking & Registration Hub**: Discord-to-Veyra player linking, cookie/credential submission modals, alt account linking, and automatic Discord member role assignment.
- `discord_bot/cogs/colosseum.py` — **Colosseum Hub & Commands**: LFG matchmaking queue, team formation/roster views, invite/leave flows, and persistent hub embeds.
- `discord_bot/cogs/boss_farming.py` — Included specifically for **Boss Radar (`build_boss_radar_embed`, live wave/god/baron/general spawn scanning, and `#wave-alerts` role pings)**; strip out the auto-farming scheduler, combat engine, presets, and event grinder parts for HAVOC.

### Utility Scripts & Assets
- `scripts/reset_queue.py` — Utility script for resetting queue/metadata state when needed.
- `assets/` — Embed thumbnail/banner images (`dungeon_crest.jpg`, `hd_minis_collage.png`).

---

## 4. Setup Checklist for New HAVOC Bot
1. Update **Guild ID / Name / Branding** (`Casual AHAB` / `Guild ID 4` → HAVOC's guild ID & name) in crawlers, parsers, and embed footers.
2. Replace hardcoded **Discord Guild ID, Channel IDs, Role IDs, and Custom Emoji IDs** across `config.yaml`, `discord_bot/bot.py`, and cogs.
3. Strip `QuestsCog`, `DungeonFarmingCog`, and the combat/farming scheduler from `discord_bot/bot.py` and `discord_bot/cogs/boss_farming.py`, keeping only **Boss Radar + `#wave-alerts` pings**.
4. Create a fresh `.env` (from `.env.example`) with the new HAVOC Discord bot token and target-site credentials/cookies, and start with a clean `data/ishmael.db` (or renamed DB path in `config.yaml`).
# Nexus-Flow

An offline-first, migraine-safe AuDHD focus, reminder, location-memory, and AI workspace for desktop, built around a single Universal Command Bar.

## Repository Scope (Laptop Edition)

This repository tracks the modular desktop files only:

- `config.py`
- `db.py`
- `ai_engine.py`
- `nexus_flow.py`
- `static/dashboard.html`
- `static/sw.js`

Local runtime data (`nexus_flow_data/`), Python caches (`__pycache__/`), and Android/mobile wrapper files (`static/mobile.html`, `NexusFlowAndroid/`) are intentionally excluded.

## Key Features

- **Universal Command Bar:** Consolidates tasks, reminders, location memory, notes, parked thoughts, and AI queries into one input (`Ctrl+Alt+Space`, `Ctrl+K`, or `Ctrl+N`).
- **Bilingual Intent & Time Parsing:** Handles English and Roman-Urdu reminders, relative offsets, weekdays, recurrence, tags (`Study`, `Project`, `Personal`), location facts/lookups, and math expressions.
- **Hybrid Sync & Backup:** Local-first persistence with two-way Firebase Realtime Database sync (`sync_state.json`), optional `ntfy.sh` alerts, and JSON export/import.
- **AuDHD Focus & No-Shame Flow:** Conic-gradient focus timer with 2-minute starter breakdowns, 75-minute hyperfocus check-ins, energy-based task tucking (`Low` / `Okay` / `High`), expandable drawers, undo snackbar, and `+1h` overdue snooze.
- **Procedural Audio & Themes:** Web Audio API brown/pink noise and rain synthesis, completion chimes, 10 low-glare themes, and layout/zoom controls.
- **Local + Web AI:** Supports local Ollama models (`http://127.0.0.1:11434`) alongside Wikipedia and dictionary lookups with offline fallbacks.

## Quick Start

```powershell
python nexus_flow.py

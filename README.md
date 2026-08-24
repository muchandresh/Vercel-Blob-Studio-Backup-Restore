# 🗄️ Vercel Blob Studio (Web UI)

A modern, standalone, zero-dependency web dashboard for **Backing up** and **Restoring** Vercel Blob Storage.

---

## 🚀 How to Run

Launch the dashboard in your default browser with:

```bash
./start_ui.sh
```
*or*
```bash
python3 app.py
```

The app will start at **`http://localhost:5000`**.

---

## ✨ Features & Interface

### 1. 📦 Backup Tab
- **Direct Token Input & Validation**: Enter/paste your Vercel Blob Read/Write token directly in the UI. Click **"Test Token"** to verify connection instantly.
- **Format Options**:
  - 🗜️ **Single ZIP Archive** (`.zip` with manifest.json)
  - 📁 **Individual Files** (Extracted directory tree)
  - 🗂️ **Both** (Folder + ZIP archive)
- **Save Location Selector**: Click **"Browse..."** to visually choose where to save the backup on your computer.
- **Advanced Options**: Parallel worker threads (1–32), prefix/subfolder filter, incremental sync toggle (skip unchanged files), and dry-run simulation.

---

### 2. ♻️ Restore Tab
- **Destination Token**: Enter target store token.
- **Detected Backups**: Shows all backups found on your system in an interactive card list — click any card to select.
- **Custom Location / Browse**: Pick any `.zip` file or folder on your system.
- **Restore Settings**: Target subfolder prefix, concurrency threads, safe resume (skip identical files), random suffix toggle, and optional clean store wipe.

---

### 3. 📊 Live Process Monitor
- **Real-Time Progress Bar** (% completed).
- **Metric Cards**: Transferred data (`MB / Total MB`), Files count, Live transfer speed (`MB/s`), and Dynamic ETA.
- **Current File Indicator**: Real-time ticker showing the active asset being downloaded/uploaded.
- **Live Terminal Console**: Color-coded logs with auto-scroll and clear features.
- **Cancel Button**: Abort any running operation immediately.

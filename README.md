# 🗄️ Storage Studio (Web UI) &bull; Vercel Blob &amp; Railway S3

A modern, standalone, zero-dependency web dashboard for **Backing up**, **Restoring**, and **Migrating** between **Vercel Blob Storage** and **Railway Bucket (S3-Compatible Object Storage)**.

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

The app will start at **`http://localhost:5000`** with zero external dependencies (pure Python 3 standard library).

---

## ✨ Features & Capabilities

### 1. 🚀 Direct Cloud-to-Cloud Migration Tab
* **In-Memory Cloud Pipeline**: Stream assets directly between clouds without storing temporary files on local disk.
* **Supported Routes**:
  * ▲ **Vercel Blob ➔ Railway Bucket (S3)**
  * 🚂 **Railway Bucket (S3) ➔ Vercel Blob**
  * 🔄 **Railway S3 ➔ Railway S3** (Sync between staging & production buckets)
* **🔄 Configurable Sync Strategies**:
  * 🌟 **Smart Sync (Incremental)**: Compares destination catalog and only transfers **new files** or **modified files** (different sizes). Completely skips identical files already up-to-date in destination.
  * ⏭️ **Skip If Present**: Never overwrites existing destination paths.
  * 🔁 **Overwrite Everything**: Force re-transfers all files.
* **Pre-Migration Dry Run**: Full breakdown of files to transfer, update, or skip before executing.

---

### 2. 📦 Backup Tab
* **Multi-Provider Support**: Choose between **Vercel Blob** and **Railway Bucket (S3)**.
* **Instant Connection Testing**: Validate Vercel tokens or Railway S3 credentials with one click.
* **Format Options**:
  * 🗜️ **Single ZIP Archive** (`.zip` with manifest metadata)
  * 📁 **Individual Files** (Extracted folder directory tree)
  * 🗂️ **Both** (Folder + ZIP archive)
* **Visual Path Selector**: Click **"Browse..."** to choose destination folders on your system.
* **Incremental Backup**: Skip unchanged local files so only new/modified remote assets are downloaded.

---

### 3. ♻️ Restore Tab
* **Multi-Destination Support**: Restore local backups into either **Vercel Blob** or **Railway S3 Bucket**.
* **Detected Backups List**: Automatically scans and displays local backups with file counts and sizes.
* **Restore Controls**:
  * Target subfolder prefix prepending
  * Filter source files by prefix
  * Smart incremental resume (skips already identical files in remote store)
  * Random hash suffix toggle (for Vercel Blob)
  * Optional clean store wipe before restoration
  * Dry-run simulation

---

### 4. 📊 Live Process Monitor
* **Real-Time Progress Bar** with completion percentage.
* **Live Telemetry Cards**: Transferred data (`MB / Total MB`), files status (`completed / total (skipped)`), bandwidth speed (`MB/s`), and dynamic ETA.
* **Active File Ticker**: Displays the exact file currently being transferred.
* **Integrated Terminal Console**: Color-coded logs with auto-scroll and clear functionality.
* **Cancel Button**: Instant abort for any running background worker.

---

## 🚂 Railway S3 Bucket Configuration

To connect to your Railway S3 Bucket, use the environment variables provided in your Railway project dashboard:

| Field | Railway Environment Variable | Example |
| :--- | :--- | :--- |
| **Endpoint URL** | `AWS_ENDPOINT_URL_S3` | `https://storage.railway.app` or `https://fly.storage.tigris.dev` |
| **Bucket Name** | `BUCKET_NAME` | `my-railway-bucket` |
| **Access Key ID** | `AWS_ACCESS_KEY_ID` | `tid_...` |
| **Secret Access Key** | `AWS_SECRET_ACCESS_KEY` | `tsec_...` |
| **Region** | `AWS_REGION` | `auto` (or `us-east-1`) |

Credentials are automatically saved in your browser (`localStorage`) for quick access.

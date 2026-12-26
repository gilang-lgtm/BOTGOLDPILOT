# GOLDPILOT Backend VPS (Siap Push ke GitHub & Deploy di Helipod)

Folder ini **khusus backend API + WebSocket** yang sudah dirapikan agar bisa langsung di-push ke repository GitHub dan dihubungkan ke **Helipod** (mendukung auto-detect `Dockerfile`, `Procfile`, maupun `requirements.txt`).

---

## 1. Push Folder Ini ke GitHub

Masuk ke dalam folder `backendvps` lalu push ke repository GitHub baru Anda:

```bash
cd backendvps
git init
git add .
git commit -m "Deploy GOLDPILOT backend VPS"
git branch -M main
git remote add origin https://github.com/USERNAME_ANDA/goldpilot-backend.git
git push -u origin main
```

---

## 2. Konfigurasi di Panel Helipod

1. Hubungkan repository GitHub `goldpilot-backend` di Helipod.
2. Pengaturan build/start:
   - **Build:** Otomatis terdeteksi dari `Dockerfile` *(atau `requirements.txt` jika pakai Nixpacks/Buildpack)*.
   - **Start Command:** `uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1` *(sudah terisi di `Procfile` & `Dockerfile`)*.
   - **Port:** `8000` (atau sesuai env `PORT` otomatis dari Helipod).
   - **Health Check Path:** `/api/health`
   - **Persistent Storage / Volume (disarankan):** mount ke `/app/backend/data` supaya database SQLite (akun, jurnal, strategi, riwayat trade) tidak ter-reset saat redeploy.
3. Isi **Environment Variables** di Helipod (lihat contoh lengkap di `.env.example`):
   ```env
   JWT_SECRET=isi-acak-panjang-minimal-32-karakter
   ADMIN_USERNAME=admin
   ADMIN_PASSWORD=PasswordKuatAnda123!
   CORS_ORIGINS=https://goldpilot.my.id,http://goldpilot.my.id
   SEED_DEMO_DATA=false
   MT5_MODE=bridge
   MT5_BRIDGE_TOKEN=token-rahasia-bridge-2026
   ```
4. Setelah deploy selesai, uji buka di browser:
   ```text
   https://URL-HELIPOD-ANDA/api/health
   ```
   Harus tampil JSON `{"ok": true, ...}`.

---

## 3. Hubungkan Web Hosting (`goldpilot.my.id`) ke Helipod

Di halaman login `goldpilot.my.id`, isi kolom **URL Backend VPS** dengan URL Helipod Anda (contoh: `https://api.goldpilot.my.id` atau URL default dari Helipod), **atau** set permanen di `index.html`:

```html
<script>
  window.GOLDPILOT_CONFIG = {
    API_URL: "https://URL-HELIPOD-ANDA"
  };
</script>
```

> **Catatan SSL:** Pastikan jika `goldpilot.my.id` memakai `https://`, URL Helipod juga memakai `https://` (Helipod umumnya sudah HTTPS otomatis).

---

## 4. Hubungkan MetaTrader 5 (Windows) ke Helipod

Di komputer/VPS Windows tempat MetaTrader 5 aktif, cukup taruh file `backend/mt5_bridge.py`, `backend/mt5_bridge.env`, dan `backend/requirements-mt5-bridge.txt`, lalu isi `backend/mt5_bridge.env`:

```env
VPS_WS_URL=wss://URL-HELIPOD-ANDA/ws/mt5
MT5_BRIDGE_TOKEN=token-rahasia-bridge-2026
MT5_SYMBOL_XAU=XAUUSD
MT5_SYMBOL_BTC=BTCUSD
```

Lalu jalankan:
```powershell
pip install -r backend\requirements-mt5-bridge.txt
python backend\mt5_bridge.py
```

Status di dashboard `goldpilot.my.id` akan otomatis berubah menjadi **`MT5 LIVE WS`** berwarna hijau!

# FreshRoute — IoT Communication Website (FR-01)

A responsive, functional prototype dashboard for FreshRoute shipment monitoring.

This build uses a **dependency-free website** + **FastAPI IoT gateway** with SQLite storage,
HTTP ingestion, optional MQTT subscription, and WebSocket notifications.

## Quick preview (no backend)

Open `index.html` in a browser. The dashboard automatically starts in **Demo Mode** with
clearly marked simulated shipment data. For best results (CSS/JS loading and future API use),
serve it using the included FastAPI gateway.

## Start the real communication gateway

1. Open a terminal in this extracted project folder.
2. Install requirements:
   ```bash
   python -m pip install -r server/requirements.txt
   ```
3. Set separate device/admin keys in the environment (examples only):
   **Windows PowerShell**
   ```powershell
   $env:FR_DEVICE_KEY = "replace-with-a-long-random-device-secret"
   $env:FR_ADMIN_KEY = "replace-with-a-long-random-admin-secret"
   python -m uvicorn server.app:app --host 127.0.0.1 --port 8000
   ```
   **Linux/macOS**
   ```bash
   export FR_DEVICE_KEY='replace-with-a-long-random-device-secret'
   export FR_ADMIN_KEY='replace-with-a-long-random-admin-secret'
   python -m uvicorn server.app:app --host 127.0.0.1 --port 8000
   ```
4. Open http://127.0.0.1:8000
5. Click **New shipment** → **Connect hardware** → **Live Mode**.
6. Register a shipment with your admin key (e.g. `FR-JOS-LAG-001`, device `FR01-0001`).
7. Set the **ESP32 device key** in the firmware and the backend.

## Test without actual sensors

After registering shipment `FR-JOS-LAG-001` and device `FR01-0001`:

```bash
curl -X POST http://127.0.0.1:8000/api/ingest \
  -H 'Content-Type: application/json' \
  -H 'X-Device-Key: replace-with-a-long-random-device-secret' \
  -d '{"shipment_id":"FR-JOS-LAG-001","device_id":"FR01-0001","ts":"2026-11-24T18:00:00Z","temp_c":16.5,"humidity_rh":92,"record_no":1}'
```

Use current ISO UTC timestamps in real tests. Sample example above uses an example timestamp.

The backend persists telemetry in `server/data/freshroute.sqlite3`, generates threshold alerts,
and tells browsers to refresh via `/ws`.

## MQTT ingestion (optional)

The MQTT bridge subscribes to `freshroute/v1/shipments/+/telemetry`.

```bash
export FR_MQTT_HOST='your-mqtt-broker.example'
export FR_MQTT_PORT='8883'
export FR_MQTT_TLS='1'
export FR_MQTT_USER='gateway-user'
export FR_MQTT_PASSWORD='gateway-password'
python -m uvicorn server.app:app --host 127.0.0.1 --port 8000
```

Configure broker ACLs so each physical device can publish only to its own topic.
For real cellular travel, a SIM7600 needs a carrier-board-specific power supply, antennas,
APN configuration, serial wiring and firmware, then can publish to MQTT or post HTTPS.
**The included Arduino sketch demonstrates Wi-Fi/HTTPS upload, not completed SIM7600 cellular firmware.**

## Realistic prototype limitations

- This is a local development platform, not a production-secure hosted service.
- Device and admin access use shared API keys for prototype convenience. Use unique per-device
  credentials, JWT sessions/roles, proper TLS termination and authenticated WebSocket before launch.
- The crop thresholds are illustrative; they are not certified freshness/food-safety limits.
- The app identifies environmental excursions, **not guaranteed spoilage predictions**.
- The ESP32 sketch requires real hardware, sensor calibration and transport testing.
- The device's timestamp must be synchronized (NTP/RTC); no unsynchronized times should be sent as real UTC.
- Offline SD buffering, retry acknowledgments and authenticated cellular connectivity are
  next-stage enhancements, not falsely marked finished.
- The website does not cool, preserve, or physically protect produce by itself.

## Project files

- `index.html`: fully responsive dashboard
- `assets/styles.css`: design system/layout
- `assets/app.js`: dashboard interactions, demo/live switching, websocket updates
- `server/app.py`: authenticated ingestion, SQLite, alerts, WebSocket, optional MQTT
- `firmware/FR01_WiFi_HTTP.ino`: ESP32 + SHT31 Wi-Fi publisher
- `docs/ARCHITECTURE.md`: deployment flow and data model
- `screenshots/`: actual browser preview

## ESP32 on the same Wi-Fi network as your computer

To reach the gateway from the ESP32, it must listen on a LAN address, **not only localhost**.
Use this on a trusted private network after setting strong API keys:

```bash
python -m uvicorn server.app:app --host 0.0.0.0 --port 8000
```

Use your computer LAN IP (for example `192.168.1.50`) in the Arduino sketch; update your
firewall to allow the device connection. Never expose this prototype directly on the Internet.

Open the web dashboard using `http://<your-PC-LAN-IP>:8000` (or localhost on the PC).


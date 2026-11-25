/**
 * FreshRoute FR-01 | ESP32 + SHT31 > FastAPI gateway (LAN-only first prototype).
 * Libraries: Adafruit SHT31, ArduinoJson 6 or compatible, ESP32 board support.
 * Connect SHT31 VIN to 3.3V, GND to GND, SDA GPIO21, SCL GPIO22.
 * Do NOT put the sensor inside a hot electronics cavity: use an external ventilated pod.
 * The FR01 LTE/SIM7600 path is separate and not implemented here.
 */
#include <WiFi.h>
#include <HTTPClient.h>
#include <Wire.h>
#include <time.h>
#include <Preferences.h>
#include <Adafruit_SHT31.h>
#include <ArduinoJson.h>

const char *WIFI_SSID = "YOUR_WIFI_SSID";
const char *WIFI_PASS = "YOUR_WIFI_PASSWORD";
// Replace with your PC's LAN IP, not 127.0.0.1 (which means the ESP32 itself).
const char *GATEWAY_URL = "http://192.168.1.50:8000/api/ingest";
const char *DEVICE_KEY = "replace-with-a-long-random-device-secret";
const char *DEVICE_ID = "FR01-0001";
const char *SHIPMENT_ID = "FR-JOS-LAG-001";
const unsigned long SAMPLE_INTERVAL_MS = 30000UL;

Adafruit_SHT31 sht31 = Adafruit_SHT31();
Preferences nvs;
uint32_t recordNo = 0;
unsigned long lastSample = 0;
bool sensorReady = false;

void wifiConnect() {
  if (WiFi.status() == WL_CONNECTED) return;
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  const unsigned long started = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - started < 12000UL) delay(200);
  if (WiFi.status() == WL_CONNECTED) configTime(0, 0, "pool.ntp.org", "time.google.com");
}

bool utcIso(char *buf, size_t len) {
  time_t now = time(nullptr);
  if (now < 1700000000) return false; // Refuse misleading unsynchronized timestamps.
  struct tm utc;
  gmtime_r(&now, &utc);
  return strftime(buf, len, "%Y-%m-%dT%H:%M:%SZ", &utc) > 0;
}

void sendTelemetry() {
  if (!sensorReady) { Serial.println("SHT31 unavailable"); return; }
  const float temp = sht31.readTemperature();
  const float humidity = sht31.readHumidity();
  if (isnan(temp) || isnan(humidity)) { Serial.println("Sensor invalid reading"); return; }
  wifiConnect();
  if (WiFi.status() != WL_CONNECTED) { Serial.println("Wi-Fi offline: no upload (add SD spool in field version)"); return; }

  char iso[25];
  if (!utcIso(iso,sizeof(iso))) { Serial.println("NTP not yet synchronized"); return; }

  // Increment persisted sequence number to support duplicate detection across reboots.
  recordNo++;
  nvs.putUInt("seq",recordNo);
  StaticJsonDocument<512> data;
  data["device_id"] = DEVICE_ID;
  data["shipment_id"] = SHIPMENT_ID;
  data["ts"] = iso;
  data["temp_c"] = temp;
  data["humidity_rh"] = humidity;
  data["shock_event"] = false;
  data["door_open"] = false;
  data["record_no"] = recordNo;
  data["rssi"] = WiFi.RSSI();
  String body; serializeJson(data,body);

  // HTTP is appropriate only for trusted local testing.
  // For public/remote deployments use HTTPS with certificate verification or MQTT TLS.
  WiFiClient client;
  HTTPClient http;
  http.begin(client,GATEWAY_URL);
  http.addHeader("Content-Type","application/json");
  http.addHeader("X-Device-Key",DEVICE_KEY);
  http.setTimeout(5000);
  int code = http.POST(body);
  Serial.printf("FreshRoute upload HTTP %d, temp=%.2f C, rh=%.2f %%\n",code,temp,humidity);
  http.end();
}

void setup() {
  Serial.begin(115200);
  Wire.begin(21,22);
  sensorReady=sht31.begin(0x44);
  nvs.begin("freshroute",false);
  recordNo=nvs.getUInt("seq",0);
  wifiConnect();
  Serial.println("FreshRoute FR-01 monitoring node started");
}

void loop() {
  if (!lastSample || millis()-lastSample>=SAMPLE_INTERVAL_MS) {
    lastSample=millis();
    sendTelemetry();
  }
  delay(100);
}

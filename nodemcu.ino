// NodeMCU ESP8266: soil moisture (A0) + DHT11 (D4) + pump relay (D1)
// Sends readings to the decision engine over WiFi, runs the pump for the ml it returns.
// Libraries (Library Manager): "DHT sensor library" + "Adafruit Unified Sensor", "ArduinoJson" (v6)

#include <ESP8266WiFi.h>
#include <ESP8266HTTPClient.h>
#include <WiFiClient.h>
#include <ArduinoJson.h>
#include <DHT.h>

const char* WIFI_SSID = "YOUR_WIFI";
const char* WIFI_PASS = "YOUR_PASSWORD";
const char* SERVER_URL = "http://192.168.1.50:5000/reading";  // your PC's IP running engine.py --serve

const int SOIL_PIN = A0;
const int PUMP_PIN = D1;
const bool RELAY_ACTIVE_HIGH = true;       // false if your relay turns ON with LOW
const float PUMP_ML_PER_SEC = 33.0;        // measure: pump into a measuring cup for 10 s, divide by 10
const int MAX_PUMP_SECONDS = 60;           // safety cap

DHT dht(D4, DHT11);
unsigned long nextCheckMs = 0;

void pump(bool on) { digitalWrite(PUMP_PIN, (on == RELAY_ACTIVE_HIGH) ? HIGH : LOW); }

void setup() {
  Serial.begin(115200);
  pinMode(PUMP_PIN, OUTPUT);
  pump(false);
  dht.begin();
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  while (WiFi.status() != WL_CONNECTED) { delay(500); Serial.print("."); }
  Serial.println("\nWiFi connected");
}

void loop() {
  if (millis() < nextCheckMs) return;
  nextCheckMs = millis() + 60000UL;  // default: check again in 60 s if the server is unreachable

  int raw = analogRead(SOIL_PIN);
  float t = dht.readTemperature();
  float h = dht.readHumidity();

  StaticJsonDocument<200> body;
  body["soil_raw"] = raw;
  if (!isnan(t)) body["temp_c"] = t;        // missing keys -> server uses neutral defaults
  if (!isnan(h)) body["humidity"] = h;
  String payload;
  serializeJson(body, payload);

  WiFiClient client;
  HTTPClient http;
  http.begin(client, SERVER_URL);
  http.addHeader("Content-Type", "application/json");
  int code = http.POST(payload);

  if (code == 200) {
    StaticJsonDocument<768> res;
    if (!deserializeJson(res, http.getString())) {
      const char* decision = res["decision"];
      float ml = res["recommended_water_ml"] | 0.0;
      int nextMin = res["next_check_minutes"] | 60;
      Serial.printf("raw=%d decision=%s ml=%.0f next=%dmin\n", raw, decision, ml, nextMin);

      if (String(decision) == "IRRIGATE" && ml > 0) {
        int sec = constrain((int)(ml / PUMP_ML_PER_SEC), 1, MAX_PUMP_SECONDS);
        pump(true);
        delay(sec * 1000UL);
        pump(false);
      }
      nextCheckMs = millis() + nextMin * 60000UL;
    }
  } else {
    Serial.printf("Server error: %d\n", code);
  }
  http.end();
}

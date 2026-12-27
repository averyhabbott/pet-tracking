// Pet feeding tag. Wakes on a button or a timer, talks to the Pi, updates the
// e-paper and goes back to deep sleep. Everything about the animal comes from the Pi.
//
//   Menu           log a feeding        (hold 2 s: undo the last entry)
//   Exit           log a refusal        (two-button animals only)
//   Rotary press   check in now
#include <Arduino.h>
#include <ArduinoJson.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <WiFi.h>
#include <driver/rtc_io.h>
#include <esp_sleep.h>
#include <sys/time.h>

#include "board.h"
#include "epd.h"
#include "screens.h"
#include "secrets.h"

constexpr char FIRMWARE[] = "1.0.0";
constexpr uint16_t SERVER_PORT = 8080;
constexpr time_t CLOCK_VALID = 1767225600;  // 2026-01-01; anything earlier means "not set"
constexpr uint32_t LONG_PRESS_MS = 2000;
// Outages are usually short, so retry each minute at first, then every 15 minutes.
constexpr uint32_t QUICK_RETRIES = 5, QUICK_RETRY_SECONDS = 60, RETRY_SECONDS = 15 * 60;
constexpr size_t MAX_QUEUE = 40;

// Saved in flash, so both survive a power cut.
struct State {
  uint32_t version;
  bool synced;    // has ever heard from the server
  bool assigned;
  bool twoButtons;
  int32_t animalId;
  int32_t intervalDays;
  int32_t flipMinutes;
  int64_t lastFed;
  int64_t lastRefused;
  char name[84];
  char tz[64];
};
struct Event {
  char id[24];
  char type[8];
  int32_t animalId;
  int64_t at;  // 0 = unknown; below CLOCK_VALID = seconds on the unset clock
};
constexpr uint32_t STATE_VERSION = 1;

State state;
Event queue[MAX_QUEUE];
size_t queued = 0;
Preferences prefs;

RTC_DATA_ATTR int64_t nextWake = 0;
RTC_DATA_ATTR bool online = false;  // did the last sync work?
RTC_DATA_ATTR uint32_t failures = 0;  // failed syncs in a row

time_t now() { return time(nullptr); }
bool clockSet() { return now() >= CLOCK_VALID; }

// --- Storage ---------------------------------------------------------------
void saveState() {
  static State saved;
  prefs.getBytes("state", &saved, sizeof saved);
  if (memcmp(&saved, &state, sizeof state)) prefs.putBytes("state", &state, sizeof state);
}

void saveQueue() {
  if (queued) prefs.putBytes("queue", queue, queued * sizeof(Event));
  else prefs.remove("queue");
}

void load() {
  prefs.begin("tag");
  if (prefs.getBytes("state", &state, sizeof state) != sizeof state || state.version != STATE_VERSION) {
    memset(&state, 0, sizeof state);
    state.version = STATE_VERSION;
  }
  const size_t size = prefs.getBytesLength("queue");
  if (size && size <= sizeof queue && size % sizeof(Event) == 0) {
    queued = prefs.getBytes("queue", queue, size) / sizeof(Event);
  }
  if (state.tz[0]) {
    setenv("TZ", state.tz, 1);
    tzset();
  }
}

// --- Feeding rules (same as server/feeding.py, for use while offline) ------
time_t dueTime() {
  time_t fed = state.lastFed;
  tm t;
  localtime_r(&fed, &t);
  t.tm_mday += state.intervalDays;
  t.tm_hour = state.flipMinutes / 60;
  t.tm_min = state.flipMinutes % 60;
  t.tm_sec = 0;
  t.tm_isdst = -1;
  return mktime(&t);
}

bool hungry() { return !state.lastFed || (clockSet() && now() >= dueTime()); }

void applyLocally(const Event &e) {
  if (!state.assigned || e.animalId != state.animalId) return;
  if (!strcmp(e.type, "fed")) {
    state.lastFed = e.at ? e.at : now();
    state.lastRefused = 0;
  } else if (!strcmp(e.type, "refused")) {
    state.lastRefused = e.at ? e.at : now();
  }  // "undo" needs the history, so it shows once the server has replied
}

void render() {
  if (state.synced && !state.assigned) {
    showMessage("New tag", WiFi.macAddress().c_str(), "Assign it on the web page,", "then press a button.");
    return;
  }
  const bool fedOnUnsetClock = state.assigned && state.lastFed > 0 && state.lastFed < CLOCK_VALID;
  if (!state.synced || (!clockSet() && !fedOnUnsetClock)) {
    showMessage("Can't connect", "Check the WiFi and the Pi.", "Trying again soon.");
    return;
  }
  AnimalView v{};
  v.name = state.name;
  v.hungry = hungry();
  v.lastFed = state.lastFed;
  v.lastRefused = state.lastRefused;
  v.due = clockSet() && state.lastFed && state.intervalDays > 1 ? dueTime() : 0;
  v.timeKnown = clockSet();
  v.badge = online ? nullptr : queued ? "NOT SENT" : "OFFLINE";
  showAnimal(v);
}

// --- Server ----------------------------------------------------------------
bool connectWifi() {
  if (WiFi.status() == WL_CONNECTED) return true;
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  // With several access points, join the strongest rather than the first one heard.
  WiFi.setScanMethod(WIFI_ALL_CHANNEL_SCAN);
  WiFi.setSortMethod(WIFI_CONNECT_AP_BY_SIGNAL);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  const uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED) {
    if (millis() - start > 15000) return false;
    delay(20);
  }
  Serial.printf("wifi: connected in %lu ms, access point %s, signal %d dBm\n", (unsigned long)(millis() - start),
                WiFi.BSSIDstr().c_str(), WiFi.RSSI());
  return true;
}

String lookUpServer() {
  IPAddress ip;
  if (ip.fromString(SERVER_HOST)) return ip.toString();
  String host = SERVER_HOST;
  if (host.endsWith(".local")) host.remove(host.length() - 6);
  if (!MDNS.begin("pet-tag")) return "";
  for (int i = 0; i < 3 && ip == IPAddress(); i++) ip = MDNS.queryHost(host, 2000);
  MDNS.end();
  Serial.printf("server: lookup %s\n", ip == IPAddress() ? "failed" : ip.toString().c_str());
  return ip == IPAddress() ? String() : ip.toString();
}

// The first connection after joining WiFi sometimes gets no answer, so make several
// quick tries at the remembered address, then look the Pi up again.
bool post(const String &body, JsonDocument &reply) {
  String address = prefs.getString("server", "");
  for (int attempt = 0; attempt < 5; attempt++) {
    if (attempt == 3 || address.isEmpty()) {
      const String found = lookUpServer();
      if (found.isEmpty()) continue;
      if (found != address) prefs.putString("server", found);
      address = found;
    }
    const uint32_t start = millis();
    HTTPClient http;
    http.setConnectTimeout(1500);
    http.setTimeout(6000);
    if (!http.begin(address, SERVER_PORT, "/api/tag/sync")) continue;
    http.addHeader("Content-Type", "application/json");
    const int code = http.POST(body);
    if (code == 200 && !deserializeJson(reply, http.getString()) &&
        reply["server_time"].as<int64_t>() >= CLOCK_VALID) {
      return true;
    }
    Serial.printf("server: try %d to %s failed (%d) after %lu ms\n", attempt + 1, address.c_str(), code,
                  (unsigned long)(millis() - start));
  }
  return false;
}

void setClock(time_t serverTime) {
  const time_t before = now();
  const timeval tv{serverTime, 0};
  settimeofday(&tv, nullptr);
  if (before >= CLOCK_VALID) {
    Serial.printf("clock: corrected by %lld s\n", (long long)(serverTime - before));
    return;
  }
  // Presses made before the clock was set can now get their real time.
  for (size_t i = 0; i < queued; i++) {
    if (queue[i].at > 0 && queue[i].at < CLOCK_VALID) queue[i].at += serverTime - before;
  }
}

void applyReply(JsonDocument &reply) {
  setClock(reply["server_time"].as<int64_t>());
  for (JsonObject r : reply["results"].as<JsonArray>()) {
    const char *id = r["id"] | "";
    Serial.printf("event %s: %s\n", id, r["result"] | "?");
    for (size_t i = 0; i < queued; i++) {
      if (!strcmp(queue[i].id, id)) {
        memmove(&queue[i], &queue[i + 1], (--queued - i) * sizeof(Event));
        break;
      }
    }
  }
  saveQueue();

  nextWake = reply["next_wake"].as<int64_t>();
  memset(&state, 0, sizeof state);
  state.version = STATE_VERSION;
  state.synced = true;
  state.flipMinutes = reply["flip_minutes"] | 300;
  strlcpy(state.tz, reply["tz"] | "UTC0", sizeof state.tz);
  setenv("TZ", state.tz, 1);
  tzset();
  JsonObject a = reply["animal"];
  if (!a.isNull()) {
    state.assigned = true;
    state.animalId = a["id"];
    state.intervalDays = a["interval_days"] | 1;
    state.twoButtons = a["two_buttons"];
    state.lastFed = a["last_fed"] | (int64_t)0;
    state.lastRefused = a["last_refused"] | (int64_t)0;
    strlcpy(state.name, a["display_name"] | "?", sizeof state.name);
    const char *status = a["status"] | "?";
    if (strcmp(status, hungry() ? "HUNGRY" : "FED")) Serial.printf("WARNING: server says %s\n", status);
  }
  for (size_t i = 0; i < queued; i++) applyLocally(queue[i]);
  saveState();
}

bool exchange(bool sendEvents) {
  JsonDocument doc, reply;
  String mac = WiFi.macAddress();
  mac.toLowerCase();
  doc["mac"] = mac;
  doc["board"] = BOARD_NAME;
  doc["width"] = SCREEN_W;
  doc["height"] = SCREEN_H;
  doc["firmware"] = FIRMWARE;
  JsonArray events = doc["events"].to<JsonArray>();
  for (size_t i = 0; sendEvents && i < queued; i++) {
    JsonObject e = events.add<JsonObject>();
    e["id"] = queue[i].id;
    e["type"] = queue[i].type;
    e["animal_id"] = queue[i].animalId;
    if (queue[i].at) e["at"] = queue[i].at;
    else e["at"] = nullptr;
  }
  String body;
  serializeJson(doc, body);
  if (!post(body, reply)) return false;
  applyReply(reply);
  return true;
}

void sync() {
  online = connectWifi();
  // With an unset clock, get the time first so queued presses are sent with real times.
  if (online && queued && !clockSet()) online = exchange(false);
  if (online) online = exchange(true);
  failures = online ? 0 : failures + 1;
  Serial.printf("sync: %s, %u waiting\n", online ? "ok" : "FAILED", (unsigned)queued);
}

// --- Buttons ---------------------------------------------------------------
bool isDown(int pin) { return digitalRead(pin) == LOW; }

void blink(int times) {
  for (int i = 0; i < times; i++) {
    digitalWrite(PIN_LED, LOW);
    delay(120);
    digitalWrite(PIN_LED, HIGH);
    delay(120);
  }
}

void record(const char *type) {
  if (queued == MAX_QUEUE) memmove(queue, queue + 1, --queued * sizeof(Event));
  Event &e = queue[queued++];
  memset(&e, 0, sizeof e);
  // The saved counter keeps ids unique across reboots; the random part covers erased flash.
  const uint32_t n = prefs.getUInt("count", 0) + 1;
  prefs.putUInt("count", n);
  snprintf(e.id, sizeof e.id, "%lu-%08lx", (unsigned long)n, (unsigned long)esp_random());
  strlcpy(e.type, type, sizeof e.type);
  e.animalId = state.animalId;
  e.at = max<int64_t>(1, now());
  saveQueue();
  applyLocally(e);
  Serial.printf("button: %s\n", type);
}

// Handles one press, saving it before anything slow happens.
void handlePress(int pin, uint32_t pressedAt) {
  if (state.assigned && pin == PIN_FED) {
    while (isDown(pin) && millis() - pressedAt < LONG_PRESS_MS) delay(5);
    const bool undo = isDown(pin);
    if (undo) blink(3);
    record(undo ? "undo" : "fed");
    if (!undo) render();
  } else if (state.assigned && pin == PIN_REFUSED) {
    if (!state.twoButtons) return;
    record("refused");
    blink(1);
    render();
  }
  sync();
  render();
}

int pressedPin(uint64_t wakePins = 0) {
  for (int pin : {PIN_FED, PIN_REFUSED, PIN_SYNC}) {
    if ((wakePins >> pin & 1) || isDown(pin)) return pin;
  }
  return -1;
}

void sleepNow() {
  WiFi.disconnect(true);
  WiFi.mode(WIFI_OFF);
  // A held button would wake the tag again at once. Leave out any that stay stuck.
  const uint32_t start = millis();
  while (pressedPin() >= 0 && millis() - start < 10000) delay(10);
  uint64_t mask = 0;
  for (int pin : {PIN_FED, PIN_REFUSED, PIN_SYNC}) {
    if (!isDown(pin)) mask |= 1ULL << pin;
  }
  int64_t seconds = nextWake - now();
  if (!online || !clockSet()) {
    seconds = failures <= QUICK_RETRIES ? QUICK_RETRY_SECONDS : RETRY_SECONDS;
    if (clockSet() && state.assigned && !hungry()) seconds = min<int64_t>(seconds, dueTime() - now());
  }
  seconds = constrain(seconds, (int64_t)5, (int64_t)26 * 3600);
  Serial.printf("sleep: %lld s\n", (long long)seconds);
  Serial.flush();
  digitalWrite(PIN_LED, LOW);
  esp_sleep_enable_timer_wakeup(seconds * 1000000ULL);
  if (mask) esp_sleep_enable_ext1_wakeup(mask, ESP_EXT1_WAKEUP_ANY_LOW);
  esp_deep_sleep_start();
}

#if defined(PREVIEW)
void preview() {
  setenv("TZ", "CST6CDT,M3.2.0,M11.1.0", 1);
  tzset();
  const time_t fed = 1798336140, refused = fed + 4 * 86400 + 18060;  // widest-looking dates
  showAnimal({"Noodle", false, fed, 0, fed + 7 * 86400, true, nullptr});
  showAnimal({"Noodle", true, fed, refused, 0, true, nullptr});
  showAnimal({"Sir Reginald Fluffington the Third, Esq.", true, fed, refused, 0, true, "NOT SENT"});
  showAnimal({"Gecko", false, fed, 0, 0, true, "OFFLINE"});
  showAnimal({"Gecko", true, 0, 0, 0, true, nullptr});
  showMessage("New tag", "AA:BB:CC:DD:EE:FF", "Assign it on the web page,", "then press a button.");
  showMessage("Can't connect", "Check the WiFi and the Pi.", "Trying again soon.");
  Serial.println("PREVIEW DONE");
}
#endif

void setup() {
  const uint64_t wakePins = esp_sleep_get_ext1_wakeup_status();  // 0 unless a button woke it
  Serial.begin(115200);
  for (int pin : {PIN_FED, PIN_REFUSED, PIN_SYNC}) {
    rtc_gpio_deinit((gpio_num_t)pin);
    pinMode(pin, INPUT);  // the board has pull-up resistors
  }
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, HIGH);
  epdBegin();
#if defined(PREVIEW)
  delay(500);
  preview();
  return;
#endif
  load();
  const bool cold = esp_reset_reason() != ESP_RST_DEEPSLEEP;
  Serial.printf("\n%s firmware %s, %s, clock %lld\n", BOARD_NAME, FIRMWARE,
                cold ? "power-on" : wakePins ? "button" : "timer", (long long)now());
  if (cold) {
    // Times counted on an unset clock mean nothing after a restart.
    for (size_t i = 0; i < queued; i++) {
      if (queue[i].at < CLOCK_VALID) queue[i].at = 0;
    }
  }
  const int pin = cold ? -1 : pressedPin(wakePins);
  if (pin >= 0) {
    handlePress(pin, 0);
  } else {
    sync();
    render();
  }
  // Stay up briefly for a quick second press, such as an undo.
  for (uint32_t start = millis(); millis() - start < 2000; delay(10)) {
    const int again = pressedPin();
    if (again < 0) continue;
    handlePress(again, millis());
    while (isDown(again) && millis() - start < 30000) delay(10);
    start = millis();
  }
  sleepNow();
}

void loop() { delay(1000); }

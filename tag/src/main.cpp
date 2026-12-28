// Pet feeding tag. Wakes on a button or a timer, talks to the Pi, updates the
// e-paper and goes back to deep sleep. Everything about the animal comes from the Pi.
//
//   Menu           log a feeding
//   Exit           log maintenance (a full clean)
//   Wheel          open the menu: undo, refused, shed, other cleaning, check in now, tag info
//                  (turn to move, press to select, Exit to go back)
//
// WiFi details arrive over USB when the Pi flashes the tag (server/flash.py), as one line:
//   SETUP {"ssid": ..., "pass": ..., "host": ...}
#include <Arduino.h>
#include <ArduinoJson.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <WiFi.h>
#include <driver/rtc_io.h>
#include <esp_mac.h>
#include <esp_sleep.h>
#include <sys/time.h>

#include <atomic>

#include "board.h"
#include "epd.h"
#include "screens.h"

constexpr char FIRMWARE[] = "1.5.0";
constexpr uint16_t SERVER_PORT = 80;
constexpr time_t CLOCK_VALID = 1767225600;  // 2026-01-01; anything earlier means "not set"
constexpr uint32_t MENU_TIMEOUT_MS = 30000;
constexpr uint32_t AWAKE_MS = 2000;           // stay up this long after the last activity
constexpr uint32_t STUCK_BUTTON_MS = 10000;   // sleep anyway if a button stays down
constexpr uint32_t NOTICE_MS = 5000;          // how long "logged" stays on screen
constexpr uint32_t SETUP_MS = 5 * 60 * 1000;  // a tag with no WiFi details waits this long for them
constexpr int REPEAT_SECONDS = 60;            // the same button again this soon is not a new event
constexpr int BUTTONS[] = {PIN_FED, PIN_HANDLED, PIN_UP, PIN_DOWN, PIN_SELECT};
// Outages are usually short, so retry each minute at first, then every 15 minutes.
constexpr uint32_t QUICK_RETRIES = 5, QUICK_RETRY_SECONDS = 60, RETRY_SECONDS = 15 * 60;
constexpr size_t MAX_QUEUE = 40;

// Saved in flash, so both survive a power cut.
struct State {
  uint32_t version;
  bool synced;    // has ever heard from the server
  bool assigned;
  int32_t animalId;
  int32_t intervalDays;
  int32_t flipMinutes;
  int64_t lastFed;
  int64_t lastRefused;
  int64_t lastCare;
  char lastCareType[8];  // clean, spot, water, shed or handled
  bool canRevert;  // the ones below are from before the last press, for showing an undo at once
  int64_t previousFed;
  int64_t previousRefused;
  int64_t previousCare;
  char previousCareType[8];
  char name[84];
  char tz[64];
};
struct Event {
  char id[24];
  char type[8];
  int32_t animalId;
  int64_t at;  // 0 = unknown; below CLOCK_VALID = seconds on the unset clock
  // For an undo, the entry to remove. The id is only set if that entry is still waiting here.
  char undoId[24];
  char undoType[8];
  int64_t undoAt;
};
constexpr uint32_t STATE_VERSION = 3;

// Where to connect. Sent by the Pi over USB and saved in flash.
struct Setup {
  char ssid[33];
  char pass[64];
  char host[64];
} wifi;

// Everything a press can log, and how the tag words it.
struct Kind {
  const char *type, *undo, *logged;
};
constexpr Kind KINDS[] = {{"fed", "Undo fed", "Feeding logged"},
                          {"refused", "Undo refused", "Refusal logged"},
                          {"clean", "Undo clean", "Full clean logged"},
                          {"spot", "Undo spot", "Spot clean logged"},
                          {"water", "Undo water", "Water bowl logged"},
                          {"shed", "Undo shed", "Shed logged"},
                          {"handled", "Undo handled", "Handling logged"}};

State state;
Event queue[MAX_QUEUE];
size_t queued = 0;
Preferences prefs;

RTC_DATA_ATTR int64_t nextWake = 0;
RTC_DATA_ATTR bool online = false;  // did the last sync work?
RTC_DATA_ATTR uint32_t failures = 0;  // failed syncs in a row
RTC_DATA_ATTR int64_t lastSync = 0;   // when the last good sync finished
RTC_DATA_ATTR int32_t signalDbm = 0;  // WiFi signal at the last connection

bool syncing = false;    // a sync is running in the background
uint32_t noticeAt = 0;   // when the "logged" screen went up; 0 if it isn't showing
bool announced = false;  // show on screen that it is running (someone pressed a button)

time_t now() { return time(nullptr); }
// WiFi.macAddress() reads as zeros until WiFi has started.
String macAddress() {
  uint8_t m[6];
  char s[18];
  esp_read_mac(m, ESP_MAC_WIFI_STA);
  snprintf(s, sizeof s, "%02X:%02X:%02X:%02X:%02X:%02X", m[0], m[1], m[2], m[3], m[4], m[5]);
  return s;
}

const Kind &kindOf(const char *type) {
  for (const Kind &k : KINDS) {
    if (!strcmp(k.type, type)) return k;
  }
  return KINDS[0];
}

bool isCare(const char *type) { return strcmp(type, "fed") && strcmp(type, "refused") && strcmp(type, "undo"); }

bool clockSet() { return now() >= CLOCK_VALID; }

// --- Storage ---------------------------------------------------------------
void saveState() {
  static State saved;
  prefs.getBytes("state", &saved, sizeof saved);
  if (memcmp(&saved, &state, sizeof state)) prefs.putBytes("state", &state, sizeof state);
}

void saveQueue() {
  if (queued) prefs.putBytes("events", queue, queued * sizeof(Event));
  else prefs.remove("events");
}

void load() {
  prefs.begin("tag");
  if (prefs.getBytes("wifi", &wifi, sizeof wifi) != sizeof wifi) memset(&wifi, 0, sizeof wifi);
  if (prefs.getBytes("state", &state, sizeof state) != sizeof state || state.version != STATE_VERSION) {
    memset(&state, 0, sizeof state);
    state.version = STATE_VERSION;
  }
  const size_t size = prefs.getBytesLength("events");
  if (size && size <= sizeof queue && size % sizeof(Event) == 0) {
    queued = prefs.getBytes("events", queue, size) / sizeof(Event);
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
  if (!strcmp(e.type, "undo")) {
    if (!state.canRevert) return;  // only the server knows what to go back to
    state.lastFed = state.previousFed;
    state.lastRefused = state.previousRefused;
    state.lastCare = state.previousCare;
    strlcpy(state.lastCareType, state.previousCareType, sizeof state.lastCareType);
    state.canRevert = false;
    return;
  }
  state.canRevert = true;
  state.previousFed = state.lastFed;
  state.previousRefused = state.lastRefused;
  state.previousCare = state.lastCare;
  strlcpy(state.previousCareType, state.lastCareType, sizeof state.previousCareType);
  if (!strcmp(e.type, "fed")) {
    state.lastFed = e.at ? e.at : now();
    state.lastRefused = 0;
  } else if (!strcmp(e.type, "refused")) {
    state.lastRefused = e.at ? e.at : now();
  } else if (isCare(e.type)) {
    state.lastCare = e.at ? e.at : now();
    strlcpy(state.lastCareType, e.type, sizeof state.lastCareType);
  }
}

void render(bool quick = false) {
  noticeAt = 0;
  if (!wifi.ssid[0]) {
    showMessage("New tag", "Plug it into the Pi by USB,", "then open Settings > Tags", "on the web page.");
    return;
  }
  if (state.synced && !state.assigned) {
    showMessage("New tag", macAddress().c_str(), "Assign it on the web page,", "then press the top button.");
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
  if (syncing && announced) v.badge = queued ? "SENDING" : "SYNCING";
  else v.badge = online ? nullptr : queued ? "NOT SENT" : "OFFLINE";
  showAnimal(v, quick);
}

// Says what a press logged, for the ones the main screen doesn't show. render() takes it down.
void showLogged(const char *type) {
  const int64_t at = isCare(type) ? state.lastCare : state.lastRefused;
  char when[40] = "";
  if (at >= CLOCK_VALID) {
    const time_t t = at;
    tm local;
    localtime_r(&t, &local);
    strftime(when, sizeof when, "%a %b ", &local);
    snprintf(when + strlen(when), sizeof when - strlen(when), "%d, %d:%02d %s", local.tm_mday,
             local.tm_hour % 12 ? local.tm_hour % 12 : 12, local.tm_min, local.tm_hour < 12 ? "AM" : "PM");
  }
  showMessage(kindOf(type).logged, state.name, when, "Undo is in the menu.");
  noticeAt = max<uint32_t>(1, millis());
}

// --- Setup over USB --------------------------------------------------------
void checkForSetup() {
  static String line;
  while (Serial.available()) {
    const char c = Serial.read();
    if (c != '\n') {
      if (line.length() < 600) line += c;
      continue;
    }
    JsonDocument doc;
    const bool valid = line.startsWith("SETUP ") && !deserializeJson(doc, line.c_str() + 6);
    line = "";
    Setup s{};
    const char *ssid = doc["ssid"] | "", *pass = doc["pass"] | "", *host = doc["host"] | "";
    if (!valid || !*ssid || !*host || strlen(ssid) >= sizeof s.ssid || strlen(pass) >= sizeof s.pass ||
        strlen(host) >= sizeof s.host) {
      continue;
    }
    strlcpy(s.ssid, ssid, sizeof s.ssid);
    strlcpy(s.pass, pass, sizeof s.pass);
    strlcpy(s.host, host, sizeof s.host);
    prefs.putBytes("wifi", &s, sizeof s);
    prefs.remove("server");  // the address of the last Pi
    Serial.printf("SETUP OK %s\n", macAddress().c_str());
    Serial.flush();
    ESP.restart();
  }
}

// --- Server ----------------------------------------------------------------
bool connectWifi() {
  if (WiFi.status() == WL_CONNECTED) return true;
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  // With several access points, join the strongest rather than the first one heard.
  WiFi.setScanMethod(WIFI_ALL_CHANNEL_SCAN);
  WiFi.setSortMethod(WIFI_CONNECT_AP_BY_SIGNAL);
  WiFi.begin(wifi.ssid, wifi.pass[0] ? wifi.pass : nullptr);
  const uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED) {
    if (millis() - start > 15000) return false;
    delay(20);
  }
  signalDbm = WiFi.RSSI();
  Serial.printf("wifi: connected in %lu ms, access point %s, signal %d dBm\n", (unsigned long)(millis() - start),
                WiFi.BSSIDstr().c_str(), WiFi.RSSI());
  return true;
}

String lookUpServer() {
  IPAddress ip;
  if (ip.fromString(wifi.host)) return ip.toString();
  String host = wifi.host;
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
  static State before;
  before = state;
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
    state.lastFed = a["last_fed"] | (int64_t)0;
    state.lastRefused = a["last_refused"] | (int64_t)0;
    state.lastCare = a["last_care"] | (int64_t)0;
    strlcpy(state.lastCareType, a["last_care_type"] | "", sizeof state.lastCareType);
    if (before.canRevert && before.animalId == state.animalId && before.lastFed == state.lastFed &&
        before.lastRefused == state.lastRefused && before.lastCare == state.lastCare) {
      state.canRevert = true;
      state.previousFed = before.previousFed;
      state.previousRefused = before.previousRefused;
      state.previousCare = before.previousCare;
      strlcpy(state.previousCareType, before.previousCareType, sizeof state.previousCareType);
    }
    strlcpy(state.name, a["display_name"] | "?", sizeof state.name);
    const char *status = a["status"] | "?";
    if (strcmp(status, hungry() ? "HUNGRY" : "FED")) Serial.printf("WARNING: server says %s\n", status);
  }
  for (size_t i = 0; i < queued; i++) applyLocally(queue[i]);
  saveState();
}

String requestBody(bool sendEvents) {
  JsonDocument doc;
  String mac = macAddress();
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
    if (queue[i].undoId[0]) e["undo_id"] = queue[i].undoId;
    if (queue[i].undoAt) {
      e["undo_type"] = queue[i].undoType;
      e["undo_at"] = queue[i].undoAt;
    }
  }
  String body;
  serializeJson(doc, body);
  return body;
}

// WiFi and the Pi can take many seconds, so that part runs as a separate task and the
// buttons keep working. The task only touches this struct; the main code builds the
// request and applies the reply, so nothing else is shared between the two.
struct Job {
  String body;
  JsonDocument reply;
  bool ok;
  bool sentEvents;
  std::atomic<bool> done;
} job;
bool syncAgain = false;  // something was pressed after the running sync started

void startJob() {
  // With an unset clock, get the time first so queued presses are sent with real times.
  job.sentEvents = clockSet() || !queued;
  job.body = requestBody(job.sentEvents);
  job.reply.clear();
  job.ok = false;
  job.done = false;
  const auto run = [](void *) {
    job.ok = connectWifi() && post(job.body, job.reply);
    job.done = true;
    vTaskDelete(nullptr);
  };
  if (xTaskCreate(run, "sync", 12288, nullptr, 1, nullptr) != pdPASS) job.done = true;
}

void startSync(bool announce) {
  announced = announced || announce;
  if (syncing) {
    syncAgain = true;
    return;
  }
  syncing = true;
  startJob();
}

// Call often. Returns true when a sync has just finished.
bool finishSync() {
  if (!syncing || !job.done) return false;
  if (job.ok) {
    applyReply(job.reply);
    if (syncAgain || !job.sentEvents) {
      syncAgain = false;
      startJob();
      return false;
    }
  }
  online = job.ok;
  failures = online ? 0 : failures + 1;
  if (online) lastSync = now();
  syncing = syncAgain = announced = false;
  Serial.printf("sync: %s, %u waiting\n", online ? "ok" : "FAILED", (unsigned)queued);
  return true;
}

// --- Buttons ---------------------------------------------------------------
bool isDown(int pin) { return digitalRead(pin) == LOW; }

// The entry an undo removes. False if there is none.
bool lastEntry(const char *&type, int64_t &at) {
  type = state.lastRefused > state.lastFed ? "refused" : "fed";
  at = max(state.lastFed, state.lastRefused);
  if (state.lastCare > at) {
    type = state.lastCareType;
    at = state.lastCare;
  }
  return state.assigned && at;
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
  const char *undoType;
  if (!strcmp(type, "undo") && lastEntry(undoType, e.undoAt)) {
    strlcpy(e.undoType, undoType, sizeof e.undoType);
    for (size_t i = 0; i + 1 < queued; i++) {
      if (queue[i].animalId == e.animalId && queue[i].at == e.undoAt && !strcmp(queue[i].type, undoType)) {
        strlcpy(e.undoId, queue[i].id, sizeof e.undoId);
      }
    }
  }
  saveQueue();
  applyLocally(e);
  Serial.printf("button: %s\n", type);
}

// Presses are counted by interrupt so none are lost while the screen redraws.
struct Counter {
  int pin;
  volatile uint32_t presses, lastChange;
};
enum { FEED, HANDLE, UP, DOWN, SELECT, BUTTON_COUNT };
Counter counters[BUTTON_COUNT] = {{PIN_FED}, {PIN_HANDLED}, {PIN_UP}, {PIN_DOWN}, {PIN_SELECT}};

void IRAM_ATTR onChange(void *arg) {
  Counter *c = static_cast<Counter *>(arg);
  const uint32_t t = millis();
  if (t - c->lastChange > 30 && digitalRead(c->pin) == LOW) c->presses = c->presses + 1;
  c->lastChange = t;
}

uint32_t take(int button) {
  noInterrupts();
  const uint32_t n = counters[button].presses;
  counters[button].presses = 0;
  interrupts();
  return n;
}

bool anyDown() {
  for (int pin : BUTTONS) {
    if (isDown(pin)) return true;
  }
  return false;
}

void waitForRelease() {
  const uint32_t start = millis();
  for (uint32_t quiet = start; millis() - quiet < 50 && millis() - start < STUCK_BUTTON_MS; delay(5)) {
    if (anyDown()) quiet = millis();
  }
}

// --- Menu ------------------------------------------------------------------
void showTagInfo() {
  char wifi[40], sent[40], checkIn[40] = "Not checked in yet";
  if (lastSync) {
    const time_t t = lastSync;
    tm local;
    localtime_r(&t, &local);
    strftime(checkIn, sizeof checkIn, "Synced %b %d, %I:%M %p", &local);
  }
  if (signalDbm) snprintf(wifi, sizeof wifi, "WiFi signal: %ld dBm", (long)signalDbm);
  else strlcpy(wifi, "WiFi signal: unknown", sizeof wifi);
  snprintf(sent, sizeof sent, "Not sent: %u", (unsigned)queued);
  const String mac = macAddress(), pi = "Pi: " + prefs.getString("server", "not found yet"),
               version = String("Firmware ") + FIRMWARE;
  const char *lines[] = {mac.c_str(), checkIn, wifi, pi.c_str(), version.c_str(), sent};
  showInfo(lines, 6);
}

// Says what an undo would remove, such as "Undo fed, 9:12 PM". False if there's nothing to undo.
bool undoLabel(char *out, size_t size) {
  const char *type;
  int64_t at;
  if (!lastEntry(type, at)) return false;
  const time_t last = at, today = now();
  tm t, n;
  localtime_r(&last, &t);
  localtime_r(&today, &n);
  char when[16];
  if (last < CLOCK_VALID) {
    strlcpy(out, kindOf(type).undo, size);  // pressed before the clock was set
    return true;
  }
  if (t.tm_year == n.tm_year && t.tm_yday == n.tm_yday) {
    snprintf(when, sizeof when, "%d:%02d %s", t.tm_hour % 12 ? t.tm_hour % 12 : 12, t.tm_min,
             t.tm_hour < 12 ? "AM" : "PM");
  } else {
    strftime(when, sizeof when, "%b ", &t);
    snprintf(when + strlen(when), sizeof when - strlen(when), "%d", t.tm_mday);
  }
  snprintf(out, size, "%s, %s", kindOf(type).undo, when);
  return true;
}

void openMenu() {
  enum { UNDO, REFUSED, SHED, FULL_CLEAN, SPOT_CLEAN, WATER_BOWL, CHECK_IN, TAG_INFO };
  char undo[40];
  const char *const LABELS[] = {undo, "Refused food", "Shed", "Full clean", "Spot clean", "Water bowl", "Check in now", "Tag info"};
  const char *ALL[TAG_INFO + 1];
  int actions[TAG_INFO + 1];
  size_t count = 0;
  for (int a = undoLabel(undo, sizeof undo) ? UNDO : state.assigned ? REFUSED : CHECK_IN; a <= TAG_INFO; a++) {
    ALL[count] = LABELS[a];
    actions[count++] = a;
  }
  size_t selected = 0;
  bool info = false;
  for (int b = 0; b < BUTTON_COUNT; b++) take(b);
  Serial.println("menu: open");
  showMenu(ALL, count, selected);
  int action = -1;
  noticeAt = 0;
  for (uint32_t last = millis(); action < 0 && millis() - last < MENU_TIMEOUT_MS; delay(10)) {
    const int move = (int)take(DOWN) - (int)take(UP);
    const bool select = take(SELECT), back = take(HANDLE);
    if (!move && !select && !back) continue;
    if (info) {
      if (!back && !select) continue;
      info = false;
    } else if (back) {
      break;
    } else {
      selected = constrain((int)selected + move, 0, (int)count - 1);
      if (select && actions[selected] == TAG_INFO) info = true;
      else if (select) action = actions[selected];
    }
    if (info) showTagInfo();
    else if (action < 0) showMenu(ALL, count, selected);
    last = millis();
  }
  Serial.printf("menu: closed, action %d\n", action);
  // Without this, the press that closed the menu could count as handling.
  waitForRelease();
  const char *type = action == REFUSED ? "refused" : action == SHED ? "shed" : action == FULL_CLEAN ? "clean"
                     : action == SPOT_CLEAN ? "spot" : action == WATER_BOWL ? "water" : nullptr;
  if (action == UNDO) record("undo");
  if (type) record(type);
  if (action >= 0) startSync(true);
  if (type) showLogged(type);
  else render();
  for (int b = 0; b < BUTTON_COUNT; b++) take(b);
}

// Pressing again because nothing seemed to happen shouldn't log a second feeding.
bool isRepeat(const char *type, int64_t last) {
  if (queued && !strcmp(queue[queued - 1].type, "undo")) return false;
  const int64_t age = now() - last;
  if (!last || age < -5 || age >= REPEAT_SECONDS) return false;
  Serial.printf("button: %s again, ignored\n", type);
  return true;
}

// Handles waiting presses, saving each before anything slow happens. Returns true if there were any.
bool handleButtons() {
  if (!wifi.ssid[0]) return false;  // nothing works until the Pi has set it up
  if (take(FEED)) {
    if (state.assigned && isRepeat("fed", state.lastFed)) return true;
    if (state.assigned) record("fed");
    startSync(true);
    render();
    return true;
  }
  if (take(HANDLE)) {
    const bool same = !strcmp(state.lastCareType, "handled");
    if (state.assigned && same && isRepeat("handled", state.lastCare)) return true;
    if (state.assigned) record("handled");
    startSync(true);
    if (state.assigned) showLogged("handled");
    else render();
    return true;
  }
  if (take(UP) + take(DOWN) + take(SELECT)) {
    openMenu();
    return true;
  }
  return false;
}

void sleepNow() {
  WiFi.disconnect(true);
  WiFi.mode(WIFI_OFF);
  // A held button would wake the tag again at once, so leave out any that are stuck.
  uint64_t mask = 0;
  for (int pin : BUTTONS) {
    if (!isDown(pin)) mask |= 1ULL << pin;
  }
  int64_t seconds = nextWake - now();
  if (!online || !clockSet()) {
    seconds = failures <= QUICK_RETRIES ? QUICK_RETRY_SECONDS : RETRY_SECONDS;
    if (clockSet() && state.assigned && !hungry()) seconds = min<int64_t>(seconds, dueTime() - now());
  }
  if (!wifi.ssid[0]) seconds = 26 * 3600;  // the Pi restarts it when it's plugged in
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
  showAnimal({"Noodle", true, fed, refused, 0, true, "SYNCING"});
  showAnimal({"Sir Reginald Fluffington the Third, Esq.", true, fed, refused, 0, true, "NOT SENT"});
  showAnimal({"Gecko", false, fed, 0, 0, true, "OFFLINE"});
  showAnimal({"Gecko", true, 0, 0, 0, true, nullptr});
  showMessage("New tag", "AA:BB:CC:DD:EE:FF", "Assign it on the web page,", "then press the top button.");
  showMessage("Can't connect", "Check the WiFi and the Pi.", "Trying again soon.");
  showMessage("New tag", "Plug it into the Pi by USB,", "then open Settings > Tags", "on the web page.");
  showMessage("Spot clean logged", "Sir Reginald Fluffington the Third, Esq.", "Wed Dec 30, 12:50 AM", "Undo is in the menu.");
  static const char *const items[] = {"Undo refused, 12:50 AM", "Refused food", "Shed", "Full clean", "Spot clean", "Water bowl", "Check in now", "Tag info"};
  showMenu(items, 8, 0);
  showMenu(items, 8, 6);
  lastSync = refused;
  signalDbm = -48;
  showTagInfo();
  showMenu(items, 8, 7);
  showAnimal({"Noodle", false, fed, 0, fed + 7 * 86400, true, nullptr});
  // The board's own pull-ups should beat the chip's weak pull-down on every button.
  for (int pin : BUTTONS) {
    pinMode(pin, INPUT_PULLDOWN);
    delay(5);
    Serial.printf("screen: button pin %d pull-up %s\n", pin, digitalRead(pin) ? "ok" : "MISSING");
  }
  Serial.println("PREVIEW DONE");
}
#endif

void setup() {
  const uint64_t wakePins = esp_sleep_get_ext1_wakeup_status();  // 0 unless a button woke it
  Serial.setRxBufferSize(1024);  // room for the setup line while the screen redraws
  Serial.begin(115200);
  for (int pin : BUTTONS) {
    rtc_gpio_deinit((gpio_num_t)pin);
    pinMode(pin, INPUT);  // the board has pull-up resistors
  }
  for (Counter &c : counters) {
    c.presses = wakePins >> c.pin & 1;
    attachInterruptArg(c.pin, onChange, &c, CHANGE);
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
  if (!wifi.ssid[0]) render();
  else if (!wakePins) startSync(false);
  uint32_t active = millis();
  while (true) {
    checkForSetup();
    if (handleButtons()) active = millis();
    const bool synced = finishSync(), noticeOver = noticeAt && millis() - noticeAt > NOTICE_MS;
    if (noticeOver || (synced && !noticeAt)) {
      render(true);
      active = millis();
    }
    const uint32_t idle = millis() - active;
    if (!syncing && !noticeAt && idle > (!wifi.ssid[0] ? SETUP_MS : anyDown() ? STUCK_BUTTON_MS : AWAKE_MS)) break;
    delay(10);
  }
  sleepNow();
}

void loop() { delay(1000); }

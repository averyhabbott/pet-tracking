// Pet feeding tag. Wakes on a button or a timer, talks to the Pi, updates the
// e-paper and goes back to deep sleep. Everything about the animal comes from the Pi.
//
//   Menu     log a feeding
//   Exit     log handling; for 5 seconds after anything is logged, undo it instead
//   Switch   open the menu: clean, refused food, in shed, shed complete, update, tag info
//            (up and down to move, in to select, Exit to go back)
//
// An entry is sent once its 5 seconds are up, so an undone one never leaves the tag.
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

constexpr char FIRMWARE[] = "2.0.0";
constexpr uint16_t SERVER_PORT = 80;
constexpr time_t CLOCK_VALID = 1767225600;  // 2026-01-01; anything earlier means "not set"
constexpr uint32_t MENU_TIMEOUT_MS = 30000;
constexpr uint32_t CENTERED_MS = 50;          // the switch counts as back at center after this long
constexpr uint32_t AWAKE_MS = 2000;           // stay up this long after the last activity
constexpr uint32_t STUCK_BUTTON_MS = 10000;   // sleep anyway if a button stays down
constexpr uint32_t UNDO_MS = 5000;            // how long an entry can be undone
constexpr uint32_t SETUP_MS = 5 * 60 * 1000;  // a tag with no WiFi details waits this long for them
constexpr int JUST_FED_DAYS = 2;              // JUST FED this long, if it eats less often than this
constexpr int REPEAT_SECONDS = 60;            // the same button again this soon is not a new event
constexpr int BUTTONS[] = {PIN_FED, PIN_HANDLED, PIN_UP, PIN_DOWN, PIN_SELECT};
// Outages are usually short, so retry each minute at first, then every 15 minutes.
constexpr uint32_t QUICK_RETRIES = 5, QUICK_RETRY_SECONDS = 60, RETRY_SECONDS = 15 * 60;
constexpr size_t MAX_QUEUE = 40;

// Something that has to be done every so many days.
struct Timer {
  int64_t last;  // 0 = never
  int32_t days;  // 0 = no schedule, so it's never due
};
// Saved in flash, so both survive a power cut.
struct State {
  uint32_t version;
  bool synced;  // has ever heard from the server
  bool assigned;
  bool inShed;
  int32_t animalId;
  int32_t flipMinutes;
  Timer feed, clean, handle;
  char name[84];
  char url[96];
  char tz[64];
};
struct Event {
  char id[24];
  char type[8];
  int32_t animalId;
  int64_t at;  // 0 = unknown; below CLOCK_VALID = seconds on the unset clock
};
constexpr uint32_t STATE_VERSION = 4;

// Where to connect. Sent by the Pi over USB and saved in flash.
struct Setup {
  char ssid[33];
  char pass[64];
  char host[64];
} wifi;

// Everything a press can log, and the bottom button's label while it can be undone.
struct Kind {
  const char *type, *undo;
};
constexpr Kind FED{"fed", "UNDO FEED"}, HANDLED{"handled", "UNDO HANDLE"}, CLEANED{"clean", "UNDO CLEAN"},
    REFUSED{"refused", "UNDO REFUSED FOOD"}, IN_SHED{"in_shed", "UNDO IN SHED"}, SHED{"shed", "UNDO SHED COMPLETE"};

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
bool announced = false;  // show on screen that it is running (someone asked for it)

// The entry that can still be undone. It's the last one in the queue and isn't sent yet. After a power
// cut nothing is held, so it's sent like any other.
const Kind *held = nullptr;
uint32_t heldAt = 0;   // when its undo label was on screen
State beforeHeld;      // what to go back to

time_t now() { return time(nullptr); }
// WiFi.macAddress() reads as zeros until WiFi has started.
String macAddress() {
  uint8_t m[6];
  char s[18];
  esp_read_mac(m, ESP_MAC_WIFI_STA);
  snprintf(s, sizeof s, "%02X:%02X:%02X:%02X:%02X:%02X", m[0], m[1], m[2], m[3], m[4], m[5]);
  return s;
}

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

// --- Rules (same as server/care.py, for use while offline) -----------------
time_t dueTime(const Timer &timer) {
  const time_t last = timer.last;
  tm t;
  localtime_r(&last, &t);
  t.tm_mday += timer.days;
  t.tm_hour = state.flipMinutes / 60;
  t.tm_min = state.flipMinutes % 60;
  t.tm_sec = 0;
  t.tm_isdst = -1;
  return mktime(&t);
}

bool isDue(const Timer &t) { return t.days && (!t.last || (clockSet() && now() >= dueTime(t))); }

Status statusOf(const Timer &t, const char *fine, const char *due) {
  // Without the time, only something done since the tag started is known to be fine.
  if (!clockSet() && t.days && (!t.last || t.last >= CLOCK_VALID)) return {nullptr, false};
  return isDue(t) ? Status{due, true} : Status{fine, false};
}

void fillStatuses(Status (&s)[3]) {
  const bool justFed = state.feed.days > JUST_FED_DAYS && now() - state.feed.last < JUST_FED_DAYS * 86400;
  s[0] = statusOf(state.feed, justFed ? "JUST FED" : "FED", "HUNGRY");
  s[1] = statusOf(state.clean, "CLEAN", "DIRTY");
  s[2] = state.inShed ? Status{"IN SHED", true} : statusOf(state.handle, "HAPPY", "LONELY");
}

void applyLocally(const Event &e) {
  if (!state.assigned || e.animalId != state.animalId) return;
  const auto is = [&e](const Kind &k) { return !strcmp(e.type, k.type); };
  const int64_t at = e.at ? e.at : now();
  if (is(FED)) state.feed.last = at;
  if (is(CLEANED)) state.clean.last = at;
  if (is(HANDLED)) state.handle.last = at;
  if (is(IN_SHED)) state.inShed = true;
  if (is(SHED)) state.inShed = false;
}

void render(bool quick = false) {
  if (!wifi.ssid[0]) {
    showMessage("New tag", "Plug it into the Pi by USB,", "then open Settings > Tags", "on the web page.");
    return;
  }
  if (state.synced && !state.assigned) {
    showMessage("New tag", macAddress().c_str(), "Assign it on the web page,", "then press the top button.");
    return;
  }
  if (!state.synced || (!clockSet() && !queued)) {
    showMessage("Can't connect", "Check the WiFi and the Pi.", "Trying again soon.");
    return;
  }
  AnimalView v{};
  v.name = state.name;
  v.url = state.url;
  fillStatuses(v.status);
  v.undo = held ? held->undo : nullptr;
  if (syncing && announced) v.badge = "SYNCING";
  else v.badge = online ? nullptr : queued ? "NOT SENT" : "OFFLINE";
  showAnimal(v, quick);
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

size_t sendable() { return queued - (held ? 1 : 0); }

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
    const auto timer = [&a](const char *last, const char *days) {
      return Timer{a[last] | (int64_t)0, a[days] | (int32_t)0};
    };
    state.feed = timer("last_fed", "feed_days");
    state.clean = timer("last_clean", "clean_days");
    state.handle = timer("last_handled", "handle_days");
    state.inShed = a["in_shed"] | false;
    strlcpy(state.name, a["display_name"] | "?", sizeof state.name);
    strlcpy(state.url, a["url"] | "", sizeof state.url);
    Status mine[3];
    fillStatuses(mine);
    for (int i = 0; i < 3; i++) {
      const char *theirs = a["statuses"][i] | "?";
      if (!mine[i].text || strcmp(theirs, mine[i].text)) Serial.printf("WARNING: server says %s\n", theirs);
    }
  }
  for (size_t i = 0; i < sendable(); i++) applyLocally(queue[i]);
  if (held) {
    beforeHeld = state;
    applyLocally(queue[queued - 1]);
  }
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
  for (size_t i = 0; sendEvents && i < sendable(); i++) {
    JsonObject e = events.add<JsonObject>();
    e["id"] = queue[i].id;
    e["type"] = queue[i].type;
    e["animal_id"] = queue[i].animalId;
    if (queue[i].at) e["at"] = queue[i].at;
    else e["at"] = nullptr;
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
  job.sentEvents = clockSet() || !sendable();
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

// The 5 seconds are over, or something else was pressed, so the entry stays and can be sent.
void release() {
  if (!held) return;
  held = nullptr;
  startSync(false);
}

void press(const Kind &kind) {
  release();
  beforeHeld = state;
  if (queued == MAX_QUEUE) memmove(queue, queue + 1, --queued * sizeof(Event));
  Event &e = queue[queued++];
  memset(&e, 0, sizeof e);
  // The saved counter keeps ids unique across reboots; the random part covers erased flash.
  const uint32_t n = prefs.getUInt("count", 0) + 1;
  prefs.putUInt("count", n);
  snprintf(e.id, sizeof e.id, "%lu-%08lx", (unsigned long)n, (unsigned long)esp_random());
  strlcpy(e.type, kind.type, sizeof e.type);
  e.animalId = state.animalId;
  e.at = max<int64_t>(1, now());
  held = &kind;
  applyLocally(e);
  saveQueue();
  saveState();
  Serial.printf("button: %s\n", kind.type);
  render(true);
  take(HANDLE);  // pressed before the undo label was there, so it wasn't meant as an undo
  heldAt = millis();
}

void undo() {
  Serial.printf("button: undo %s\n", held->type);
  held = nullptr;
  queued--;
  state = beforeHeld;
  saveQueue();
  saveState();
  render();
}

void openMenu() {
  static const char *const ITEMS[] = {"Clean", "Refused food", "In shed", "Shed complete", "Update", "Tag info"};
  static const Kind *const KINDS[] = {&CLEANED, &REFUSED, &IN_SHED, &SHED};
  constexpr size_t UPDATE = 4, TAG_INFO = 5;
  const size_t first = state.assigned ? 0 : UPDATE, count = TAG_INFO + 1 - first;
  release();
  size_t selected = 0;
  bool info = false, chosen = false;
  // One move per push: after a redraw the switch is ignored until it has been back at center.
  bool centered = false;
  Serial.println("menu: open");
  showMenu(ITEMS + first, count, selected);
  for (int b = 0; b < BUTTON_COUNT; b++) take(b);
  uint32_t offCenter = millis();
  for (uint32_t last = millis(); !chosen && millis() - last < MENU_TIMEOUT_MS; delay(5)) {
    bool down = take(DOWN), up = take(UP), select = take(SELECT);
    const bool back = take(HANDLE);
    if (!centered) {
      down = up = select = false;
      if (isDown(PIN_UP) || isDown(PIN_DOWN) || isDown(PIN_SELECT)) offCenter = millis();
      centered = millis() - offCenter >= CENTERED_MS;
    }
    if (!down && !up && !select && !back) continue;
    if (info) {
      if (!back && !select) continue;
      info = false;
    } else if (back) {
      break;
    } else if (down || up) {
      selected = (selected + (down ? 1 : count - 1)) % count;  // wraps around at both ends
    } else if (select) {
      info = first + selected == TAG_INFO;
      chosen = !info;
    }
    if (info) showTagInfo();
    else if (!chosen) showMenu(ITEMS + first, count, selected);
    centered = false;
    last = offCenter = millis();
  }
  Serial.printf("menu: closed, %s\n", chosen ? ITEMS[first + selected] : "nothing chosen");
  // Without this, the press that closed the menu could count as something else.
  waitForRelease();
  for (int b = 0; b < BUTTON_COUNT; b++) take(b);
  if (chosen && first + selected < UPDATE) {
    press(*KINDS[selected]);
    return;
  }
  if (chosen) startSync(true);
  render(chosen);
}

// Pressing again because nothing seemed to happen shouldn't log it twice.
bool isRepeat(const Kind &kind, const Timer &timer) {
  const int64_t age = now() - timer.last;
  if (!timer.last || age < -5 || age >= REPEAT_SECONDS) return false;
  Serial.printf("button: %s again, ignored\n", kind.type);
  return true;
}

// Handles waiting presses, saving each before anything slow happens. Returns true if there were any.
bool handleButtons() {
  if (!wifi.ssid[0]) return false;  // nothing works until the Pi has set it up
  const bool feed = take(FEED), bottom = !feed && take(HANDLE);
  if (feed || bottom) {
    if (!state.assigned) {
      startSync(true);
      render(true);
    } else if (bottom && held) {
      undo();
    } else if (feed ? !isRepeat(FED, state.feed) : !isRepeat(HANDLED, state.handle)) {
      press(feed ? FED : HANDLED);
    }
    return true;
  }
  if (take(UP) + take(DOWN) + take(SELECT)) {
    openMenu();
    return true;
  }
  return false;
}

void sleepNow() {
  epdSleep();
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
    for (const Timer *t : {&state.feed, &state.clean, &state.handle}) {
      if (clockSet() && state.assigned && t->days && !isDue(*t)) seconds = min<int64_t>(seconds, dueTime(*t) - now());
    }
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
  const char *url = "http://critterdex.local/animals/3";
  const Status fine[3] = {{"FED", false}, {"CLEAN", false}, {"HAPPY", false}},
               alert[3] = {{"HUNGRY", true}, {"DIRTY", true}, {"LONELY", true}},
               shed[3] = {{"JUST FED", false}, {"DIRTY", true}, {"IN SHED", true}};
  const auto show = [&](const char *name, const Status(&s)[3], const char *undo, const char *badge, bool quick) {
    AnimalView v{name, url, {s[0], s[1], s[2]}, undo, badge};
    showAnimal(v, quick);
    delay(1500);
  };
  show("Zuul", alert, nullptr, nullptr, false);
  show("Zuul", fine, FED.undo, nullptr, true);
  show("Zuul", fine, nullptr, nullptr, false);
  show("Sir Reginald Fluffington the Third, Esq.", shed, SHED.undo, nullptr, false);
  show("Gypsy", shed, REFUSED.undo, "NOT SENT", false);
  show("Gypsy", shed, nullptr, "NOT SENT", false);
  static const char *const items[] = {"Clean", "Refused food", "In shed", "Shed complete", "Update", "Tag info"};
  for (size_t i = 0; i < 6; i++) showMenu(items, 6, i);
  lastSync = 1798336140;
  signalDbm = -48;
  showTagInfo();
  showMessage("New tag", "AA:BB:CC:DD:EE:FF", "Assign it on the web page,", "then press the top button.");
  show("Zuul", fine, nullptr, nullptr, false);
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
  if (!cold) recallScreen([] { render(); });
  if (!wifi.ssid[0]) render();
  else if (!wakePins) startSync(false);
  uint32_t active = millis();
  while (true) {
    checkForSetup();
    if (handleButtons()) active = millis();
    const bool synced = finishSync(), over = held && millis() - heldAt >= UNDO_MS;
    if (over) release();
    if (over || synced) {
      render(held);
      active = millis();
    }
    const uint32_t idle = millis() - active;
    if (!syncing && !held && idle > (!wifi.ssid[0] ? SETUP_MS : anyDown() ? STUCK_BUTTON_MS : AWAKE_MS)) break;
    delay(10);
  }
  sleepNow();
}

void loop() { delay(1000); }

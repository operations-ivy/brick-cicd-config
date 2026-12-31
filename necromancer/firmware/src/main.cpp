// The rescue stick (README, "Necromancer, the rescue stick"): plugged into a host, it shows
// what that host says about itself, keeps the report on its SD card, serves it
// read-only over Wi-Fi, and after a PIN signs one of a few rescue commands.
//
// One JSON object per line, both ways. The host sends reports, each with a
// fresh nonce; the stick answers a rescue with an ECDSA signature over
// "necromancer|<host>|<nonce>|<command>". The private key is made here and
// never leaves; the host knows only the public half. Nothing arriving over
// Wi-Fi or USB can start a command: only the button can. Its own Wi-Fi network,
// for a phone, is off until the menu turns it on.
#include <Arduino.h>
#include <ArduinoJson.h>
#include <DNSServer.h>
#include <Preferences.h>
#include <SD_MMC.h>
#include <WebServer.h>
#include <WiFi.h>
#include <esp_random.h>
#include <mbedtls/pk.h>
#include <mbedtls/sha256.h>

#define LGFX_USE_V1
#include <LovyanGFX.hpp>

#include "icons.h"
#include "terminus.h"
#include "wifi_settings.h"

namespace colour {  // docs/theme.md
constexpr uint32_t back = 0x111318, raised = 0x1a202b, text = 0x93b3d7, dim = 0x5a6a80;
constexpr uint32_t blue = 0x3e9fe1, violet = 0x9b60e4, ok = 0x6fb3a0, warn = 0xcfd2a8, bad = 0xc25f73;
}  // namespace colour

constexpr int kButton = 0, kLight = 38;
constexpr uint32_t kHoldMs = 900, kStaleMs = 90000;
constexpr int kPinDigits = 4, kPinTries = 5;
constexpr int kNativeW = 172, kNativeH = 320, kMargin = 6, kLine = 17;  // the panel's own size
int kWidth = kNativeW, kHeight = kNativeH;  // the canvas now, which rotation may swap
int kFooter = kNativeH - 2 * kLine - 3;

class Screen : public lgfx::LGFX_Device {
    lgfx::Panel_ST7789 panel;
    lgfx::Bus_SPI bus;
    lgfx::Light_PWM light;

  public:
    Screen() {
        auto wires = bus.config();
        wires.spi_host = SPI2_HOST;
        wires.freq_write = 40000000;
        wires.pin_sclk = 40;
        wires.pin_mosi = 45;
        wires.pin_miso = -1;
        wires.pin_dc = 41;
        bus.config(wires);
        panel.setBus(&bus);
        auto glass = panel.config();
        glass.pin_cs = 42;
        glass.pin_rst = 39;
        glass.panel_width = kNativeW;
        glass.panel_height = kNativeH;
        glass.offset_x = 34;
        glass.invert = true;
        glass.readable = false;
        panel.config(glass);
        auto glow = light.config();
        glow.pin_bl = 48;
        light.config(glow);
        panel.setLight(&light);
        setPanel(&panel);
    }
};

struct Rescue {
    const char* command;
    const char* label;
};
constexpr Rescue kRescues[] = {
    {"open-ssh", "Open SSH for 1 hour"},
    {"restart-teleport", "Restart Teleport"},
    {"restart-network", "Restart networking"},
    {"reboot", "Reboot this host"},
};
constexpr int kRescueCount = sizeof(kRescues) / sizeof(kRescues[0]);

constexpr int kPhoneItem = kRescueCount, kRotateItem = kRescueCount + 1, kBackItem = kRescueCount + 2;
constexpr char kPhoneNetwork[] = "necromancer";

enum class View { report, menu, pin, message, phone, rotate };

Screen screen;
LGFX_Sprite canvas(&screen);
Preferences store;
WebServer web(80);
DNSServer names;
mbedtls_pk_context key;
JsonDocument report;
String line, nonce, host, message;
View view = View::report;
int page = 0, choice = 0, pinAt = 0, rotation = 2, turnChoice = 0;
char pinTyped[kPinDigits + 1], pinFirst[kPinDigits + 1];
bool choosingPin = false, confirmingPin = false, haveCard = false, phoneOn = false, dirty = true;
uint32_t reportAt = 0, messageUntil = 0;
constexpr int kHistory = 72;
int8_t cpuHist[kHistory], memHist[kHistory];
int histHead = 0, histCount = 0;

int randomBytes(void*, unsigned char* out, size_t size) {
    esp_fill_random(out, size);
    return 0;
}

String hex(const uint8_t* data, size_t size) {
    String out;
    for (size_t at = 0; at < size; at++) out += "0123456789abcdef"[data[at] >> 4], out += "0123456789abcdef"[data[at] & 15];
    return out;
}

void sha256(const String& text, uint8_t* out) {
    mbedtls_sha256(reinterpret_cast<const uint8_t*>(text.c_str()), text.length(), out, 0);
}

// Wi-Fi must be on first: it feeds the random number generator.
void loadKey() {
    mbedtls_pk_init(&key);
    uint8_t der[256];
    size_t size = store.getBytes("key", der, sizeof der);
    if (size && mbedtls_pk_parse_key(&key, der, size, nullptr, 0, randomBytes, nullptr) == 0) return;
    mbedtls_pk_free(&key);
    mbedtls_pk_init(&key);
    mbedtls_pk_setup(&key, mbedtls_pk_info_from_type(MBEDTLS_PK_ECKEY));
    mbedtls_ecp_gen_key(MBEDTLS_ECP_DP_SECP256R1, mbedtls_pk_ec(key), randomBytes, nullptr);
    int written = mbedtls_pk_write_key_der(&key, der, sizeof der);  // written at the end of der
    if (written > 0) store.putBytes("key", der + sizeof der - written, written);
    memset(der, 0, sizeof der);
}

String pinHash(const char* pin) {
    String salt = store.getString("salt");
    uint8_t digest[32];
    sha256(salt + pin, digest);
    return hex(digest, sizeof digest);
}

void say(const String& text, uint32_t ms = 4000) {
    message = text;
    messageUntil = millis() + ms;
    view = View::message;
    dirty = true;
}

void sendRescue() {
    const char* command = kRescues[choice].command;
    if (nonce.isEmpty()) return say("No host is listening.");
    uint8_t digest[32], signature[MBEDTLS_PK_SIGNATURE_MAX_SIZE];
    size_t size = 0;
    sha256("necromancer|" + host + "|" + nonce + "|" + command, digest);
    if (mbedtls_pk_sign(&key, MBEDTLS_MD_SHA256, digest, sizeof digest, signature, sizeof signature, &size, randomBytes, nullptr))
        return say("Couldn't sign the command.");
    JsonDocument out;
    out["type"] = "command";
    out["command"] = command;
    out["nonce"] = nonce;
    out["signature"] = hex(signature, size);
    serializeJson(out, Serial);
    Serial.println();
    nonce = "";  // one use
    say("Sent to " + host + ". Waiting...", 60000);
}

String phonePassword() {  // this stick's own, made once
    String password = store.getString("phone");
    if (password.length()) return password;
    const char letters[] = "abcdefghjkmnpqrstuvwxyz23456789";
    for (int at = 0; at < 12; at++) password += letters[esp_random() % (sizeof letters - 1)];
    store.putString("phone", password);
    return password;
}

void phoneWifi(bool on) {
    if (on == phoneOn) return;
    if (on) {
        // One radio: looking for a missing house network would keep dropping the phone.
        WiFi.setAutoReconnect(false);
        if (!WiFi.isConnected()) WiFi.disconnect();
        WiFi.mode(WiFi.isConnected() ? WIFI_AP_STA : WIFI_AP);
        if (!WiFi.softAP(kPhoneNetwork, phonePassword(), 1, 0, 2)) return say("Couldn't start the phone Wi-Fi.");
        names.start(53, "*", WiFi.softAPIP());  // every name leads here, so the page opens by itself
    } else {
        names.stop();
        WiFi.softAPdisconnect(true);
        WiFi.mode(WIFI_STA);
        WiFi.setAutoReconnect(true);
        if (!WiFi.isConnected()) WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    }
    phoneOn = on;
}

void askPin(bool choose) {
    choosingPin = choose;
    confirmingPin = false;
    pinAt = 0;
    strcpy(pinTyped, "0000");
    view = View::pin;
}

void pinDone() {
    if (choosingPin && !confirmingPin) {
        strcpy(pinFirst, pinTyped);
        strcpy(pinTyped, "0000");
        confirmingPin = true;
        pinAt = 0;
        return;
    }
    if (choosingPin) {
        if (strcmp(pinFirst, pinTyped)) return say("The PINs didn't match. Try again.");
        uint8_t salt[16];
        esp_fill_random(salt, sizeof salt);
        store.putString("salt", hex(salt, sizeof salt));
        store.putString("pin", pinHash(pinTyped));
        store.putInt("wrong", 0);
        return say("PIN set. Now choose the rescue again.");
    }
    int wrong = store.getInt("wrong", 0) + 1;
    store.putInt("wrong", wrong);  // counted before the check, so pulling the plug doesn't help
    if (pinHash(pinTyped) == store.getString("pin")) {
        store.putInt("wrong", 0);
        return sendRescue();
    }
    if (wrong < kPinTries) return say("Wrong PIN. " + String(kPinTries - wrong) + " tries left.");
    store.remove("key");
    store.remove("pin");
    store.putInt("wrong", 0);
    loadKey();
    say("Too many tries. This stick's key is erased; enrol it again.", 15000);
}

void applyRotation(int turn);

void pressed(bool held) {
    dirty = true;
    switch (view) {
        case View::message: view = View::report; break;
        case View::report:
            if (held) choice = 0, view = View::menu;
            else page++;
            break;
        case View::menu:
            if (!held) choice = (choice + 1) % (kBackItem + 1);
            else if (choice == kBackItem) view = View::report;
            else if (choice == kPhoneItem) view = View::phone, phoneWifi(true);
            else if (choice == kRotateItem) turnChoice = 1, view = View::rotate;
            else askPin(!store.isKey("pin"));
            break;
        case View::rotate:
            if (!held) turnChoice = (turnChoice + 1) % 3;  // counter-clockwise, clockwise, back
            else if (turnChoice == 2) choice = 0, view = View::menu;
            else applyRotation(rotation + (turnChoice == 1 ? 1 : -1));  // stay here to keep turning
            break;
        case View::phone:
            view = View::report;
            if (held) phoneWifi(false);
            break;
        case View::pin:
            if (!held) pinTyped[pinAt] = pinTyped[pinAt] == '9' ? '0' : pinTyped[pinAt] + 1;
            else if (++pinAt == kPinDigits) pinDone();
            break;
    }
}

uint32_t levelColour(const char* level) {
    if (!strcmp(level, "bad")) return colour::bad;
    if (!strcmp(level, "warn")) return colour::warn;
    return colour::ok;
}

void bar(const String& left, const String& right, uint32_t ink) {
    canvas.fillRect(0, 0, kWidth, 28, colour::raised);
    canvas.setFont(&Terminus24);
    canvas.setTextColor(ink);
    canvas.drawString(left, kMargin, 2);
    canvas.setFont(&Terminus16);
    canvas.setTextColor(colour::dim);
    canvas.drawRightString(right, kWidth - kMargin, 6);
}

bool drawIcon(const char* name, int left, int top, uint32_t ink) {
    for (const Icon& icon : kIcons) {
        if (strcmp(icon.name, name)) continue;
        for (int down = 0; down < kIconSize; down++)
            for (int across = 0; across < kIconSize; across++)
                if (icon.rows[down][across] == '#') canvas.drawPixel(left + across, top + down, ink);
        return true;
    }
    return false;
}

// Draws text from `top`, broken at spaces where it can be, and stops at the
// footer; returns the next free line.
int wrapped(const String& text, int top, int left = kMargin, int right = kWidth - kMargin) {
    int length = text.length(), columns = (right - left) / 8;  // Terminus16 is 8 wide
    for (int from = 0; from < length && top + kLine <= kFooter; top += kLine) {
        int to = min(from + columns, length);
        if (to < length) {
            int space = text.lastIndexOf(' ', to);
            if (space > from) to = space;
        }
        canvas.drawString(text.substring(from, to), left, top);
        from = to;
        while (from < length && text[from] == ' ') from++;
    }
    return top;
}

void footer(const String& upper, const String& lower) {
    canvas.setTextColor(colour::dim);
    canvas.drawString(upper, kMargin, kFooter);
    canvas.drawString(lower, kMargin, kFooter + kLine);
}

void placeFooter(const String& upper) {
    bool online = WiFi.isConnected();
    footer(upper, "");
    drawIcon("wifi", kMargin, kFooter + kLine + 1, colour::dim);
    if (online) canvas.drawString(WiFi.localIP().toString(), kMargin + 18, kFooter + kLine);
    else drawIcon("no", kMargin + 18, kFooter + kLine + 1, colour::dim);
}

// A slim gauge: a track with `fill` percent lit in the row's colour.
void gauge(int left, int top, int width, int fill, uint32_t ink) {
    canvas.fillRect(left, top, width, 4, colour::raised);
    int lit = width * (fill < 0 ? 0 : fill > 100 ? 100 : fill) / 100;
    if (lit > 0) canvas.fillRect(left, top, lit, 4, ink);
}

// A filled line graph of one ring buffer, oldest to newest, 0..100 up the box.
void sparkline(const String& label, const int8_t* ring, int top, int height) {
    int left = kMargin + 34, width = kWidth - kMargin - left;
    canvas.setFont(&Terminus16);
    canvas.setTextColor(colour::dim);
    canvas.drawString(label, kMargin, top + height - 14);
    canvas.drawRect(left, top, width, height, colour::raised);
    int previousX = -1, previousY = -1;
    for (int at = 0; at < histCount; at++) {
        int index = (histHead - histCount + at + kHistory * 2) % kHistory;
        int value = ring[index];
        if (value < 0) continue;
        int x = left + (histCount <= 1 ? width : width * at / (histCount - 1));
        int y = top + height - 1 - (height - 2) * (value > 100 ? 100 : value) / 100;
        uint32_t ink = value >= 90 ? colour::bad : value >= 70 ? colour::warn : colour::ok;
        canvas.drawLine(x, top + height - 1, x, y, (ink & 0xfefefe) >> 1);  // dim area under the curve
        if (previousX >= 0) canvas.drawLine(previousX, previousY, x, y, ink);
        canvas.fillRect(x - (x == left + width ? 1 : 0), y - 1, 2, 2, ink);  // the point
        previousX = x;
        previousY = y;
    }
}

void drawReport() {
    JsonArray pages = report["pages"];
    if (pages.isNull() || !pages.size()) {
        bar("necromancer", "", colour::blue);
        canvas.setTextColor(colour::text);
        int top = wrapped("Plug me into a host.", 40);
        canvas.setTextColor(colour::dim);
        wrapped(millis() < 45000 ? "Waiting for its report..." : "No report. This host isn't set up for me, or Linux isn't running.", top + 6);
        placeFooter(haveCard ? "SD card ready" : "no SD card");
        return;
    }
    page %= pages.size();
    JsonObject shown = pages[page];
    bool stale = millis() - reportAt > kStaleMs;
    bar(shown["title"] | "", String(page + 1) + "/" + pages.size(), stale ? colour::dim : levelColour(shown["level"] | "ok"));
    bool health = !strcmp(shown["title"] | "", "Health");
    int top = 33;
    for (JsonObject row : shown["rows"].as<JsonArray>()) {
        uint32_t ink = !strcmp(row["level"] | "", "ok") ? colour::text : levelColour(row["level"] | "ok");
        canvas.setTextColor(ink);
        if (top + kLine > kFooter) break;
        bool icon = drawIcon(row["icon"] | "", kMargin, top + 1, ink);
        bool mark = drawIcon(row["mark"] | "", kWidth - kMargin - kIconSize, top + 1, ink);
        top = wrapped(row["text"] | "", top, icon ? kMargin + 18 : kMargin, mark ? kWidth - kMargin - 16 : kWidth - kMargin);
        if (row["fill"].is<int>()) {
            gauge(icon ? kMargin + 18 : kMargin, top, kWidth - kMargin - (icon ? kMargin + 18 : kMargin), row["fill"] | 0, ink);
            top += 6;
        }
        top += 2;
    }
    // Two live sparklines fill the room left on the Health page.
    if (health && histCount > 1 && kFooter - top >= 40) {
        int height = (kFooter - top - 6) / 2;
        if (height > 40) height = 40;
        sparkline("CPU", cpuHist, top + 2, height);
        sparkline("MEM", memHist, top + 6 + height, height);
    }
    placeFooter(stale ? "host went quiet" : host);
}

const char* menuLabel(int item) {
    if (item == kBackItem) return "Back";
    if (item == kRotateItem) return "Rotate screen";
    if (item == kPhoneItem) return "Phone Wi-Fi";
    return kRescues[item].label;
}

void drawMenu() {
    bar("Rescue", "", colour::violet);
    int count = kBackItem + 1, rowStep = 26, startTop = 52;
    int visible = (kFooter - startTop) / rowStep;
    if (visible < 1) visible = 1;
    int first = count <= visible ? 0 : min(max(choice - visible / 2, 0), count - visible);  // keep the choice in view
    for (int item = first; item < first + visible && item < count; item++) {
        int top = startTop + (item - first) * rowStep;
        if (item == choice) canvas.fillRect(0, top - 4, kWidth, rowStep - 2, colour::blue);
        canvas.setTextColor(item == choice ? colour::back : colour::text);
        canvas.drawString(menuLabel(item), kMargin, top);
    }
    if (first + visible < count) canvas.fillTriangle(kWidth - 12, kFooter - 6, kWidth - 4, kFooter - 6, kWidth - 8, kFooter, colour::dim);
    footer("tap:  next", "hold: choose");
}

// A circular arrow, drawn point by point so it doesn't depend on arc-angle
// conventions: a dim full track, a bright sweep, and a filled arrowhead.
void arcArrow(int cx, int cy, int radius, bool clockwise, bool chosen) {
    const float pi = 3.14159265f, top = -pi / 2, gap = 0.95f;  // the opening sits at the top
    int thick = max(4, radius / 4);
    uint32_t ink = chosen ? colour::blue : colour::dim;
    for (float step = 0; step <= 2 * pi; step += 0.04f)  // the track
        canvas.fillCircle(cx + radius * cosf(step), cy + radius * sinf(step), 1, colour::raised);
    float from = top + gap / 2, to = top - gap / 2 + 2 * pi;  // clockwise sweep (angle grows clockwise, y is down)
    for (float step = from; step <= to; step += 0.02f) {
        float at = clockwise ? step : 2 * top - step;  // mirror for counter-clockwise
        canvas.fillCircle(cx + radius * cosf(at), cy + radius * sinf(at), thick / 2.0f, ink);
    }
    float head = clockwise ? from : 2 * top - from;         // the moving end, where the head points
    float tangent = head + (clockwise ? -pi / 2 : pi / 2);  // along the direction of travel
    float hx = cx + radius * cosf(head), hy = cy + radius * sinf(head);
    float wing = thick + 6, nose = thick + 9;
    canvas.fillTriangle(hx + nose * cosf(tangent), hy + nose * sinf(tangent),
                        hx + wing * cosf(head), hy + wing * sinf(head),
                        hx - wing * cosf(head), hy - wing * sinf(head), ink);
}

void drawRotate() {
    bar("Rotate", "", colour::violet);
    int midY = (30 + kFooter - 24) / 2;
    int leftX = kWidth / 4, rightX = 3 * kWidth / 4;
    int radius = min(kWidth / 4 - 10, (kFooter - 24 - 40) / 2);
    if (radius > 54) radius = 54;
    arcArrow(leftX, midY, radius, false, turnChoice == 0);   // counter-clockwise
    arcArrow(rightX, midY, radius, true, turnChoice == 1);   // clockwise
    if (turnChoice == 2) canvas.fillRect(0, kFooter - 24, kWidth, 22, colour::blue);
    canvas.setFont(&Terminus16);
    canvas.setTextColor(turnChoice == 2 ? colour::back : colour::dim);
    canvas.drawCenterString("Back", kWidth / 2, kFooter - 22);
    footer(turnChoice == 2 ? "hold: back" : "hold: turn the screen", "tap:  choose");
}

void drawPin() {
    bar(choosingPin ? (confirmingPin ? "Repeat PIN" : "Choose a PIN") : "PIN", "", colour::violet);
    if (!choosingPin) {
        canvas.drawString(kRescues[choice].label, kMargin, 40);
        canvas.drawString(host, kMargin, 40 + kLine);
    }
    canvas.setFont(&Terminus24);
    int boxes = kPinDigits * 40 - 6, originX = (kWidth - boxes) / 2, boxY = (30 + kFooter) / 2 - 21;
    for (int digit = 0; digit < kPinDigits; digit++) {
        int left = originX + digit * 40;
        canvas.drawRect(left, boxY, 34, 42, digit == pinAt ? colour::blue : colour::dim);
        canvas.setTextColor(colour::text);
        canvas.drawCenterString(digit < pinAt ? "*" : digit == pinAt ? String(pinTyped[digit]) : String(""), left + 17, boxY + 9);
    }
    canvas.setFont(&Terminus16);
    footer("tap:  count up", "hold: next digit");
}

void drawPhone() {
    bar("Phone Wi-Fi", "", colour::blue);
    String password = phonePassword();
    int side = min(kWidth - 2 * kMargin, kFooter - 34 - 3 * kLine - 8);  // leave room for three lines
    if (side > 170) side = 170;
    int originX = (kWidth - side) / 2;
    canvas.fillRect(originX, 34, side, side, 0xFFFFFF);
    canvas.qrcode("WIFI:T:WPA;S:" + String(kPhoneNetwork) + ";P:" + password + ";;", originX + 6, 40, side - 12, 3);
    int textTop = 34 + side + 6;
    canvas.setTextColor(colour::text);
    canvas.drawString(kPhoneNetwork, kMargin, textTop);
    canvas.drawString(password, kMargin, textTop + kLine);
    canvas.setTextColor(colour::dim);
    canvas.drawString("then " + WiFi.softAPIP().toString(), kMargin, textTop + 2 * kLine);
    footer("tap:  back", "hold: turn off");
}

void draw() {
    canvas.fillScreen(colour::back);
    canvas.setFont(&Terminus16);
    if (view == View::report) drawReport();
    else if (view == View::menu) drawMenu();
    else if (view == View::pin) drawPin();
    else if (view == View::phone) drawPhone();
    else if (view == View::rotate) drawRotate();
    else {
        bar("necromancer", "", colour::blue);
        canvas.setTextColor(colour::text);
        wrapped(message, 40);
    }
    canvas.pushSprite(0, 0);
    uint32_t ink = nonce.isEmpty() && report.isNull() ? colour::blue : levelColour(report["level"] | "ok");
    rgbLedWrite(kLight, (ink >> 16 & 255) / 10, (ink >> 8 & 255) / 10, (ink & 255) / 10);
}

bool plainName(const String& name);

void saveReport() {
    static String saved;  // once per plug-in and host
    if (!haveCard || saved == host) return;
    SD_MMC.mkdir("/necromancer");
    File file = SD_MMC.open("/necromancer/" + host + "-" + (report["stamp"] | "undated") + ".txt", FILE_WRITE);
    if (!file) return;
    file.print(report["text"] | "");
    file.close();
    saved = host;
}

// A line from the sender, kept on the card so a failure survives the host and a
// reboot. The host writes nothing for this; the stick does.
void appendLog(const String& who, const String& text) {
    if (!haveCard || !plainName(who) || text.isEmpty()) return;
    SD_MMC.mkdir("/necromancer");
    File file = SD_MMC.open("/necromancer/log-" + who + ".txt", FILE_APPEND);
    if (!file) return;
    file.println(text);
    file.close();
}

bool plainName(const String& name) {  // it goes into a file name
    if (name.isEmpty() || name.length() > 40) return false;
    for (char letter : name)
        if (!isalnum(letter) && letter != '-') return false;
    return true;
}

void sendHello() {
    uint8_t pem[256];
    JsonDocument out;
    out["type"] = "hello";
    out["wifi"] = WiFi.isConnected() ? WiFi.localIP().toString() : String("");
    out["card"] = haveCard;
    out["pin_set"] = store.isKey("pin");
    if (mbedtls_pk_write_pubkey_pem(&key, pem, sizeof pem) == 0) out["public_key"] = reinterpret_cast<char*>(pem);
    serializeJson(out, Serial);
    Serial.println();
}

String webPage(bool detail);

void received(const String& text) {
    JsonDocument in;
    if (deserializeJson(in, text)) return;
    String type = in["type"] | "";
    if (type == "hello?") return sendHello();
    if (type == "report" && plainName(in["host"] | "") && plainName(in["stamp"] | "")) {
        report = in;
        host = in["host"].as<String>();
        nonce = in["nonce"] | "";
        reportAt = millis();
        saveReport();
        int cpu = -1, mem = -1;
        for (JsonObject page : report["pages"].as<JsonArray>())
            if (!strcmp(page["title"] | "", "Health"))
                for (JsonObject row : page["rows"].as<JsonArray>()) {
                    if (!strcmp(row["icon"] | "", "chip")) cpu = row["fill"] | -1;
                    if (!strcmp(row["icon"] | "", "memory")) mem = row["fill"] | -1;
                }
        if (cpu >= 0 || mem >= 0) {
            cpuHist[histHead] = cpu;
            memHist[histHead] = mem;
            histHead = (histHead + 1) % kHistory;
            if (histCount < kHistory) histCount++;
        }
        dirty = true;
    } else if (type == "result") {
        say(in["text"] | "Done.", 15000);
    } else if (type == "log") {
        appendLog(in["host"] | host, in["text"] | "");
    }
#ifdef STICK_DEBUG
    else if (type == "press") pressed(in["held"] | false);
    else if (type == "rotate") applyRotation(in["turn"] | 2);
    else if (type == "view") {  // jump straight to a page for a screenshot
        String want = in["name"] | "report";
        view = want == "menu" ? View::menu : want == "pin" ? View::pin : want == "phone" ? View::phone : want == "rotate" ? View::rotate : View::report;
        choice = in["choice"] | 0; turnChoice = in["turn"] | 1; dirty = true;
    }
    else if (type == "phone-page") Serial.println("PAGE " + hex(reinterpret_cast<const uint8_t*>(webPage(true).c_str()), webPage(true).length()));
    else if (type == "files") {
        File folder = SD_MMC.open(in["path"] | "/");
        for (File file = folder.openNextFile(); file; file = folder.openNextFile()) Serial.printf("FILE %s %u\n", file.path(), (unsigned)file.size());
        Serial.println("FILES END");
    } else if (type == "screenshot") {
        draw();
        auto pixels = static_cast<const uint8_t*>(canvas.getBuffer());
        for (int row = 0; row < kHeight; row++) Serial.println("SHOT " + hex(pixels + row * kWidth * 2, kWidth * 2)), Serial.flush();
    }
#endif
}

String escaped(String text) {
    text.replace("&", "&amp;");
    text.replace("<", "&lt;");
    return text;
}

// By the caller's address, not ours: a neighbour on the house network could send
// to 192.168.4.1, but the answers to a 192.168.4.x address only go to the phone.
bool fromPhone() {
    IPAddress caller = web.client().remoteIP(), own = WiFi.softAPIP();
    return phoneOn && caller[0] == own[0] && caller[1] == own[1] && caller[2] == own[2];
}

// The whole report. `detail` (processes, drives, logs) is for a phone on the stick's own network.
String webPage(bool detail) {
    String body = "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>";
    if (!detail) body += "<meta http-equiv=refresh content=15>";  // would close the opened sections
    body += "<title>necromancer</title><style>body{background:#111318;color:#93b3d7;font:16px/1.4 'Terminus (TTF)',monospace;margin:16px;max-width:60em}"
            "h1{color:#3e9fe1;font-size:24px;margin:0}a{color:#3e9fe1}pre{white-space:pre-wrap;overflow-wrap:anywhere}"
            "summary{background:#1a202b;padding:12px;margin-top:8px}.wide{white-space:pre;overflow-x:auto;font-size:13px}</style><h1>" +
            escaped(host.isEmpty() ? "necromancer" : host) + "</h1>";
    if (report.isNull()) return body + "<p>No report yet: plug the stick into a host.</p>";
    if (detail) body += "<p>" + String((millis() - reportAt) / 1000) + " seconds old. <a href=/>Refresh</a></p>";
    body += "<pre>" + escaped(report["text"] | "") + "</pre>";
    if (detail)
        for (JsonObject section : report["detail"].as<JsonArray>())
            body += "<details><summary>" + escaped(section["title"] | "") + "</summary><pre class=wide>" + escaped(section["text"] | "") + "</pre></details>";
    if (detail) body += "<p><a href=/log.txt>what the sender logged</a></p>";
    return body;
}

void startWeb() {
    web.on("/", HTTP_GET, [] { web.send(200, "text/html; charset=utf-8", webPage(fromPhone())); });
    web.on("/report.txt", HTTP_GET, [] { web.send(200, "text/plain; charset=utf-8", report["text"] | ""); });
    web.on("/log.txt", HTTP_GET, [] {
        String name = "/necromancer/log-" + host + ".txt";
        if (!haveCard || host.isEmpty() || !SD_MMC.exists(name)) return web.send(404, "text/plain; charset=utf-8", "no log yet");
        File file = SD_MMC.open(name);
        web.streamFile(file, "text/plain; charset=utf-8");
        file.close();
    });
    web.onNotFound([] {
        if (!fromPhone() || web.method() != HTTP_GET) return web.send(404, "text/plain", "Not found");
        web.sendHeader("Location", "http://" + WiFi.softAPIP().toString() + "/");  // how a phone notices a sign-in page
        web.send(302, "text/plain", "");
    });
    web.begin();
}

// Point the panel a quarter-turn at a time and resize the canvas to match, so
// every page reflows. Kept in NVS, so it survives an unplug.
void applyRotation(int turn) {
    rotation = (turn % 4 + 4) % 4;
    screen.setRotation(rotation);
    kWidth = screen.width();
    kHeight = screen.height();
    kFooter = kHeight - 2 * kLine - 3;
    canvas.deleteSprite();
    canvas.createSprite(kWidth, kHeight);
    store.putInt("rot", rotation);
    dirty = true;
}

void setup() {
    Serial.setRxBufferSize(32768);
    Serial.setTxTimeoutMs(50);  // don't hang where nobody reads the port
    Serial.begin(115200);
    pinMode(kButton, INPUT_PULLUP);
    screen.init();
    screen.setBrightness(160);
    canvas.setColorDepth(16);
    canvas.setPsram(true);
    store.begin("rescue");
    applyRotation(store.getInt("rot", 2));  // 2 is upright portrait
    SD_MMC.setPins(14, 15, 16, 18, 17, 21);
    haveCard = SD_MMC.begin("/sdcard", false, false);
    WiFi.setHostname("necromancer");
    WiFi.mode(WIFI_STA);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    loadKey();
    startWeb();
}

void loop() {
    while (Serial.available()) {
        char letter = Serial.read();
        if (letter == '\n') received(line), line = "";
        else if (line.length() < 30000) line += letter;
    }
    static uint32_t downAt = 0;
    static bool handled = false;
    bool down = digitalRead(kButton) == LOW;
    if (down && !downAt) downAt = millis(), handled = false;
    if (down && !handled && millis() - downAt > kHoldMs) pressed(true), handled = true;
    if (!down && downAt) {
        if (!handled && millis() - downAt > 30) pressed(false);
        downAt = 0;
    }
    if (view == View::message && static_cast<int32_t>(millis() - messageUntil) > 0) view = View::report, dirty = true;
    static uint32_t drawnAt = 0;
    if (dirty || millis() - drawnAt > 2000) draw(), dirty = false, drawnAt = millis();
    if (phoneOn) names.processNextRequest();
    web.handleClient();
    delay(2);
}

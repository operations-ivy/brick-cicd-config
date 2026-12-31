// The rescue stick (README, "The rescue stick"): plugged into a host, it shows
// what that host says about itself, keeps the report on its SD card, serves it
// read-only over Wi-Fi, and after a PIN signs one of a few rescue commands.
//
// One JSON object per line, both ways. The host sends reports, each with a
// fresh nonce; the stick answers a rescue with an ECDSA signature over
// "brick-rescue|<host>|<nonce>|<command>". The private key is made here and
// never leaves; the host knows only the public half. Nothing arriving over
// Wi-Fi or USB can start a command: only the button can.
#include <Arduino.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <SD_MMC.h>
#include <WebServer.h>
#include <WiFi.h>
#include <esp_random.h>
#include <mbedtls/pk.h>
#include <mbedtls/sha256.h>

#define LGFX_USE_V1
#include <LovyanGFX.hpp>

#include "terminus.h"
#include "wifi_settings.h"

namespace colour {  // docs/theme.md
constexpr uint32_t back = 0x111318, raised = 0x1a202b, text = 0x93b3d7, dim = 0x5a6a80;
constexpr uint32_t blue = 0x3e9fe1, violet = 0x9b60e4, ok = 0x6fb3a0, warn = 0xcfd2a8, bad = 0xc25f73;
}  // namespace colour

constexpr int kButton = 0, kLight = 38;
constexpr uint32_t kHoldMs = 900, kStaleMs = 90000;
constexpr int kPinDigits = 4, kPinTries = 5;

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
        glass.panel_width = 172;
        glass.panel_height = 320;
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

enum class View { report, menu, pin, message };

Screen screen;
LGFX_Sprite canvas(&screen);
Preferences store;
WebServer web(80);
mbedtls_pk_context key;
JsonDocument report;
String line, nonce, host, message;
View view = View::report;
int page = 0, choice = 0, pinAt = 0;
char pinTyped[kPinDigits + 1], pinFirst[kPinDigits + 1];
bool choosingPin = false, confirmingPin = false, haveCard = false, dirty = true;
uint32_t reportAt = 0, messageUntil = 0;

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
    sha256("brick-rescue|" + host + "|" + nonce + "|" + command, digest);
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

void pressed(bool held) {
    dirty = true;
    switch (view) {
        case View::message: view = View::report; break;
        case View::report:
            if (held) choice = 0, view = View::menu;
            else page++;
            break;
        case View::menu:
            if (!held) choice = (choice + 1) % (kRescueCount + 1);  // the last one is "Back"
            else if (choice == kRescueCount) view = View::report;
            else askPin(!store.isKey("pin"));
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
    canvas.fillRect(0, 0, 320, 28, colour::raised);
    canvas.setFont(&Terminus24);
    canvas.setTextColor(ink);
    canvas.drawString(left, 6, 2);
    canvas.setFont(&Terminus16);
    canvas.setTextColor(colour::dim);
    canvas.drawRightString(right, 314, 6);
}

void drawReport() {
    JsonArray pages = report["pages"];
    if (pages.isNull() || !pages.size()) {
        bar("brick-rescue", "", colour::blue);
        canvas.setTextColor(colour::text);
        canvas.drawString("Plug me into a host.", 6, 44);
        canvas.setTextColor(colour::dim);
        canvas.drawString("Waiting for its report...", 6, 66);
        canvas.drawString(WiFi.isConnected() ? "http://" + WiFi.localIP().toString() : String("No Wi-Fi"), 6, 128);
        canvas.drawString(haveCard ? "SD card ready" : "No SD card", 6, 148);
        return;
    }
    page %= pages.size();
    JsonObject shown = pages[page];
    bool stale = millis() - reportAt > kStaleMs;
    bar(shown["title"] | "", String(page + 1) + "/" + pages.size(), stale ? colour::dim : levelColour(shown["level"] | "ok"));
    int top = 33;
    for (JsonObject row : shown["rows"].as<JsonArray>()) {
        canvas.setTextColor(!strcmp(row["level"] | "", "ok") ? colour::text : levelColour(row["level"] | "ok"));
        canvas.drawString(row["text"] | "", 6, top);
        top += 17;
    }
    canvas.setTextColor(colour::dim);
    canvas.drawString(stale ? "host went quiet" : host, 6, 154);
    canvas.drawRightString(WiFi.isConnected() ? WiFi.localIP().toString() : String("no Wi-Fi"), 314, 154);
}

void drawMenu() {
    bar("Rescue", host, colour::violet);
    for (int item = 0; item <= kRescueCount; item++) {
        int top = 33 + item * 21;
        if (item == choice) canvas.fillRect(0, top - 2, 320, 20, colour::blue);
        canvas.setTextColor(item == choice ? colour::back : colour::text);
        canvas.drawString(item == kRescueCount ? "Back" : kRescues[item].label, 10, top);
    }
    canvas.setTextColor(colour::dim);
    canvas.drawString("tap: next   hold: choose", 6, 154);
}

void drawPin() {
    bar(choosingPin ? (confirmingPin ? "Repeat the PIN" : "Choose a PIN") : "PIN", choosingPin ? "" : kRescues[choice].label, colour::violet);
    canvas.setFont(&Terminus24);
    for (int digit = 0; digit < kPinDigits; digit++) {
        int left = 76 + digit * 44;
        canvas.drawRect(left, 62, 34, 42, digit == pinAt ? colour::blue : colour::dim);
        canvas.setTextColor(colour::text);
        canvas.drawCenterString(digit < pinAt ? "*" : digit == pinAt ? String(pinTyped[digit]) : String(""), left + 17, 71);
    }
    canvas.setFont(&Terminus16);
    canvas.setTextColor(colour::dim);
    canvas.drawString("tap: count up   hold: next digit", 6, 154);
}

void draw() {
    canvas.fillScreen(colour::back);
    canvas.setFont(&Terminus16);
    if (view == View::report) drawReport();
    else if (view == View::menu) drawMenu();
    else if (view == View::pin) drawPin();
    else {
        bar("brick-rescue", "", colour::blue);
        canvas.setTextColor(colour::text);
        for (int from = 0, top = 48; from < static_cast<int>(message.length()); top += 20) {  // wrap on spaces
            int to = min<int>(from + 38, message.length());
            if (to < static_cast<int>(message.length())) {
                int space = message.lastIndexOf(' ', to);
                if (space > from) to = space;
            }
            canvas.drawString(message.substring(from, to), 6, top);
            from = to + 1;
        }
    }
    canvas.pushSprite(0, 0);
    uint32_t ink = nonce.isEmpty() && report.isNull() ? colour::blue : levelColour(report["level"] | "ok");
    rgbLedWrite(kLight, (ink >> 16 & 255) / 10, (ink >> 8 & 255) / 10, (ink & 255) / 10);
}

void saveReport() {
    static String saved;  // once per plug-in and host
    if (!haveCard || saved == host) return;
    SD_MMC.mkdir("/brick-rescue");
    File file = SD_MMC.open("/brick-rescue/" + host + "-" + (report["stamp"] | "undated") + ".txt", FILE_WRITE);
    if (!file) return;
    file.print(report["text"] | "");
    file.close();
    saved = host;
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
        dirty = true;
    } else if (type == "result") {
        say(in["text"] | "Done.", 15000);
    }
#ifdef STICK_DEBUG
    else if (type == "press") pressed(in["held"] | false);
    else if (type == "files") {
        File folder = SD_MMC.open(in["path"] | "/");
        for (File file = folder.openNextFile(); file; file = folder.openNextFile()) Serial.printf("FILE %s %u\n", file.path(), (unsigned)file.size());
        Serial.println("FILES END");
    } else if (type == "screenshot") {
        draw();
        auto pixels = static_cast<const uint8_t*>(canvas.getBuffer());
        for (int row = 0; row < 172; row++) Serial.println("SHOT " + hex(pixels + row * 640, 640)), Serial.flush();
    }
#endif
}

String escaped(String text) {
    text.replace("&", "&amp;");
    text.replace("<", "&lt;");
    return text;
}

void startWeb() {
    web.on("/", HTTP_GET, [] {
        String body = report.isNull() ? "No report yet: plug the stick into a host." : report["text"] | "";
        web.send(200, "text/html; charset=utf-8",
                 "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><meta http-equiv=refresh content=15>"
                 "<title>brick-rescue</title><style>body{background:#111318;color:#93b3d7;font:16px/1.4 'Terminus (TTF)',monospace;margin:24px}"
                 "h1{color:#3e9fe1;font-size:24px}pre{white-space:pre-wrap}</style><h1>" +
                     escaped(host.isEmpty() ? "brick-rescue" : host) + "</h1><pre>" + escaped(body) + "</pre>");
    });
    web.on("/report.txt", HTTP_GET, [] { web.send(200, "text/plain; charset=utf-8", report["text"] | ""); });
    web.begin();
}

void setup() {
    Serial.setRxBufferSize(32768);
    Serial.setTxTimeoutMs(50);  // don't hang where nobody reads the port
    Serial.begin(115200);
    pinMode(kButton, INPUT_PULLUP);
    screen.init();
    screen.setRotation(1);
    screen.setBrightness(160);
    canvas.setColorDepth(16);
    canvas.setPsram(true);
    canvas.createSprite(320, 172);
    store.begin("rescue");
    SD_MMC.setPins(14, 15, 16, 18, 17, 21);
    haveCard = SD_MMC.begin("/sdcard", false, false);
    WiFi.setHostname("brick-rescue");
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
    web.handleClient();
    delay(2);
}

#include <Arduino.h>
#include <ArduinoJson.h>
#include <BLE.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <Update.h>
#include <WebServer.h>
#include <WiFi.h>
#include <hid/HIDTypes.h>

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstring>

static constexpr const char* FW_VERSION = "2.1-heal-ota";

// Composite BLE HID Report IDs (NO mouse collection -> zero grey cursor on iOS!)
static constexpr uint8_t REPORT_ID_KEYBOARD = 1;
static constexpr uint8_t REPORT_ID_TOUCH = 2;
static constexpr uint8_t REPORT_ID_CONSUMER = 4;
static constexpr uint8_t REPORT_ID_TOUCH_MAX = 5;

// Logical max for native Touch Screen Digitizer coordinates (0..10000)
static constexpr uint16_t TOUCH_MAX = 10000;

// HID Modifier bitmasks
static constexpr uint8_t MOD_LCTRL = 0x01;
static constexpr uint8_t MOD_LSHIFT = 0x02;
static constexpr uint8_t MOD_LALT = 0x04;
static constexpr uint8_t MOD_LGUI = 0x08;

// Consumer Control 1-byte bitfield positions (Report ID 4)
static constexpr uint8_t CONSUMER_VOL_UP = (1 << 0);     // 0xE9
static constexpr uint8_t CONSUMER_VOL_DOWN = (1 << 1);   // 0xEA
static constexpr uint8_t CONSUMER_MUTE = (1 << 2);       // 0xE2
static constexpr uint8_t CONSUMER_PLAY_PAUSE = (1 << 3); // 0xCD
static constexpr uint8_t CONSUMER_POWER = (1 << 4);      // 0x30
static constexpr uint8_t CONSUMER_AC_HOME = (1 << 5);    // 0x0223
static constexpr uint8_t CONSUMER_MENU = (1 << 6);       // 0x0040 (iOS Home/Wake)

// Standard BLE HOGP UUIDs
static constexpr BLEUUID kDevInfoSvcUUID = BLEUUID::from16(0x180A);
static constexpr BLEUUID kHIDSvcUUID = BLEUUID::from16(0x1812);
static constexpr BLEUUID kBatterySvcUUID = BLEUUID::from16(0x180F);

static constexpr BLEUUID kMfgNameUUID = BLEUUID::from16(0x2A29);
static constexpr BLEUUID kPnpIdUUID = BLEUUID::from16(0x2A50);
static constexpr BLEUUID kHIDInfoUUID = BLEUUID::from16(0x2A4A);
static constexpr BLEUUID kReportMapUUID = BLEUUID::from16(0x2A4B);
static constexpr BLEUUID kHIDControlUUID = BLEUUID::from16(0x2A4C);
static constexpr BLEUUID kProtocolModeUUID = BLEUUID::from16(0x2A4E);
static constexpr BLEUUID kReportUUID = BLEUUID::from16(0x2A4D);
static constexpr BLEUUID kBatteryLevelUUID = BLEUUID::from16(0x2A19);

static constexpr BLEUUID kReportRefDescUUID = BLEUUID::from16(0x2908);
static constexpr BLEUUID kExtReportRefDescUUID = BLEUUID::from16(0x2907);

// Composite HID Report Map:
//   ID 1: Standard Keyboard (8 bytes: mod, reserved, k1..k6)
//   ID 2: Multi-Touch Screen Digitizer, 2 fingers (13 bytes: 2×6B + ContactCount)
//   ID 5: Feature Contact Count Maximum (1 byte: 2)
//   ID 4: Consumer Control (1 byte bitfield: VolUp, VolDown, Mute, Play/Pause, Power, AC Home, Menu)
static const uint8_t HID_REPORT_MAP[] = {
    // ── Report ID 1: Keyboard ──
    0x05, 0x01,       // Usage Page (Generic Desktop)
    0x09, 0x06,       // Usage (Keyboard)
    0xA1, 0x01,       // Collection (Application)
    0x85, REPORT_ID_KEYBOARD,
    0x05, 0x07,       //   Usage Page (Key Codes)
    0x19, 0xE0,       //   Usage Minimum (224 - Left Control)
    0x29, 0xE7,       //   Usage Maximum (231 - Right GUI)
    0x15, 0x00,       //   Logical Minimum (0)
    0x25, 0x01,       //   Logical Maximum (1)
    0x75, 0x01,       //   Report Size (1)
    0x95, 0x08,       //   Report Count (8)
    0x81, 0x02,       //   Input (Data, Variable, Absolute) - Modifier byte
    0x95, 0x01,       //   Report Count (1)
    0x75, 0x08,       //   Report Size (8)
    0x81, 0x01,       //   Input (Constant) - Reserved byte
    0x95, 0x06,       //   Report Count (6)
    0x75, 0x08,       //   Report Size (8)
    0x15, 0x00,       //   Logical Minimum (0)
    0x25, 0x65,       //   Logical Maximum (101)
    0x05, 0x07,       //   Usage Page (Key Codes)
    0x19, 0x00,       //   Usage Minimum (0)
    0x29, 0x65,       //   Usage Maximum (101)
    0x81, 0x00,       //   Input (Data, Array) - Key array (6 bytes)
    0xC0,             // End Collection

    // ── Report ID 2 + Feature ID 5: Native Multi-Touch Screen Digitizer ──
    0x05, 0x0D,       // Usage Page (Digitizers)
    0x09, 0x04,       // Usage (Touch Screen)
    0xA1, 0x01,       // Collection (Application)
    0x85, REPORT_ID_TOUCH,

    //   Finger 1
    0x09, 0x22,       //   Usage (Finger)
    0xA1, 0x02,       //   Collection (Logical)
    0x09, 0x42,       //     Usage (Tip Switch)
    0x09, 0x32,       //     Usage (In Range)
    0x15, 0x00,       //     Logical Minimum (0)
    0x25, 0x01,       //     Logical Maximum (1)
    0x75, 0x01,       //     Report Size (1)
    0x95, 0x02,       //     Report Count (2)
    0x81, 0x02,       //     Input (Data, Var, Abs)
    0x95, 0x06,       //     Report Count (6) - padding
    0x81, 0x03,       //     Input (Constant, Var, Abs)
    0x09, 0x51,       //     Usage (Contact Identifier)
    0x15, 0x00,       //     Logical Minimum (0)
    0x25, 0x7F,       //     Logical Maximum (127)
    0x75, 0x08,       //     Report Size (8)
    0x95, 0x01,       //     Report Count (1)
    0x81, 0x02,       //     Input (Data, Var, Abs)
    0x05, 0x01,       //     Usage Page (Generic Desktop)
    0x09, 0x30,       //     Usage (X)
    0x15, 0x00,       //     Logical Minimum (0)
    0x26, 0x10, 0x27, //     Logical Maximum (10000)
    0x35, 0x00,       //     Physical Minimum (0)
    0x46, 0x10, 0x27, //     Physical Maximum (10000)
    0x75, 0x10,       //     Report Size (16)
    0x95, 0x01,       //     Report Count (1)
    0x81, 0x02,       //     Input (Data, Var, Abs)
    0x09, 0x31,       //     Usage (Y)
    0x15, 0x00,       //     Logical Minimum (0)
    0x26, 0x10, 0x27, //     Logical Maximum (10000)
    0x35, 0x00,       //     Physical Minimum (0)
    0x46, 0x10, 0x27, //     Physical Maximum (10000)
    0x75, 0x10,       //     Report Size (16)
    0x95, 0x01,       //     Report Count (1)
    0x81, 0x02,       //     Input (Data, Var, Abs)
    0x05, 0x0D,       //     Usage Page (Digitizers)
    0xC0,             //   End Collection (Logical)

    //   Finger 2
    0x09, 0x22,       //   Usage (Finger)
    0xA1, 0x02,       //   Collection (Logical)
    0x09, 0x42,       //     Usage (Tip Switch)
    0x09, 0x32,       //     Usage (In Range)
    0x15, 0x00,       //     Logical Minimum (0)
    0x25, 0x01,       //     Logical Maximum (1)
    0x75, 0x01,       //     Report Size (1)
    0x95, 0x02,       //     Report Count (2)
    0x81, 0x02,       //     Input (Data, Var, Abs)
    0x95, 0x06,       //     Report Count (6) - padding
    0x81, 0x03,       //     Input (Constant, Var, Abs)
    0x09, 0x51,       //     Usage (Contact Identifier)
    0x15, 0x00,       //     Logical Minimum (0)
    0x25, 0x7F,       //     Logical Maximum (127)
    0x75, 0x08,       //     Report Size (8)
    0x95, 0x01,       //     Report Count (1)
    0x81, 0x02,       //     Input (Data, Var, Abs)
    0x05, 0x01,       //     Usage Page (Generic Desktop)
    0x09, 0x30,       //     Usage (X)
    0x15, 0x00,       //     Logical Minimum (0)
    0x26, 0x10, 0x27, //     Logical Maximum (10000)
    0x35, 0x00,       //     Physical Minimum (0)
    0x46, 0x10, 0x27, //     Physical Maximum (10000)
    0x75, 0x10,       //     Report Size (16)
    0x95, 0x01,       //     Report Count (1)
    0x81, 0x02,       //     Input (Data, Var, Abs)
    0x09, 0x31,       //     Usage (Y)
    0x15, 0x00,       //     Logical Minimum (0)
    0x26, 0x10, 0x27, //     Logical Maximum (10000)
    0x35, 0x00,       //     Physical Minimum (0)
    0x46, 0x10, 0x27, //     Physical Maximum (10000)
    0x75, 0x10,       //     Report Size (16)
    0x95, 0x01,       //     Report Count (1)
    0x81, 0x02,       //     Input (Data, Var, Abs)
    0x05, 0x0D,       //     Usage Page (Digitizers)
    0xC0,             //   End Collection (Logical)

    //   Contact Count (Input)
    0x09, 0x54,       //   Usage (Contact Count)
    0x15, 0x00,       //   Logical Minimum (0)
    0x25, 0x02,       //   Logical Maximum (2)
    0x75, 0x08,       //   Report Size (8)
    0x95, 0x01,       //   Report Count (1)
    0x81, 0x02,       //   Input (Data, Var, Abs)

    //   Contact Count Maximum (Feature Report ID 5)
    0x85, REPORT_ID_TOUCH_MAX,
    0x09, 0x55,       //   Usage (Contact Count Maximum)
    0x15, 0x00,       //   Logical Minimum (0)
    0x25, 0x02,       //   Logical Maximum (2)
    0x75, 0x08,       //   Report Size (8)
    0x95, 0x01,       //   Report Count (1)
    0xB1, 0x02,       //   Feature (Data, Var, Abs)
    0xC0,             // End Collection (Application)

    // ── Report ID 4: Consumer Control (1-byte bitfield) ──
    0x05, 0x0C,       // Usage Page (Consumer)
    0x09, 0x01,       // Usage (Consumer Control)
    0xA1, 0x01,       // Collection (Application)
    0x85, REPORT_ID_CONSUMER,
    0x15, 0x00,       //   Logical Minimum (0)
    0x25, 0x01,       //   Logical Maximum (1)
    0x75, 0x01,       //   Report Size (1)
    0x95, 0x07,       //   Report Count (7)
    0x09, 0xE9,       //   Usage (Volume Up)
    0x09, 0xEA,       //   Usage (Volume Down)
    0x09, 0xE2,       //   Usage (Mute)
    0x09, 0xCD,       //   Usage (Play/Pause)
    0x09, 0x30,       //   Usage (Power)
    0x0A, 0x23, 0x02, //   Usage (AC Home 0x0223)
    0x09, 0x40,       //   Usage (Menu 0x0040 - iOS Home/Wake)
    0x81, 0x02,       //   Input (Data, Variable, Absolute)
    0x75, 0x01,       //   Report Size (1)
    0x95, 0x01,       //   Report Count (1)
    0x81, 0x01,       //   Input (Constant) - padding
    0xC0              // End Collection
};

static Preferences prefs;
static WebServer server(80);

static String cfgBleName = "UMH-HID";
static String cfgWifiSsid = "";
static String cfgWifiPass = "";

static BLEServer bleServer;
static BLECharacteristic reportKeyboard;
static BLECharacteristic reportTouch;
static BLECharacteristic reportConsumer;
static BLECharacteristic reportTouchMax;
static BLECharacteristic reportBattery;

static volatile bool bleConnected = false;
static volatile bool bleEncrypted = false;
static volatile bool bleBonded = false;
static volatile bool bleAuthOk = false;
static volatile uint16_t bleConnHandle = 0xFFFF;
static volatile uint32_t bleReconnectCount = 0;
static volatile uint32_t txCount = 0;
static volatile uint16_t subKbd = 0;
static volatile uint16_t subTouch = 0;
static volatile uint16_t subConsumer = 0;
static volatile int lastNotifyStatus = -1;

// Touch auto-lift watchdog (prevents stuck finger if browser drops UP packet)
static constexpr uint32_t TOUCH_WATCHDOG_MS = 3500;
static bool touchActive = false;
static uint16_t lastTouchX = 5000;
static uint16_t lastTouchY = 5000;
static unsigned long lastTouchMs = 0;

// Silent BLE keepalive via Battery Service (never wakes screen or types keys)
static constexpr uint32_t BLE_KEEPALIVE_MS = 60000;
static unsigned long lastKeepaliveMs = 0;

// Deferred non-blocking graceful BLE reconnect / reboot state
static bool pendingReconnect = false;
static unsigned long pendingReconnectAtMs = 0;
static uint32_t reconnectPauseMs = 1200;
static volatile bool suppressAutoAdv = false;
static unsigned long resumeAdvAtMs = 0;
static bool pendingReboot = false;
static unsigned long pendingRebootAtMs = 0;

static bool mdnsStarted = false;
static bool httpStarted = false;
static unsigned long lastWifiRetryMs = 0;
static bool otaFailed = false;
static String otaError = "";

static String serialLineBuf;

// ── Helpers ──────────────────────────────────────────────────────────
static inline uint16_t normToTouch(double n) {
  double c = std::max(0.0, std::min(1.0, n));
  return static_cast<uint16_t>(std::lround(c * static_cast<double>(TOUCH_MAX)));
}

static inline int8_t clampI8(int v) {
  return static_cast<int8_t>(std::max(-127, std::min(127, v)));
}

static String sanitizeHostname(const String& name) {
  String out;
  for (size_t i = 0; i < name.length(); ++i) {
    char c = static_cast<char>(std::tolower(static_cast<unsigned char>(name[i])));
    if ((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '-') {
      out += c;
    } else if (c == '_' || c == ' ') {
      out += '-';
    }
  }
  while (out.startsWith("-")) out.remove(0, 1);
  while (out.endsWith("-")) out.remove(out.length() - 1);
  if (out.isEmpty()) out = "umh-hid";
  return out;
}

static void loadConfig() {
  prefs.begin("umh_hid", true);
  cfgBleName = prefs.getString("ble_name", "UMH-HID");
  cfgWifiSsid = prefs.getString("wifi_ssid", "");
  cfgWifiPass = prefs.getString("wifi_pass", "");
  prefs.end();
  if (cfgBleName.isEmpty()) cfgBleName = "UMH-HID";
}

static void saveConfig(const String& bleName, const String& ssid, const String& pass) {
  prefs.begin("umh_hid", false);
  prefs.putString("ble_name", bleName);
  prefs.putString("wifi_ssid", ssid);
  prefs.putString("wifi_pass", pass);
  prefs.end();
  cfgBleName = bleName;
  cfgWifiSsid = ssid;
  cfgWifiPass = pass;
}

static String buildStatusJson() {
  JsonDocument doc;
  doc["ok"] = true;
  doc["fw_version"] = FW_VERSION;
  doc["ble_name"] = cfgBleName;
  doc["ble_connected"] = static_cast<bool>(bleConnected);
  doc["ble_encrypted"] = static_cast<bool>(bleEncrypted);
  doc["ble_bonded"] = static_cast<bool>(bleBonded);
  doc["ble_auth_ok"] = static_cast<bool>(bleAuthOk);
  doc["touch_mode"] = "digitizer";
  doc["sub_kbd"] = static_cast<uint16_t>(subKbd);
  doc["sub_touch"] = static_cast<uint16_t>(subTouch);
  doc["sub_abs"] = static_cast<uint16_t>(subTouch);  // backward-compat alias
  doc["sub_rel"] = 0;
  doc["sub_consumer"] = static_cast<uint16_t>(subConsumer);
  doc["last_notify_status"] = static_cast<int>(lastNotifyStatus);
  bool wifiOk = (WiFi.status() == WL_CONNECTED);
  doc["wifi_connected"] = wifiOk;
  doc["ssid"] = cfgWifiSsid;
  doc["ip"] = wifiOk ? WiFi.localIP().toString() : "";
  doc["mac"] = WiFi.macAddress();
  doc["rssi"] = wifiOk ? WiFi.RSSI() : 0;
  doc["hostname"] = sanitizeHostname(cfgBleName) + ".local";
  doc["uptime_s"] = static_cast<uint32_t>(millis() / 1000UL);
  doc["touch_active"] = touchActive;
  doc["ble_reconnects"] = static_cast<uint32_t>(bleReconnectCount);
  doc["tx_count"] = static_cast<uint32_t>(txCount);
  doc["conn_handle"] = static_cast<uint16_t>(bleConnHandle);
  String out;
  serializeJson(doc, out);
  return out;
}

static BLECharacteristic createEncryptedInputReport(
    BLEService& svc, uint8_t reportId, volatile uint16_t* subCounter) {
  BLECharacteristic chr = svc.createCharacteristic(
      kReportUUID, BLEProperty::Read | BLEProperty::Notify, BLEPermission::ReadEncrypted);
  BLEDescriptor refDesc = chr.createDescriptor(kReportRefDescUUID, BLEPermission::ReadEncrypted);
  uint8_t refVal[2] = {reportId, BLE_HID_REPORT_TYPE_INPUT};
  refDesc.setValue(refVal, sizeof(refVal));
  chr.onSubscribe([subCounter](BLECharacteristic&, const BLEConnInfo&, uint16_t subValue) {
    *subCounter = subValue;
  });
  chr.onStatus([](BLECharacteristic&, BLECharacteristic::NotifyStatus status, uint32_t) {
    lastNotifyStatus = static_cast<int>(status);
  });
  return chr;
}

// ── BLE HOGP Init (Encrypted GATT services required by iOS) ──────────
static void initBleHid() {
  BTStatus st = BLE.begin(cfgBleName.c_str());
  if (!st) {
    Serial.printf("ERR BLE_INIT: %s\n", st.toString());
    return;
  }
  BLE.setPower(9);

  BLESecurity sec = BLE.getSecurity();
  sec.setIOCapability(BLEIOCapability::NoInputNoOutput);
  sec.setAuthenticationMode(true, false, true);  // bonding=true, mitm=false, SC=true
  sec.setInitiatorKeys(BLESecurity::KeyDist::EncKey | BLESecurity::KeyDist::IdKey);
  sec.setResponderKeys(BLESecurity::KeyDist::EncKey | BLESecurity::KeyDist::IdKey);
  sec.onAuthenticationComplete([](const BLEConnInfo& conn, bool success) {
    bleAuthOk = success;
    bleEncrypted = conn.isEncrypted();
    bleBonded = conn.isBonded();
  });

  bleServer = BLE.createServer();
  bleServer.onConnect([](BLEServer srv, const BLEConnInfo& conn) {
    bleConnected = true;
    bleConnHandle = conn.getHandle();
    bleReconnectCount = bleReconnectCount + 1;
    bleEncrypted = conn.isEncrypted();
    bleBonded = conn.isBonded();
    lastKeepaliveMs = millis();
    // Request fast Apple-friendly 15ms BLE connection interval for silky touch drag.
    BLEConnParams fastParams{12, 12, 0, 400};
    srv.updateConnParams(conn.getHandle(), fastParams);
    if (!conn.isEncrypted()) {
      BLE.getSecurity().startSecurity(conn);
    }
  });
  bleServer.onDisconnect([](BLEServer, const BLEConnInfo&, uint8_t) {
    bleConnected = false;
    bleConnHandle = 0xFFFF;
    bleEncrypted = false;
    bleBonded = false;
    bleAuthOk = false;
    touchActive = false;
    subKbd = 0;
    subTouch = 0;
    subConsumer = 0;
    if (!suppressAutoAdv) {
      BLE.startAdvertising();
    }
  });

  // Device Information Service (0x180A)
  BLEService devInfoSvc = bleServer.createService(kDevInfoSvcUUID);
  BLECharacteristic mfgChr =
      devInfoSvc.createCharacteristic(kMfgNameUUID, BLEProperty::Read, BLEPermission::ReadOpen);
  mfgChr.setValue("UniMobileHub");
  BLECharacteristic pnpChr =
      devInfoSvc.createCharacteristic(kPnpIdUUID, BLEProperty::Read, BLEPermission::ReadOpen);
  uint8_t pnpData[7] = {
      0x02,             // USB-IF Vendor ID source
      0xAC, 0x05,       // VID 0x05AC
      0x0A, 0x82,       // PID 0x820A
      0x10, 0x03,       // Version 0x0310
  };
  pnpChr.setValue(pnpData, sizeof(pnpData));

  // Battery Service (0x180F)
  BLEService battSvc = bleServer.createService(kBatterySvcUUID);
  BLECharacteristic battChr = battSvc.createCharacteristic(
      kBatteryLevelUUID, BLEProperty::Read | BLEProperty::Notify, BLEPermission::ReadOpen);
  uint8_t battLevel = 100;
  battChr.setValue(&battLevel, 1);
  reportBattery = battChr;

  // HID Service (0x1812) with ENCRYPTED permissions for iOS HOGP compliance
  BLEService hidSvc = bleServer.createService(kHIDSvcUUID, 45);
  hidSvc.addIncludedService(battSvc);

  BLECharacteristic hidInfoChr =
      hidSvc.createCharacteristic(kHIDInfoUUID, BLEProperty::Read, BLEPermission::ReadEncrypted);
  uint8_t hidInfo[4] = {0x11, 0x01, 0x00, 0x03};  // HID 1.11, country=0, flags=RemoteWake|NormallyConnectable
  hidInfoChr.setValue(hidInfo, sizeof(hidInfo));

  BLECharacteristic reportMapChr =
      hidSvc.createCharacteristic(kReportMapUUID, BLEProperty::Read, BLEPermission::ReadEncrypted);
  reportMapChr.setValue(HID_REPORT_MAP, sizeof(HID_REPORT_MAP));
  BLEDescriptor extRef =
      reportMapChr.createDescriptor(kExtReportRefDescUUID, BLEPermission::ReadEncrypted);
  uint8_t battUuid16[2] = {0x19, 0x2A};  // 0x2A19 little-endian
  extRef.setValue(battUuid16, sizeof(battUuid16));

  hidSvc.createCharacteristic(
      kHIDControlUUID, BLEProperty::WriteNR, BLEPermission::WriteEncrypted);

  BLECharacteristic protoChr = hidSvc.createCharacteristic(
      kProtocolModeUUID, BLEProperty::Read | BLEProperty::WriteNR, BLEPermission::ReadWriteEncrypted);
  uint8_t protocolMode = 1;  // Report Protocol Mode
  protoChr.setValue(&protocolMode, 1);

  reportKeyboard = createEncryptedInputReport(hidSvc, REPORT_ID_KEYBOARD, &subKbd);
  reportTouch = createEncryptedInputReport(hidSvc, REPORT_ID_TOUCH, &subTouch);
  reportConsumer = createEncryptedInputReport(hidSvc, REPORT_ID_CONSUMER, &subConsumer);

  reportTouchMax = hidSvc.createCharacteristic(
      kReportUUID, BLEProperty::Read, BLEPermission::ReadEncrypted);
  BLEDescriptor maxRefDesc =
      reportTouchMax.createDescriptor(kReportRefDescUUID, BLEPermission::ReadEncrypted);
  uint8_t maxRefVal[2] = {REPORT_ID_TOUCH_MAX, BLE_HID_REPORT_TYPE_FEATURE};
  maxRefDesc.setValue(maxRefVal, sizeof(maxRefVal));
  uint8_t maxContacts = 2;
  reportTouchMax.setValue(&maxContacts, 1);

  bleServer.start();

  BLEAdvertising adv = BLE.getAdvertising();
  adv.addServiceUUID(kHIDSvcUUID);
  adv.setAppearance(BLE_APPEARANCE_HID_KEYBOARD);
  adv.setScanResponse(true);
  adv.start();
}

// ── HID Report Senders ───────────────────────────────────────────────
static void sendTouch1(bool active, uint16_t x, uint16_t y, uint8_t contactCount) {
  if (!bleConnected || !reportTouch) return;
  uint8_t report[13] = {0};
  report[0] = active ? 0x03 : 0x00;  // Tip Switch (bit 0) + In Range (bit 1)
  report[1] = 0;                     // Finger 1 Contact ID
  report[2] = static_cast<uint8_t>(x & 0xFF);
  report[3] = static_cast<uint8_t>((x >> 8) & 0xFF);
  report[4] = static_cast<uint8_t>(y & 0xFF);
  report[5] = static_cast<uint8_t>((y >> 8) & 0xFF);
  report[6] = 0;                     // Finger 2 inactive
  report[7] = 1;                     // Finger 2 Contact ID
  report[12] = contactCount;
  reportTouch.setValue(report, sizeof(report));
  reportTouch.notify();
  txCount = txCount + 1;
  lastTouchX = x;
  lastTouchY = y;
  if (active) {
    touchActive = true;
    lastTouchMs = millis();
  } else if (contactCount == 0) {
    touchActive = false;
  }
}

static void sendTouchUp(uint16_t x, uint16_t y) {
  sendTouch1(false, x, y, 1);
  delay(8);
  sendTouch1(false, x, y, 0);
}

static void releaseAllInputs() {
  if (!bleConnected) {
    touchActive = false;
    return;
  }
  if (touchActive) {
    sendTouchUp(lastTouchX, lastTouchY);
  } else {
    sendTouch1(false, lastTouchX, lastTouchY, 0);
  }
  if (reportKeyboard) {
    uint8_t kZero[8] = {0};
    reportKeyboard.setValue(kZero, sizeof(kZero));
    reportKeyboard.notify();
    txCount = txCount + 1;
  }
  if (reportConsumer) {
    uint8_t cZero = 0x00;
    reportConsumer.setValue(&cZero, 1);
    reportConsumer.notify();
    txCount = txCount + 1;
  }
  touchActive = false;
}

static void performGracefulBleDisconnect() {
  releaseAllInputs();
  delay(20);
  if (bleServer) {
    auto conns = bleServer.getConnections();
    for (const auto& c : conns) {
      bleServer.disconnect(c.getHandle(), 0x13);
    }
  }
}

static void sendKeyReport(uint8_t modifier, uint8_t keycode) {
  if (!bleConnected || !reportKeyboard) return;
  uint8_t report[8] = {modifier, 0x00, keycode, 0, 0, 0, 0, 0};
  reportKeyboard.setValue(report, sizeof(report));
  reportKeyboard.notify();
}

static void tapKey(uint8_t modifier, uint8_t keycode, uint32_t holdMs = 20, uint32_t gapMs = 20) {
  if (!bleConnected) return;
  sendKeyReport(modifier, keycode);
  delay(holdMs);
  sendKeyReport(0, 0);
  if (gapMs > 0) delay(gapMs);
}

static void sendConsumerBits(uint8_t bits, uint32_t holdMs = 45) {
  if (!bleConnected || !reportConsumer) return;
  uint8_t down = bits;
  uint8_t up = 0x00;
  reportConsumer.setValue(&down, 1);
  reportConsumer.notify();
  delay(holdMs);
  reportConsumer.setValue(&up, 1);
  reportConsumer.notify();
}

// US Keyboard layout ASCII → (modifier, HID usage code)
static bool asciiToHid(char ch, uint8_t& mod, uint8_t& code) {
  mod = 0;
  code = 0;
  if (ch >= 'a' && ch <= 'z') {
    code = 0x04 + (ch - 'a');
    return true;
  }
  if (ch >= 'A' && ch <= 'Z') {
    mod = MOD_LSHIFT;
    code = 0x04 + (ch - 'A');
    return true;
  }
  if (ch >= '1' && ch <= '9') {
    code = 0x1E + (ch - '1');
    return true;
  }
  switch (ch) {
    case '0': code = 0x27; return true;
    case '\n': case '\r': code = 0x28; return true;
    case '\b': code = 0x2A; return true;
    case '\t': code = 0x2B; return true;
    case ' ': code = 0x2C; return true;
    case '-': code = 0x2D; return true;
    case '_': mod = MOD_LSHIFT; code = 0x2D; return true;
    case '=': code = 0x2E; return true;
    case '+': mod = MOD_LSHIFT; code = 0x2E; return true;
    case '[': code = 0x2F; return true;
    case '{': mod = MOD_LSHIFT; code = 0x2F; return true;
    case ']': code = 0x30; return true;
    case '}': mod = MOD_LSHIFT; code = 0x30; return true;
    case '\\': code = 0x31; return true;
    case '|': mod = MOD_LSHIFT; code = 0x31; return true;
    case ';': code = 0x33; return true;
    case ':': mod = MOD_LSHIFT; code = 0x33; return true;
    case '\'': code = 0x34; return true;
    case '"': mod = MOD_LSHIFT; code = 0x34; return true;
    case '`': code = 0x35; return true;
    case '~': mod = MOD_LSHIFT; code = 0x35; return true;
    case ',': code = 0x36; return true;
    case '<': mod = MOD_LSHIFT; code = 0x36; return true;
    case '.': code = 0x37; return true;
    case '>': mod = MOD_LSHIFT; code = 0x37; return true;
    case '/': code = 0x38; return true;
    case '?': mod = MOD_LSHIFT; code = 0x38; return true;
    case '!': mod = MOD_LSHIFT; code = 0x1E; return true;
    case '@': mod = MOD_LSHIFT; code = 0x1F; return true;
    case '#': mod = MOD_LSHIFT; code = 0x20; return true;
    case '$': mod = MOD_LSHIFT; code = 0x21; return true;
    case '%': mod = MOD_LSHIFT; code = 0x22; return true;
    case '^': mod = MOD_LSHIFT; code = 0x23; return true;
    case '&': mod = MOD_LSHIFT; code = 0x24; return true;
    case '*': mod = MOD_LSHIFT; code = 0x25; return true;
    case '(': mod = MOD_LSHIFT; code = 0x26; return true;
    case ')': mod = MOD_LSHIFT; code = 0x27; return true;
    default: return false;
  }
}

static bool handleNamedKey(String key) {
  key.trim();
  key.toLowerCase();
  if (key == "enter" || key == "return") { tapKey(0, 0x28); return true; }
  if (key == "escape" || key == "esc") { tapKey(0, 0x29); return true; }
  if (key == "backspace" || key == "delete") { tapKey(0, 0x2A); return true; }
  if (key == "tab") { tapKey(0, 0x2B); return true; }
  if (key == "space") { tapKey(0, 0x2C); return true; }
  if (key == "right") { tapKey(0, 0x4F); return true; }
  if (key == "left") { tapKey(0, 0x50); return true; }
  if (key == "down") { tapKey(0, 0x51); return true; }
  if (key == "up") { tapKey(0, 0x52); return true; }
  if (key == "home") { tapKey(MOD_LGUI, 0x0B, 40, 20); return true; }                          // Cmd+H
  if (key == "spotlight") { tapKey(MOD_LGUI, 0x2C, 40, 20); return true; }                     // Cmd+Space
  if (key == "appswitch" || key == "recent") { tapKey(MOD_LGUI, 0x2B, 60, 20); return true; }  // Cmd+Tab
  if (key == "lock") { tapKey(MOD_LCTRL | MOD_LGUI, 0x14, 50, 20); return true; }              // Ctrl+Cmd+Q
  if (key == "paste") { tapKey(MOD_LGUI, 0x19, 30, 20); return true; }                         // Cmd+V
  if (key == "copy") { tapKey(MOD_LGUI, 0x06, 30, 20); return true; }                          // Cmd+C
  if (key == "capslock") { tapKey(0, 0x39, 30, 20); return true; }
  if (key == "switch_lang" || key == "globe") { tapKey(MOD_LCTRL, 0x2C, 40, 20); return true; }  // Ctrl+Space
  if (key == "new") { tapKey(MOD_LGUI, 0x11, 40, 20); return true; }                           // Cmd+N
  if (key == "selectall") { tapKey(MOD_LGUI, 0x04, 30, 20); return true; }                     // Cmd+A
  if (key == "cut") { tapKey(MOD_LGUI, 0x1B, 30, 20); return true; }                           // Cmd+X
  if (key == "undo") { tapKey(MOD_LGUI, 0x1D, 30, 20); return true; }                          // Cmd+Z
  if (key == "volumeup") { sendConsumerBits(CONSUMER_VOL_UP); return true; }
  if (key == "volumedown") { sendConsumerBits(CONSUMER_VOL_DOWN); return true; }
  if (key == "mute") { sendConsumerBits(CONSUMER_MUTE); return true; }
  if (key == "playpause") { sendConsumerBits(CONSUMER_PLAY_PAUSE); return true; }
  if (key == "power") { sendConsumerBits(CONSUMER_POWER, 80); return true; }
  if (key == "achome") { sendConsumerBits(CONSUMER_AC_HOME, 60); return true; }
  if (key == "menu" || key == "ios_home") { sendConsumerBits(CONSUMER_MENU, 60); return true; }
  if (key == "wake") { sendConsumerBits(CONSUMER_MENU, 60); delay(250); tapKey(0, 0x2C, 30, 20); return true; }
  return false;
}

static bool resolveComboKey(String key, uint8_t& modOut, uint8_t& codeOut) {
  modOut = 0;
  codeOut = 0;
  if (key.length() == 1) {
    return asciiToHid(key[0], modOut, codeOut);
  }
  key.trim();
  key.toLowerCase();
  if (key == "enter" || key == "return") { codeOut = 0x28; return true; }
  if (key == "escape" || key == "esc") { codeOut = 0x29; return true; }
  if (key == "backspace" || key == "delete") { codeOut = 0x2A; return true; }
  if (key == "tab") { codeOut = 0x2B; return true; }
  if (key == "space") { codeOut = 0x2C; return true; }
  if (key == "capslock") { codeOut = 0x39; return true; }
  if (key == "right") { codeOut = 0x4F; return true; }
  if (key == "left") { codeOut = 0x50; return true; }
  if (key == "down") { codeOut = 0x51; return true; }
  if (key == "up") { codeOut = 0x52; return true; }
  return false;
}

static void performTap(double nx, double ny, uint32_t holdMs) {
  uint16_t x = normToTouch(nx);
  uint16_t y = normToTouch(ny);
  sendTouch1(true, x, y, 1);
  delay(std::max<uint32_t>(15, std::min<uint32_t>(5000, holdMs)));
  sendTouchUp(x, y);
}

static void performSwipe(double nx1, double ny1, double nx2, double ny2,
                         uint32_t durationMs, uint32_t holdEndMs) {
  uint32_t dur = std::max<uint32_t>(40, std::min<uint32_t>(5000, durationMs));
  uint16_t sx = normToTouch(nx1);
  uint16_t sy = normToTouch(ny1);
  uint16_t ex = normToTouch(nx2);
  uint16_t ey = normToTouch(ny2);

  const uint32_t stepDelay = 16;  // paced to iOS BLE 15ms connection interval
  uint32_t steps = std::max<uint32_t>(4, std::min<uint32_t>(45, dur / stepDelay));

  sendTouch1(true, sx, sy, 1);
  delay(stepDelay);
  for (uint32_t i = 1; i <= steps; ++i) {
    double t = static_cast<double>(i) / static_cast<double>(steps);
    uint16_t x = static_cast<uint16_t>(std::lround(sx + (ex - sx) * t));
    uint16_t y = static_cast<uint16_t>(std::lround(sy + (ey - sy) * t));
    sendTouch1(true, x, y, 1);
    delay(stepDelay);
  }
  if (holdEndMs > 0) {
    delay(std::min<uint32_t>(3000, holdEndMs));
  }
  sendTouchUp(ex, ey);
}

// ── HTTP Handlers ────────────────────────────────────────────────────
static void sendJson(int code, const String& payload) {
  server.sendHeader("Access-Control-Allow-Origin", "*");
  server.send(code, "application/json", payload);
}

static bool parseJsonBody(JsonDocument& doc) {
  if (!server.hasArg("plain")) {
    sendJson(400, "{\"ok\":false,\"error\":\"missing_body\"}");
    return false;
  }
  DeserializationError err = deserializeJson(doc, server.arg("plain"));
  if (err) {
    sendJson(400, "{\"ok\":false,\"error\":\"invalid_json\"}");
    return false;
  }
  return true;
}

static bool requireBle() {
  if (!bleConnected) {
    sendJson(503, "{\"ok\":false,\"error\":\"ble_not_connected\"}");
    return false;
  }
  return true;
}

static void initHttpServer() {
  if (httpStarted) return;

  server.on("/health", HTTP_GET, []() {
    sendJson(200, buildStatusJson());
  });

  server.on("/tap", HTTP_POST, []() {
    if (!requireBle()) return;
    JsonDocument doc;
    if (!parseJsonBody(doc)) return;
    double nx = doc["nx"] | 0.5;
    double ny = doc["ny"] | 0.5;
    uint32_t holdMs = doc["hold_ms"] | 60;
    performTap(nx, ny, holdMs);
    sendJson(200, "{\"ok\":true}");
  });

  server.on("/longpress", HTTP_POST, []() {
    if (!requireBle()) return;
    JsonDocument doc;
    if (!parseJsonBody(doc)) return;
    double nx = doc["nx"] | 0.5;
    double ny = doc["ny"] | 0.5;
    uint32_t durMs = doc["duration_ms"] | 800;
    performTap(nx, ny, durMs);
    sendJson(200, "{\"ok\":true}");
  });

  server.on("/doubletap", HTTP_POST, []() {
    if (!requireBle()) return;
    JsonDocument doc;
    if (!parseJsonBody(doc)) return;
    double nx = doc["nx"] | 0.5;
    double ny = doc["ny"] | 0.5;
    performTap(nx, ny, 40);
    delay(65);
    performTap(nx, ny, 40);
    sendJson(200, "{\"ok\":true}");
  });

  server.on("/swipe", HTTP_POST, []() {
    if (!requireBle()) return;
    JsonDocument doc;
    if (!parseJsonBody(doc)) return;
    double nx1 = doc["nx1"] | 0.5;
    double ny1 = doc["ny1"] | 0.7;
    double nx2 = doc["nx2"] | 0.5;
    double ny2 = doc["ny2"] | 0.3;
    uint32_t durMs = doc["duration_ms"] | 300;
    uint32_t holdEndMs = doc["hold_end_ms"] | 0;
    performSwipe(nx1, ny1, nx2, ny2, durMs, holdEndMs);
    sendJson(200, "{\"ok\":true}");
  });

  server.on("/move", HTTP_POST, []() {
    if (!requireBle()) return;
    // No-op in pure Touch Screen digitizer mode (no mouse pointer cursor).
    sendJson(200, "{\"ok\":true,\"touch_mode\":\"digitizer\"}");
  });

  server.on("/rel_move", HTTP_POST, []() {
    if (!requireBle()) return;
    JsonDocument doc;
    if (!parseJsonBody(doc)) return;
    int wheel = doc["wheel"] | 0;
    if (wheel != 0) {
      // Translate scroll wheel into a crisp touch swipe.
      if (wheel > 0) performSwipe(0.5, 0.35, 0.5, 0.65, 160, 0);
      else performSwipe(0.5, 0.65, 0.5, 0.35, 160, 0);
    }
    sendJson(200, "{\"ok\":true,\"touch_mode\":\"digitizer\"}");
  });

  server.on("/touch", HTTP_POST, []() {
    if (!requireBle()) return;
    JsonDocument doc;
    if (!parseJsonBody(doc)) return;
    double nx = doc["nx"] | 0.5;
    double ny = doc["ny"] | 0.5;
    int action = doc["action"] | 0;  // 0=down, 1=up, 2=move
    uint16_t x = normToTouch(nx);
    uint16_t y = normToTouch(ny);
    if (action == 1) {
      sendTouchUp(x, y);
    } else {
      sendTouch1(true, x, y, 1);
    }
    sendJson(200, "{\"ok\":true}");
  });

  server.on("/type", HTTP_POST, []() {
    if (!requireBle()) return;
    JsonDocument doc;
    if (!parseJsonBody(doc)) return;
    const char* text = doc["text"] | "";
    uint32_t delayMs = std::max<uint32_t>(8, std::min<uint32_t>(300, doc["delay_ms"] | 25));
    size_t sent = 0;
    for (const char* p = text; *p; ++p) {
      uint8_t mod = 0, code = 0;
      if (asciiToHid(*p, mod, code)) {
        tapKey(mod, code, std::max<uint32_t>(8, delayMs / 2), delayMs);
        ++sent;
      }
    }
    JsonDocument resp;
    resp["ok"] = true;
    resp["sent"] = sent;
    String out;
    serializeJson(resp, out);
    sendJson(200, out);
  });

  server.on("/key", HTTP_POST, []() {
    if (!requireBle()) return;
    JsonDocument doc;
    if (!parseJsonBody(doc)) return;
    String key = doc["key"] | "";
    if (!handleNamedKey(key)) {
      sendJson(400, "{\"ok\":false,\"error\":\"unknown_key\"}");
      return;
    }
    sendJson(200, "{\"ok\":true}");
  });

  server.on("/combo", HTTP_POST, []() {
    if (!requireBle()) return;
    JsonDocument doc;
    if (!parseJsonBody(doc)) return;
    uint8_t mod = static_cast<uint8_t>(doc["mod"] | 0);
    if (doc["modifiers"].is<JsonArray>()) {
      for (JsonVariant v : doc["modifiers"].as<JsonArray>()) {
        String m = v.as<String>();
        m.trim();
        m.toLowerCase();
        if (m == "ctrl" || m == "control") mod |= MOD_LCTRL;
        else if (m == "shift") mod |= MOD_LSHIFT;
        else if (m == "alt" || m == "option") mod |= MOD_LALT;
        else if (m == "gui" || m == "cmd" || m == "command" || m == "meta") mod |= MOD_LGUI;
      }
    }
    uint8_t code = static_cast<uint8_t>(doc["keycode"] | 0);
    if (code == 0) {
      String key = doc["key"] | "";
      uint8_t keyMod = 0;
      if (!resolveComboKey(key, keyMod, code) || code == 0) {
        sendJson(400, "{\"ok\":false,\"error\":\"invalid_combo\"}");
        return;
      }
      mod |= keyMod;
    }
    uint32_t holdMs = std::max<uint32_t>(10, std::min<uint32_t>(2000, doc["hold_ms"] | 40));
    tapKey(mod, code, holdMs, 20);
    sendJson(200, "{\"ok\":true}");
  });

  server.on("/release-all", HTTP_POST, []() {
    releaseAllInputs();
    sendJson(200, "{\"ok\":true,\"released\":true}");
  });

  server.on("/ble/reconnect", HTTP_POST, []() {
    uint32_t pauseMs = 1200;
    if (server.hasArg("plain")) {
      JsonDocument doc;
      if (!deserializeJson(doc, server.arg("plain"))) {
        pauseMs = std::max<uint32_t>(400, std::min<uint32_t>(5000, doc["delay_ms"] | 1200));
      }
    }
    reconnectPauseMs = pauseMs;
    pendingReconnect = true;
    pendingReconnectAtMs = millis() + 80;
    JsonDocument resp;
    resp["ok"] = true;
    resp["reconnecting"] = true;
    resp["delay_ms"] = pauseMs;
    String out;
    serializeJson(resp, out);
    sendJson(200, out);
  });

  server.on("/reboot", HTTP_POST, []() {
    pendingReboot = true;
    pendingRebootAtMs = millis() + 100;
    sendJson(200, "{\"ok\":true,\"rebooting\":true}");
  });

  server.on("/clear-bonds", HTTP_POST, []() {
    BLE.getSecurity().deleteAllBonds();
    sendJson(200, "{\"ok\":true,\"bonds_cleared\":true}");
  });

  server.on("/rename", HTTP_POST, []() {
    JsonDocument doc;
    if (!parseJsonBody(doc)) return;
    String newName = doc["ble_name"] | "";
    newName.trim();
    if (newName.isEmpty() || newName.length() > 28) {
      sendJson(400, "{\"ok\":false,\"error\":\"invalid_ble_name\"}");
      return;
    }
    bool clearBonds = doc["clear_bonds"] | true;
    saveConfig(newName, cfgWifiSsid, cfgWifiPass);
    if (clearBonds) {
      BLE.getSecurity().deleteAllBonds();
    }
    JsonDocument resp;
    resp["ok"] = true;
    resp["ble_name"] = newName;
    resp["bonds_cleared"] = clearBonds;
    resp["rebooting"] = true;
    String out;
    serializeJson(resp, out);
    sendJson(200, out);
    delay(300);
    ESP.restart();
  });

  // Wi-Fi HTTP OTA firmware upload (multipart form field e.g. "firmware")
  server.on(
      "/ota",
      HTTP_POST,
      []() {
        if (otaFailed || Update.hasError()) {
          JsonDocument errDoc;
          errDoc["ok"] = false;
          errDoc["error"] = otaError.isEmpty() ? String(Update.errorString()) : otaError;
          String out;
          serializeJson(errDoc, out);
          sendJson(500, out);
          return;
        }
        sendJson(200, "{\"ok\":true,\"rebooting\":true}");
        delay(300);
        ESP.restart();
      },
      []() {
        HTTPUpload& upload = server.upload();
        if (upload.status == UPLOAD_FILE_START) {
          otaFailed = false;
          otaError = "";
          if (!Update.begin(UPDATE_SIZE_UNKNOWN)) {
            otaFailed = true;
            otaError = Update.errorString();
          }
        } else if (upload.status == UPLOAD_FILE_WRITE) {
          if (!otaFailed && Update.write(upload.buf, upload.currentSize) != upload.currentSize) {
            otaFailed = true;
            otaError = Update.errorString();
          }
        } else if (upload.status == UPLOAD_FILE_END) {
          if (!otaFailed && !Update.end(true)) {
            otaFailed = true;
            otaError = Update.errorString();
          }
        } else if (upload.status == UPLOAD_FILE_ABORTED) {
          Update.abort();
          otaFailed = true;
          otaError = "aborted";
        }
      });

  server.onNotFound([]() {
    if (server.method() == HTTP_OPTIONS) {
      server.sendHeader("Access-Control-Allow-Origin", "*");
      server.sendHeader("Access-Control-Allow-Methods", "GET,POST,OPTIONS");
      server.sendHeader("Access-Control-Allow-Headers", "Content-Type");
      server.send(204);
      return;
    }
    sendJson(404, "{\"ok\":false,\"error\":\"not_found\"}");
  });

  server.begin();
  httpStarted = true;
}

// ── Wi-Fi Management ─────────────────────────────────────────────────
static void ensureWifi() {
  if (cfgWifiSsid.isEmpty()) return;
  if (WiFi.status() == WL_CONNECTED) {
    if (!mdnsStarted) {
      String host = sanitizeHostname(cfgBleName);
      if (MDNS.begin(host.c_str())) {
        MDNS.addService("http", "tcp", 80);
        mdnsStarted = true;
      }
    }
    if (!httpStarted) initHttpServer();
    return;
  }
  unsigned long now = millis();
  if (lastWifiRetryMs != 0 && now - lastWifiRetryMs < 10000) return;
  lastWifiRetryMs = now;
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(sanitizeHostname(cfgBleName).c_str());
  WiFi.setAutoReconnect(true);
  WiFi.setSleep(false);
  WiFi.begin(cfgWifiSsid.c_str(), cfgWifiPass.c_str());
}

// ── USB-CDC Serial CLI ───────────────────────────────────────────────
static void handleSerialCommand(String line) {
  line.trim();
  if (line.isEmpty()) return;

  if (line == "STATUS") {
    Serial.println(buildStatusJson());
    return;
  }

  if (line == "SCAN") {
    WiFi.mode(WIFI_STA);
    int n = WiFi.scanNetworks(false, false);
    JsonDocument doc;
    JsonArray arr = doc["networks"].to<JsonArray>();
    for (int i = 0; i < n; ++i) {
      JsonObject obj = arr.add<JsonObject>();
      obj["ssid"] = WiFi.SSID(i);
      obj["rssi"] = WiFi.RSSI(i);
      obj["ch"] = WiFi.channel(i);
    }
    WiFi.scanDelete();
    String out;
    serializeJson(doc, out);
    Serial.println(out);
    return;
  }

  if (line.startsWith("CONFIG ")) {
    String rest = line.substring(7);
    int sp1 = rest.indexOf(' ');
    if (sp1 <= 0) {
      Serial.println("ERR USAGE: CONFIG <ble_name> <ssid> <password>");
      return;
    }
    String bleName = rest.substring(0, sp1);
    String rest2 = rest.substring(sp1 + 1);
    int sp2 = rest2.indexOf(' ');
    if (sp2 <= 0) {
      Serial.println("ERR USAGE: CONFIG <ble_name> <ssid> <password>");
      return;
    }
    String ssid = rest2.substring(0, sp2);
    String pass = rest2.substring(sp2 + 1);
    saveConfig(bleName, ssid, pass);
    Serial.println("OK SAVED");
    Serial.flush();
    delay(300);
    ESP.restart();
    return;
  }

  if (line == "CLEAR_BONDS") {
    BLE.getSecurity().deleteAllBonds();
    Serial.println("OK BONDS_CLEARED");
    return;
  }

  if (line == "REBOOT") {
    Serial.println("OK REBOOTING");
    Serial.flush();
    delay(200);
    ESP.restart();
    return;
  }

  Serial.println("ERR UNKNOWN_CMD");
}

static void pollSerial() {
  while (Serial.available() > 0) {
    char c = static_cast<char>(Serial.read());
    if (c == '\r') continue;
    if (c == '\n') {
      handleSerialCommand(serialLineBuf);
      serialLineBuf = "";
    } else if (serialLineBuf.length() < 512) {
      serialLineBuf += c;
    }
  }
}

void setup() {
  Serial.begin(115200);
  delay(200);
  rgbLedWrite(48, 0, 0, 0);
  loadConfig();
  initBleHid();
  if (!cfgWifiSsid.isEmpty()) {
    ensureWifi();
  }
}

void loop() {
  unsigned long now = millis();
  pollSerial();
  ensureWifi();
  if (httpStarted) {
    server.handleClient();
  }

  // Auto-lift watchdog: if a drag/touch loses its UP packet, lift cleanly.
  if (touchActive && bleConnected && static_cast<long>(now - lastTouchMs) >= static_cast<long>(TOUCH_WATCHDOG_MS)) {
    sendTouchUp(lastTouchX, lastTouchY);
  }

  // Silent 60s Battery Service heartbeat so iOS keeps the HOGP link lively.
  if (bleConnected && bleEncrypted && reportBattery &&
      static_cast<long>(now - lastKeepaliveMs) >= static_cast<long>(BLE_KEEPALIVE_MS)) {
    lastKeepaliveMs = now;
    uint8_t lvl = 100;
    reportBattery.setValue(&lvl, 1);
    reportBattery.notify();
  }

  // Non-blocking graceful BLE reconnect (preserves bonds, forces fresh iOS IOHIDDevice)
  if (pendingReconnect && static_cast<long>(now - pendingReconnectAtMs) >= 0) {
    pendingReconnect = false;
    suppressAutoAdv = true;
    performGracefulBleDisconnect();
    resumeAdvAtMs = millis() + reconnectPauseMs;
  }
  if (suppressAutoAdv && resumeAdvAtMs != 0 && static_cast<long>(now - resumeAdvAtMs) >= 0) {
    resumeAdvAtMs = 0;
    suppressAutoAdv = false;
    BLE.startAdvertising();
  }

  // Non-blocking graceful reboot (sends HCI disconnect 0x13 first)
  if (pendingReboot && static_cast<long>(now - pendingRebootAtMs) >= 0) {
    pendingReboot = false;
    suppressAutoAdv = true;
    performGracefulBleDisconnect();
    delay(350);
    ESP.restart();
  }

  delay(1);
}

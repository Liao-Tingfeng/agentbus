/*
 * E1001 USB-Serial 4-Level Grayscale Receiver Firmware
 * Target: Seeed Studio reTerminal E1001 (XIAO ESP32-S3 + 7.5" 800x480 UC8179)
 *
 * Protocol (over CH340 USB-UART bridge on GPIO43 TX / GPIO44 RX @ 460800 baud):
 *   Magic: "E101" (4 bytes) + uint8_t cmd
 *   - cmd 0x01 (PING):
 *       -> replies "PONG <hash12> <psram_kb>\n"
 *   - cmd 0x02 (FRAME_4GRAY):
 *       Header: uint8_t flags (bit0=clear_first) + char hash[12] + uint32_t len (LE, 96000) + uint32_t crc32 (LE)
 *       -> replies "READY\n"
 *       Host streams 96000 bytes (2bpp packed, 4 px/byte MSB-first: 0=black,1=dark,2=light,3=white)
 *       in 4000-byte chunks; firmware sends 'K' after each 4000-byte chunk.
 *       -> verifies IEEE CRC32, renders 4-gray frame, persists hash in NVS,
 *       -> replies "OK <hash12>\n" (or "ERR:<reason>\n" without touching glass).
 *   - cmd 0x03 (CLEAR_WHITE):
 *       -> full BW white wipe, clears NVS hash, replies "OK blank\n"
 *
 * Boot safety:
 *   - On the very first boot after a fresh flash (NVS hash == "none"), renders an embedded
 *     100% synthetic welcome dashboard once and stores hash="welcome" in NVS so the user gets
 *     instant visual confirmation that flashing succeeded.
 *   - On all subsequent boots / USB reconnects (hash != "none"), NEVER refreshes the e-paper,
 *     so USB replugs never flicker the screen.
 */

#include <Arduino.h>
#include <Preferences.h>
#include "TFT_eSPI.h"
#include "welcome_screen.h"

#ifndef EPAPER_ENABLE
#error "Setup520_Seeed_reTerminal_E1001 not active -- check driver.h selects BOARD_SCREEN_COMBO 520"
#endif

static constexpr int PIN_UART_RX = 44;
static constexpr int PIN_UART_TX = 43;
static constexpr uint32_t UART_BAUD = 460800;
static constexpr size_t FRAME_2BPP_BYTES = (size_t)EPD_WIDTH * EPD_HEIGHT / 4; // 96000
static constexpr size_t CHUNK_SIZE = 4000;                                     // 24 exact chunks
static constexpr uint32_t RX_TIMEOUT_MS = 4000;

#define HOST Serial1

EPaper epaper;
Preferences prefs;

static uint8_t* g_rx_buf = nullptr;
static bool g_epd_ready = false;
static char g_last_hash[16] = "none";

static uint32_t crc32_ieee(const uint8_t* data, size_t len) {
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < len; ++i) {
    crc ^= data[i];
    for (int b = 0; b < 8; ++b) {
      crc = (crc & 1u) ? ((crc >> 1) ^ 0xEDB88320u) : (crc >> 1);
    }
  }
  return ~crc;
}

static bool read_exact(uint8_t* dst, size_t n, uint32_t timeout_ms) {
  size_t got = 0;
  uint32_t last_rx = millis();
  while (got < n) {
    int avail = HOST.available();
    if (avail > 0) {
      size_t want = n - got;
      size_t take = ((size_t)avail < want) ? (size_t)avail : want;
      size_t r = HOST.readBytes(dst + got, take);
      if (r > 0) {
        got += r;
        last_rx = millis();
      }
    } else {
      if ((uint32_t)(millis() - last_rx) > timeout_ms) {
        return false;
      }
      delay(1);
    }
  }
  return true;
}

static uint32_t read_u32_le(const uint8_t* p) {
  return ((uint32_t)p[0]) |
         ((uint32_t)p[1] << 8) |
         ((uint32_t)p[2] << 16) |
         ((uint32_t)p[3] << 24);
}

static void ensure_epaper_ready() {
  if (g_epd_ready) return;
  epaper.begin();
  epaper.initGrayMode(GRAY_LEVEL4);
  g_epd_ready = true;
}

static void save_hash(const char* h) {
  strncpy(g_last_hash, h, sizeof(g_last_hash) - 1);
  g_last_hash[sizeof(g_last_hash) - 1] = '\0';
  prefs.begin("e1001usb", false);
  prefs.putString("hash", g_last_hash);
  prefs.end();
}

static void handle_ping() {
  HOST.printf("PONG %s %lu\n", g_last_hash, (unsigned long)(ESP.getPsramSize() / 1024));
  HOST.flush();
}

static void handle_clear_white() {
  ensure_epaper_ready();
  epaper.deinitGrayMode();
  epaper.fillScreen(TFT_WHITE);
  epaper.update();
  epaper.initGrayMode(GRAY_LEVEL4);
  save_hash("blank");
  HOST.println("OK blank");
  HOST.flush();
}

static void render_2bpp_buffer(const uint8_t* buf) {
  // Unpack 2bpp (4 pixels/byte MSB-first) into 4bpp Gray4 sprite (2 pixels/byte)
  size_t idx = 0;
  for (int y = 0; y < EPD_HEIGHT; ++y) {
    for (int x = 0; x < EPD_WIDTH; x += 4) {
      uint8_t b = buf[idx++];
      uint8_t p0 = (b >> 6) & 0x03;
      uint8_t p1 = (b >> 4) & 0x03;
      uint8_t p2 = (b >> 2) & 0x03;
      uint8_t p3 = b & 0x03;
      epaper.drawBufferPixel(x,     y, (uint32_t)((p0 << 4) | p1), 4);
      epaper.drawBufferPixel(x + 2, y, (uint32_t)((p2 << 4) | p3), 4);
    }
  }
}

static bool decode_welcome_rle(uint8_t* dst, size_t expected_len) {
  size_t out_pos = 0;
  for (size_t i = 0; i + 1 < WELCOME_2BPP_RLE_LEN; i += 2) {
    uint8_t cnt = pgm_read_byte(WELCOME_2BPP_RLE + i);
    uint8_t val = pgm_read_byte(WELCOME_2BPP_RLE + i + 1);
    if (cnt == 0 || out_pos + cnt > expected_len) {
      return false;
    }
    memset(dst + out_pos, val, cnt);
    out_pos += cnt;
  }
  return out_pos == expected_len;
}

static void render_welcome_if_fresh() {
  if (strcmp(g_last_hash, "none") != 0 || !g_rx_buf) {
    return;
  }
  if (!decode_welcome_rle(g_rx_buf, FRAME_2BPP_BYTES)) {
    return;
  }
  ensure_epaper_ready();
  epaper.deinitGrayMode();
  epaper.fillScreen(TFT_WHITE);
  epaper.update();
  epaper.initGrayMode(GRAY_LEVEL4);
  render_2bpp_buffer(g_rx_buf);
  epaper.update();
  save_hash("welcome");
}

static void handle_frame_4gray() {
  uint8_t hdr[21]; // flags(1) + hash(12) + len(4) + crc32(4)
  if (!read_exact(hdr, sizeof(hdr), RX_TIMEOUT_MS)) {
    HOST.println("ERR:HDR_TIMEOUT");
    HOST.flush();
    return;
  }

  uint8_t flags = hdr[0];
  char new_hash[13];
  memcpy(new_hash, hdr + 1, 12);
  new_hash[12] = '\0';
  for (int i = 0; i < 12; ++i) {
    if (new_hash[i] < 0x21 || new_hash[i] > 0x7E) new_hash[i] = '_';
  }

  uint32_t payload_len = read_u32_le(hdr + 13);
  uint32_t expected_crc = read_u32_le(hdr + 17);

  if (payload_len != FRAME_2BPP_BYTES) {
    HOST.printf("ERR:BAD_LEN %lu\n", (unsigned long)payload_len);
    HOST.flush();
    return;
  }
  if (!g_rx_buf) {
    HOST.println("ERR:NO_BUF");
    HOST.flush();
    return;
  }

  HOST.println("READY");
  HOST.flush();

  size_t offset = 0;
  while (offset < FRAME_2BPP_BYTES) {
    size_t chunk = FRAME_2BPP_BYTES - offset;
    if (chunk > CHUNK_SIZE) chunk = CHUNK_SIZE;
    if (!read_exact(g_rx_buf + offset, chunk, RX_TIMEOUT_MS)) {
      HOST.printf("ERR:CHUNK_TIMEOUT %lu\n", (unsigned long)offset);
      HOST.flush();
      return;
    }
    offset += chunk;
    HOST.write('K');
    HOST.flush();
  }

  uint32_t actual_crc = crc32_ieee(g_rx_buf, FRAME_2BPP_BYTES);
  if (actual_crc != expected_crc) {
    HOST.printf("ERR:CRC %08lx!=%08lx\n", (unsigned long)actual_crc, (unsigned long)expected_crc);
    HOST.flush();
    return;
  }

  ensure_epaper_ready();

  if (flags & 0x01) {
    epaper.deinitGrayMode();
    epaper.fillScreen(TFT_WHITE);
    epaper.update();
    epaper.initGrayMode(GRAY_LEVEL4);
  }

  render_2bpp_buffer(g_rx_buf);

  epaper.update();
  save_hash(new_hash);
  HOST.printf("OK %s\n", g_last_hash);
  HOST.flush();
}

void setup() {
  HOST.setRxBufferSize(32768);
  HOST.begin(UART_BAUD, SERIAL_8N1, PIN_UART_RX, PIN_UART_TX);

  prefs.begin("e1001usb", true);
  String saved = prefs.getString("hash", "none");
  prefs.end();
  strncpy(g_last_hash, saved.c_str(), sizeof(g_last_hash) - 1);
  g_last_hash[sizeof(g_last_hash) - 1] = '\0';

  g_rx_buf = (uint8_t*)ps_malloc(FRAME_2BPP_BYTES);
  if (!g_rx_buf) {
    g_rx_buf = (uint8_t*)malloc(FRAME_2BPP_BYTES);
  }

  // First boot after a fresh flash: draw embedded synthetic welcome board once,
  // then persist hash="welcome" so all future USB reconnects stay 100% Boot-Safe.
  render_welcome_if_fresh();

  delay(100);
  HOST.printf("\nREADY:E1001-USB %s %lu\n", g_last_hash, (unsigned long)(ESP.getPsramSize() / 1024));
  HOST.flush();
}

void loop() {
  static uint8_t magic_pos = 0;
  static const uint8_t MAGIC[4] = {'E', '1', '0', '1'};

  while (HOST.available() > 0) {
    uint8_t c = (uint8_t)HOST.read();
    if (c == MAGIC[magic_pos]) {
      magic_pos++;
      if (magic_pos == 4) {
        magic_pos = 0;
        uint8_t cmd = 0;
        if (read_exact(&cmd, 1, 1000)) {
          switch (cmd) {
            case 0x01: handle_ping(); break;
            case 0x02: handle_frame_4gray(); break;
            case 0x03: handle_clear_white(); break;
            default:
              HOST.printf("ERR:CMD %02x\n", cmd);
              HOST.flush();
              break;
          }
        }
      }
    } else {
      magic_pos = (c == MAGIC[0]) ? 1 : 0;
    }
  }
  delay(5);
}

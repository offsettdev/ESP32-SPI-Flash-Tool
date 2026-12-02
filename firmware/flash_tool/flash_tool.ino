/*
 * ESP32 SPI flash bridge - firmware, protocol version 3
 *
 * Wiring (VSPI bus):
 *   CS   -> GPIO5
 *   MISO -> GPIO19 DATA OUT
 *   MOSI -> GPIO23 DATA IN
 *   CLK  -> GPIO18
 *   VCC  -> 3.3V   (NO 5V)
 *   GND  -> GND
 *   WP, HOLD -> 3.3V (disabled)
 *
 * Serial protocol (PC -> ESP32, big-endian numbers). Replies are a single
 * byte unless noted: 0x01 = OK, 0x00 = the operation failed.
 *   'P'                      ping                 -> 0x01
 *   'V'                      protocol version     -> 1 byte
 *   'B' baud(4)              switch baud rate     -> 0x01 (sent at the OLD baud)
 *   'I'                      JEDEC ID             -> 3 bytes
 *   'R' addr(4) len(4)       read                 -> len raw bytes
 *   'E' addr(4)              erase 4KB sector     -> ack
 *   'C'                      erase whole chip     -> ack
 *   'W' addr(4) len(2) data  page program         -> ack (must not cross a 256-byte page)
 * Added in protocol version 3:
 *   'S'                      status registers     -> 3 bytes (SR1, SR2, SR3)
 *   'U' addr(4) sectors(2)   usage scan           -> 2 bytes per 4KB sector: how many
 *                                                    of its bytes are not 0xFF (max 256 sectors)
 *   'K' addr(4) len(4)       CRC-32 of a range    -> 4 bytes (same CRC as zlib/PNG)
 */

#include <SPI.h>

#define PROTOCOL_VERSION 3

#define PIN_CS   5
#define PIN_MISO 19
#define PIN_MOSI 23
#define PIN_CLK  18

#define FLASH_SPI_HZ 8000000

/* Standard SPI flash (JEDEC) commands */
#define CMD_JEDEC_ID      0x9F
#define CMD_READ_DATA     0x03
#define CMD_WRITE_ENABLE  0x06
#define CMD_READ_STATUS1  0x05
#define CMD_READ_STATUS2  0x35
#define CMD_READ_STATUS3  0x15
#define CMD_PAGE_PROGRAM  0x02
#define CMD_SECTOR_ERASE  0x20  /* erases a 4KB block */
#define CMD_CHIP_ERASE    0xC7

#define STATUS_BUSY 0x01
#define STATUS_WEL  0x02
#define STATUS_BP_MASK 0x1C  /* BP0-BP2 block-protect bits */

/* Serial protocol command bytes */
#define PROTO_ID           'I'
#define PROTO_READ         'R'
#define PROTO_ERASE_SECTOR 'E'
#define PROTO_ERASE_CHIP   'C'
#define PROTO_WRITE        'W'
#define PROTO_PING         'P'
#define PROTO_VERSION      'V'
#define PROTO_BAUD         'B'
#define PROTO_STATUS       'S'
#define PROTO_USAGE        'U'
#define PROTO_CRC          'K'

#define TOOL_SECTOR_BYTES        4096UL
#define TOOL_FLASH_END          0x1000000ULL  /* 24-bit addressing: 16 MB */
#define USAGE_MAX_SECTORS  256

#define ACK_OK   0x01
#define ACK_FAIL 0x00

#define SERIAL_TIMEOUT_MS      500      /* max wait for each byte of a command */
#define PAGE_PROGRAM_TIMEOUT   500UL
#define SECTOR_ERASE_TIMEOUT   3000UL
#define CHIP_ERASE_TIMEOUT     600000UL /* the PC waits slightly longer than this */

static const SPISettings FLASH_SPI(FLASH_SPI_HZ, MSBFIRST, SPI_MODE0);

/* Holds the SPI bus settings for the duration of one command */
struct SpiSession {
    SpiSession()  { SPI.beginTransaction(FLASH_SPI); }
    ~SpiSession() { SPI.endTransaction(); }
};

static void cs_low()  { digitalWrite(PIN_CS, LOW); }
static void cs_high() { digitalWrite(PIN_CS, HIGH); }

/* ---------------------------------------------------------------- serial */

/* Reads exactly n bytes; false if the PC stops sending for too long */
static bool serial_read_exact(uint8_t *dst, size_t n) {
    return Serial.readBytes(dst, n) == n;
}

static bool read_uint32_serial(uint32_t &out) {
    uint8_t b[4];
    if (!serial_read_exact(b, 4)) return false;
    out = ((uint32_t)b[0] << 24) | ((uint32_t)b[1] << 16) | ((uint32_t)b[2] << 8) | b[3];
    return true;
}

static bool read_uint16_serial(uint16_t &out) {
    uint8_t b[2];
    if (!serial_read_exact(b, 2)) return false;
    out = ((uint16_t)b[0] << 8) | b[1];
    return true;
}

static void send_ack(bool ok) {
    Serial.write(ok ? ACK_OK : ACK_FAIL);
}

/* ----------------------------------------------------------------- flash */

static void flash_send_address(uint32_t addr) {
    SPI.transfer((addr >> 16) & 0xFF);
    SPI.transfer((addr >> 8) & 0xFF);
    SPI.transfer(addr & 0xFF);
}

static uint8_t flash_read_register(uint8_t command) {
    cs_low();
    SPI.transfer(command);
    uint8_t value = SPI.transfer(0x00);
    cs_high();
    return value;
}

static uint8_t flash_read_status() {
    return flash_read_register(CMD_READ_STATUS1);
}

/* Waits for the BUSY bit to clear. 0xFF means MISO is stuck high (no chip). */
static bool flash_wait_ready(uint32_t timeout_ms) {
    uint32_t start = millis();
    for (;;) {
        uint8_t status = flash_read_status();
        if (status == 0xFF) return false;
        if (!(status & STATUS_BUSY)) return true;
        if (millis() - start > timeout_ms) return false;
        if (timeout_ms > 1000) delay(1);
    }
}

/* Sends "write enable" and checks that the chip really latched it.
   Fails if no chip answers or if write protection is active. */
static bool flash_write_enable() {
    cs_low();
    SPI.transfer(CMD_WRITE_ENABLE);
    cs_high();
    uint8_t status = flash_read_status();
    return status != 0xFF && (status & STATUS_WEL);
}

static void flash_read_jedec_id(uint8_t out[3]) {
    cs_high();
    delayMicroseconds(10);
    cs_low();
    SPI.transfer(CMD_JEDEC_ID);
    out[0] = SPI.transfer(0x00);
    out[1] = SPI.transfer(0x00);
    out[2] = SPI.transfer(0x00);
    cs_high();
}

/* Reads 'len' bytes starting at 'addr' and streams them to the serial port */
static void flash_read_stream(uint32_t addr, uint32_t len) {
    static uint8_t buffer[512];

    cs_low();
    SPI.transfer(CMD_READ_DATA);
    flash_send_address(addr);

    uint32_t remaining = len;
    while (remaining > 0) {
        size_t n = (remaining > sizeof(buffer)) ? sizeof(buffer) : (size_t)remaining;
        SPI.transferBytes(NULL, buffer, n);
        Serial.write(buffer, n);
        remaining -= n;
    }
    cs_high();
}

/* For each 4KB sector, sends how many of its bytes are programmed (not 0xFF),
   as a big-endian uint16. The data itself never crosses the serial link, so
   the PC can map a whole chip in seconds. */
static void flash_usage_stream(uint32_t addr, uint16_t sectors) {
    static uint8_t buffer[512];

    cs_low();
    SPI.transfer(CMD_READ_DATA);
    flash_send_address(addr);
    for (uint16_t s = 0; s < sectors; s++) {
        uint16_t used = 0;
        for (uint32_t done = 0; done < TOOL_SECTOR_BYTES; done += sizeof(buffer)) {
            SPI.transferBytes(NULL, buffer, sizeof(buffer));
            for (size_t i = 0; i < sizeof(buffer); i++) {
                if (buffer[i] != 0xFF) used++;
            }
        }
        uint8_t reply[2] = { (uint8_t)(used >> 8), (uint8_t)(used & 0xFF) };
        Serial.write(reply, 2);
    }
    cs_high();
}

/* CRC-32 (reflected, polynomial 0xEDB88320: the zlib/PNG/Ethernet one) of a
   range of the chip, computed here so the PC can verify without a full read. */
static uint32_t flash_crc32(uint32_t addr, uint32_t len) {
    static const uint32_t table[16] = {
        0x00000000, 0x1DB71064, 0x3B6E20C8, 0x26D930AC, 0x76DC4190, 0x6B6B51F4,
        0x4DB26158, 0x5005713C, 0xEDB88320, 0xF00F9344, 0xD6D6A3E8, 0xCB61B38C,
        0x9B64C2B0, 0x86D3D2D4, 0xA00AE278, 0xBDBDF21C
    };
    static uint8_t buffer[512];
    uint32_t crc = 0xFFFFFFFFUL;

    cs_low();
    SPI.transfer(CMD_READ_DATA);
    flash_send_address(addr);
    while (len > 0) {
        size_t n = (len > sizeof(buffer)) ? sizeof(buffer) : (size_t)len;
        SPI.transferBytes(NULL, buffer, n);
        for (size_t i = 0; i < n; i++) {
            crc ^= buffer[i];
            crc = (crc >> 4) ^ table[crc & 0x0F];
            crc = (crc >> 4) ^ table[crc & 0x0F];
        }
        len -= n;
    }
    cs_high();
    return ~crc;
}

/* True if the whole range reads back as 0xFF (used to detect protected areas) */
static bool flash_is_blank(uint32_t addr, uint32_t len) {
    static uint8_t buffer[256];
    bool blank = true;

    cs_low();
    SPI.transfer(CMD_READ_DATA);
    flash_send_address(addr);
    while (len > 0 && blank) {
        size_t n = (len > sizeof(buffer)) ? sizeof(buffer) : (size_t)len;
        SPI.transferBytes(NULL, buffer, n);
        for (size_t i = 0; i < n; i++) {
            if (buffer[i] != 0xFF) { blank = false; break; }
        }
        len -= n;
    }
    cs_high();
    return blank;
}

/* Erases the 4KB sector containing 'addr' */
static bool flash_erase_sector(uint32_t addr) {
    addr &= ~0xFFFUL;
    if (!flash_write_enable()) return false;
    cs_low();
    SPI.transfer(CMD_SECTOR_ERASE);
    flash_send_address(addr);
    cs_high();
    if (!flash_wait_ready(SECTOR_ERASE_TIMEOUT)) return false;
    return flash_is_blank(addr, 4096);  /* protected sectors silently refuse to erase */
}

/* Erases the whole chip (a few seconds up to several minutes) */
static bool flash_erase_chip() {
    /* With any block-protect bit (BP0-BP2) set, the chip silently ignores
       chip erase; refuse instead of reporting a false success. */
    uint8_t status = flash_read_status();
    if (status == 0xFF || (status & STATUS_BP_MASK)) return false;
    if (!flash_write_enable()) return false;
    cs_low();
    SPI.transfer(CMD_CHIP_ERASE);
    cs_high();
    if (!flash_wait_ready(CHIP_ERASE_TIMEOUT)) return false;
    return flash_is_blank(0, 4096);
}

/* Programs up to 256 bytes inside a single page. The sector must be erased. */
static bool flash_page_program(uint32_t addr, const uint8_t *data, uint16_t len) {
    if (!flash_write_enable()) return false;
    cs_low();
    SPI.transfer(CMD_PAGE_PROGRAM);
    flash_send_address(addr);
    SPI.writeBytes(data, len);
    cs_high();
    return flash_wait_ready(PAGE_PROGRAM_TIMEOUT);
}

/* ----------------------------------------------------------------- setup */

void setup() {
    /* No boot banner: the serial stream carries only protocol bytes */
    Serial.setRxBufferSize(2048);
    Serial.begin(115200);
    Serial.setTimeout(SERIAL_TIMEOUT_MS);

    pinMode(PIN_CS, OUTPUT);
    digitalWrite(PIN_CS, HIGH);

    SPI.begin(PIN_CLK, PIN_MISO, PIN_MOSI);
}

void loop() {
    if (!Serial.available()) {
        return;
    }

    uint8_t cmd = Serial.read();

    switch (cmd) {

        case PROTO_PING:
            Serial.write(ACK_OK);
            break;

        case PROTO_VERSION:
            Serial.write((uint8_t)PROTOCOL_VERSION);
            break;

        case PROTO_BAUD: {
            uint32_t baud;
            if (!read_uint32_serial(baud) || baud < 115200 || baud > 3000000) {
                send_ack(false);
                break;
            }
            send_ack(true);
            Serial.flush();   /* the ACK must leave at the old baud rate */
            delay(50);
            Serial.updateBaudRate(baud);
            break;
        }

        case PROTO_ID: {
            uint8_t id[3];
            SpiSession spi;
            flash_read_jedec_id(id);
            Serial.write(id, 3);
            break;
        }

        case PROTO_READ: {
            uint32_t addr, len;
            if (!read_uint32_serial(addr) || !read_uint32_serial(len)) {
                break;  /* incomplete request: stay silent, the PC times out and resyncs */
            }
            if ((uint64_t)addr + len > 0x1000000ULL) {
                break;  /* beyond 24-bit addressing: stay silent, the PC times out and resyncs */
            }
            SpiSession spi;
            flash_read_stream(addr, len);
            break;
        }

        case PROTO_STATUS: {
            SpiSession spi;
            uint8_t status[3] = {
                flash_read_register(CMD_READ_STATUS1),
                flash_read_register(CMD_READ_STATUS2),
                flash_read_register(CMD_READ_STATUS3)
            };
            Serial.write(status, 3);
            break;
        }

        case PROTO_USAGE: {
            uint32_t addr;
            uint16_t sectors;
            if (!read_uint32_serial(addr) || !read_uint16_serial(sectors)) {
                break;  /* incomplete request: stay silent, the PC times out and resyncs */
            }
            if (sectors == 0 || sectors > USAGE_MAX_SECTORS || (addr % TOOL_SECTOR_BYTES) != 0
                    || (uint64_t)addr + (uint64_t)sectors * TOOL_SECTOR_BYTES > TOOL_FLASH_END) {
                break;  /* invalid request: same as above */
            }
            SpiSession spi;
            flash_usage_stream(addr, sectors);
            break;
        }

        case PROTO_CRC: {
            uint32_t addr, len;
            if (!read_uint32_serial(addr) || !read_uint32_serial(len)) {
                break;  /* incomplete request: stay silent, the PC times out and resyncs */
            }
            if ((uint64_t)addr + len > TOOL_FLASH_END) {
                break;
            }
            SpiSession spi;
            uint32_t crc = flash_crc32(addr, len);
            uint8_t reply[4] = {
                (uint8_t)(crc >> 24), (uint8_t)(crc >> 16), (uint8_t)(crc >> 8), (uint8_t)crc
            };
            Serial.write(reply, 4);
            break;
        }

        case PROTO_ERASE_SECTOR: {
            uint32_t addr;
            if (!read_uint32_serial(addr) || addr >= 0x1000000UL) {
                send_ack(false);
                break;
            }
            SpiSession spi;
            send_ack(flash_erase_sector(addr));
            break;
        }

        case PROTO_ERASE_CHIP: {
            SpiSession spi;
            send_ack(flash_erase_chip());
            break;
        }

        case PROTO_WRITE: {
            static uint8_t buffer[256];
            uint32_t addr;
            uint16_t len;

            if (!read_uint32_serial(addr) || !read_uint16_serial(len)) {
                send_ack(false);
                break;
            }

            /* Always consume the payload so a rejected request cannot desync the stream */
            bool length_ok = (len <= sizeof(buffer));
            uint16_t keep = length_ok ? len : 0;
            bool received = serial_read_exact(buffer, keep);
            for (uint32_t i = keep; received && i < len; i++) {
                uint8_t discard;
                received = serial_read_exact(&discard, 1);
            }

            /* A page program wraps inside the page if it crosses a 256-byte boundary */
            bool boundary_ok = length_ok && (((addr & 0xFF) + len) <= 256)
                               && ((uint64_t)addr + len <= 0x1000000ULL);

            if (!received || !boundary_ok) {
                send_ack(false);
                break;
            }

            SpiSession spi;
            send_ack(flash_page_program(addr, buffer, len));
            break;
        }

        default:
            /* Unknown command: ignored */
            break;
    }
}

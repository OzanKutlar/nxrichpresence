#ifndef NXRPC_PROTOCOL_H
#define NXRPC_PROTOCOL_H

#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define NXRPC_PORT         5489
#define NXRPC_MAGIC        "NXRPC1"
#define NXRPC_MAGIC_LEN    6
#define NXRPC_PROBE        "NXRPC?"
#define NXRPC_PROBE_LEN    6
#define NXRPC_VERSION      1
#define NXRPC_MAX_NAME_LEN 256
#define NXRPC_HEADER_SIZE  18
#define NXRPC_PACKET_SIZE  (NXRPC_HEADER_SIZE + NXRPC_MAX_NAME_LEN)

enum NxrpcState {
    NXRPC_STATE_IDLE     = 0,
    NXRPC_STATE_PLAYING  = 1,
    NXRPC_STATE_SLEEPING = 2
};

typedef struct __attribute__((packed)) {
    char     magic[NXRPC_MAGIC_LEN];
    uint8_t  version;
    uint8_t  state;
    uint64_t title_id;
    uint16_t name_len;
    char     name[NXRPC_MAX_NAME_LEN];
} NxrpcPacket;

#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
_Static_assert(sizeof(NxrpcPacket) == NXRPC_PACKET_SIZE, "NxrpcPacket must be 274 bytes");
#endif

static inline size_t nxrpc_utf8_clamped_len(const char *str, size_t max_bytes) {
    if (str == NULL || max_bytes == 0) {
        return 0;
    }

    size_t len = 0;
    while (len < max_bytes && str[len] != '\0') {
        len++;
    }

    /* If truncated inside a multi-byte UTF-8 sequence, step back to its boundary. */
    if (len == max_bytes && str[len] != '\0') {
        size_t back = len;
        for (size_t i = 0; i < 4 && back > 0; i++) {
            uint8_t b = (uint8_t)str[back - 1];
            if ((b & 0x80u) == 0u) {
                break;
            }
            back--;
            if ((b & 0xC0u) != 0x80u) {
                size_t seq_len = 0;
                if ((b & 0xE0u) == 0xC0u) {
                    seq_len = 2;
                } else if ((b & 0xF0u) == 0xE0u) {
                    seq_len = 3;
                } else if ((b & 0xF8u) == 0xF0u) {
                    seq_len = 4;
                }
                if (seq_len > 0 && back + seq_len <= len) {
                    return len;
                }
                return back;
            }
        }
        return back;
    }
    return len;
}

static inline void nxrpc_encode_packet(uint8_t out[NXRPC_PACKET_SIZE],
                                       uint8_t state,
                                       uint64_t title_id,
                                       const char *name) {
    memset(out, 0, NXRPC_PACKET_SIZE);
    memcpy(out, NXRPC_MAGIC, NXRPC_MAGIC_LEN);
    out[6] = NXRPC_VERSION;
    out[7] = (state <= NXRPC_STATE_SLEEPING) ? state : NXRPC_STATE_IDLE;

    uint64_t tid = (out[7] == NXRPC_STATE_PLAYING) ? title_id : 0u;
    for (size_t i = 0; i < 8; i++) {
        out[8 + i] = (uint8_t)((tid >> (i * 8u)) & 0xFFu);
    }

    size_t nlen = (out[7] == NXRPC_STATE_PLAYING)
                      ? nxrpc_utf8_clamped_len(name, NXRPC_MAX_NAME_LEN)
                      : 0u;
    out[16] = (uint8_t)(nlen & 0xFFu);
    out[17] = (uint8_t)((nlen >> 8u) & 0xFFu);
    if (nlen > 0) {
        memcpy(out + NXRPC_HEADER_SIZE, name, nlen);
    }
}

#endif /* NXRPC_PROTOCOL_H */

#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#include <switch.h>

#include "protocol.h"

#define INNER_HEAP_SIZE     0x20000
#define TICK_INTERVAL_NS    (500ULL * 1000ULL * 1000ULL)
#define HEARTBEAT_TICKS     10
#define MAX_PROBES_PER_TICK 4
#define PEER_TTL_TICKS      120
#define PSC_MODULE_ID       ((PscPmModuleId)0x4E52)
#define SLEEP_PREP_WAIT_NS  (3ULL * 1000ULL * 1000ULL * 1000ULL)

u32 __nx_applet_type = AppletType_None;
u32 __nx_fs_num_sessions = 0;

static NsApplicationControlData g_app_control;

static bool g_nifm_ready = false;
static bool g_socket_ready = false;
static bool g_pmdmnt_ready = false;
static bool g_ns_ready = false;
static bool g_set_ready = false;
static bool g_pscm_ready = false;

static PscPmModule g_psc_module;
static Thread g_psc_thread;
static bool g_psc_ready = false;
static volatile bool g_psc_run = true;
static volatile bool g_sleep_pending = false;
static volatile bool g_woke_up = false;
static volatile bool g_asleep = false;
static UEvent g_psc_wake_main;
static UEvent g_sleep_prep_done;

typedef struct {
    uint8_t state;
    uint64_t tid;
    char name[NXRPC_MAX_NAME_LEN + 1];
} RunningApp;

typedef struct {
    bool valid;
    uint32_t ttl_ticks;
    struct sockaddr_in addr;
} LastPeer;

void __libnx_initheap(void) {
    static u8 inner_heap[INNER_HEAP_SIZE];
    extern void *fake_heap_start;
    extern void *fake_heap_end;

    fake_heap_start = inner_heap;
    fake_heap_end   = inner_heap + sizeof(inner_heap);
}

void __appInit(void) {
    Result rc = smInitialize();
    if (R_FAILED(rc)) {
        diagAbortWithResult(MAKERESULT(Module_Libnx, LibnxError_InitFail_SM));
    }

    rc = setsysInitialize();
    if (R_SUCCEEDED(rc)) {
        SetSysFirmwareVersion fw;
        if (R_SUCCEEDED(setsysGetFirmwareVersion(&fw))) {
            hosversionSet(MAKEHOSVERSION(fw.major, fw.minor, fw.micro));
        }
        setsysExit();
    }

    g_nifm_ready = R_SUCCEEDED(nifmInitialize(NifmServiceType_System));

    static const SocketInitConfig sock_conf = {
        .tcp_tx_buf_size     = 0x800,
        .tcp_rx_buf_size     = 0x800,
        .tcp_tx_buf_max_size = 0x800,
        .tcp_rx_buf_max_size = 0x800,
        .udp_tx_buf_size     = 0x1000,
        .udp_rx_buf_size     = 0x1000,
        .sb_efficiency       = 2,
        .num_bsd_sessions    = 1,
        .bsd_service_type    = BsdServiceType_System,
    };
    g_socket_ready = R_SUCCEEDED(socketInitialize(&sock_conf));
    g_pmdmnt_ready = R_SUCCEEDED(pmdmntInitialize());
    g_ns_ready     = R_SUCCEEDED(nsInitialize());
    g_set_ready    = R_SUCCEEDED(setInitialize());
    g_pscm_ready   = R_SUCCEEDED(pscmInitialize());

    smExit();
}

void __appExit(void) {
    g_psc_run = false;
    if (g_psc_ready) {
        threadWaitForExit(&g_psc_thread);
        threadClose(&g_psc_thread);
        pscPmModuleFinalize(&g_psc_module);
        pscPmModuleClose(&g_psc_module);
        g_psc_ready = false;
    }

    if (g_pscm_ready)   pscmExit();
    if (g_set_ready)    setExit();
    if (g_ns_ready)     nsExit();
    if (g_pmdmnt_ready) pmdmntExit();
    if (g_socket_ready) socketExit();
    if (g_nifm_ready)   nifmExit();
}

static void psc_thread_entry(void *arg) {
    (void)arg;
    while (g_psc_run) {
        if (R_FAILED(eventWait(&g_psc_module.event, 1000000000ULL))) {
            continue;
        }

        PscPmState state;
        u32 flags = 0;
        if (R_FAILED(pscPmModuleGetRequest(&g_psc_module, &state, &flags))) {
            continue;
        }

        if (state == PscPmState_ReadySleep) {
            g_sleep_pending = true;
            ueventSignal(&g_psc_wake_main);
            waitSingle(waiterForUEvent(&g_sleep_prep_done), SLEEP_PREP_WAIT_NS);
        } else if (state == PscPmState_Awake) {
            g_woke_up = true;
            ueventSignal(&g_psc_wake_main);
        }

        pscPmModuleAcknowledge(&g_psc_module, state);
    }
}

static void init_psc_monitor(void) {
    ueventCreate(&g_psc_wake_main, true);
    ueventCreate(&g_sleep_prep_done, true);
    if (!g_pscm_ready) {
        return;
    }

    static const u32 deps[] = { PscPmModuleId_Nifm };
    Result rc = pscmGetPmModule(&g_psc_module, PSC_MODULE_ID, deps, 1, true);
    if (R_FAILED(rc)) {
        return;
    }

    if (R_SUCCEEDED(threadCreate(&g_psc_thread, psc_thread_entry, NULL, NULL, 0x4000, 0x2C, -2))) {
        threadStart(&g_psc_thread);
        g_psc_ready = true;
    } else {
        pscPmModuleFinalize(&g_psc_module);
        pscPmModuleClose(&g_psc_module);
    }
}

static bool is_network_connected(void) {
    if (!g_nifm_ready) {
        return false;
    }
    NifmInternetConnectionType conn_type;
    u32 wifi_strength = 0;
    NifmInternetConnectionStatus status = NifmInternetConnectionStatus_ConnectingUnknown1;
    Result rc = nifmGetInternetConnectionStatus(&conn_type, &wifi_strength, &status);
    return R_SUCCEEDED(rc) && status == NifmInternetConnectionStatus_Connected;
}

static int open_udp_socket(void) {
    if (!g_socket_ready) {
        return -1;
    }

    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) {
        return -1;
    }

    int one = 1;
    (void)setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    (void)setsockopt(fd, SOL_SOCKET, SO_BROADCAST, &one, sizeof(one));

    int flags = fcntl(fd, F_GETFL, 0);
    if (flags >= 0) {
        (void)fcntl(fd, F_SETFL, flags | O_NONBLOCK);
    }

    struct sockaddr_in bind_addr;
    memset(&bind_addr, 0, sizeof(bind_addr));
    bind_addr.sin_family = AF_INET;
    bind_addr.sin_port = htons(NXRPC_PORT);
    bind_addr.sin_addr.s_addr = htonl(INADDR_ANY);
    (void)bind(fd, (struct sockaddr *)&bind_addr, sizeof(bind_addr));

    return fd;
}

static void lookup_title_name(uint64_t tid, char out_name[NXRPC_MAX_NAME_LEN + 1]) {
    out_name[0] = '\0';

    if (g_ns_ready) {
        memset(&g_app_control, 0, sizeof(g_app_control));
        u64 actual_size = 0;
        Result rc = nsGetApplicationControlData(NsApplicationControlSource_Storage,
                                                tid,
                                                &g_app_control,
                                                sizeof(g_app_control),
                                                &actual_size);
        if (R_SUCCEEDED(rc) && actual_size >= sizeof(NacpStruct)) {
            NacpLanguageEntry *entry = NULL;
            if (R_SUCCEEDED(nacpGetLanguageEntry(&g_app_control.nacp, &entry)) &&
                entry != NULL && entry->name[0] != '\0') {
                size_t clamped = nxrpc_utf8_clamped_len(entry->name, NXRPC_MAX_NAME_LEN);
                memcpy(out_name, entry->name, clamped);
                out_name[clamped] = '\0';
                return;
            }
        }
    }

    snprintf(out_name, NXRPC_MAX_NAME_LEN + 1, "Switch Title (%016llX)", (unsigned long long)tid);
}

static bool poll_running_app(RunningApp *app) {
    uint64_t prev_tid = app->tid;
    uint8_t prev_state = app->state;

    if (!g_pmdmnt_ready) {
        app->state = NXRPC_STATE_IDLE;
        app->tid = 0;
        app->name[0] = '\0';
        return (prev_state != app->state || prev_tid != app->tid);
    }

    u64 pid = 0;
    u64 tid = 0;
    if (R_FAILED(pmdmntGetApplicationProcessId(&pid)) ||
        R_FAILED(pmdmntGetProgramId(&tid, pid)) ||
        tid == 0) {
        app->state = NXRPC_STATE_IDLE;
        app->tid = 0;
        app->name[0] = '\0';
        return (prev_state != app->state || prev_tid != app->tid);
    }

    app->state = NXRPC_STATE_PLAYING;
    if (tid != prev_tid || app->name[0] == '\0') {
        app->tid = tid;
        lookup_title_name(tid, app->name);
    }
    return (prev_state != app->state || prev_tid != app->tid);
}

static void send_packet_to_addr(int fd, const uint8_t pkt[NXRPC_PACKET_SIZE], const struct sockaddr_in *dst) {
    if (fd < 0 || dst == NULL) {
        return;
    }
    (void)sendto(fd, pkt, NXRPC_PACKET_SIZE, 0, (const struct sockaddr *)dst, sizeof(*dst));
}

static void broadcast_packet(int fd, const uint8_t pkt[NXRPC_PACKET_SIZE], const LastPeer *peer) {
    if (fd < 0 || !is_network_connected()) {
        return;
    }

    struct sockaddr_in dst;
    memset(&dst, 0, sizeof(dst));
    dst.sin_family = AF_INET;
    dst.sin_port = htons(NXRPC_PORT);

    u32 ip = 0, mask = 0, gw = 0, dns1 = 0, dns2 = 0;
    bool sent_subnet = false;
    if (R_SUCCEEDED(nifmGetCurrentIpConfigInfo(&ip, &mask, &gw, &dns1, &dns2)) &&
        ip != 0 && mask != 0 && mask != 0xFFFFFFFFu) {
        u32 subnet_bcast = ip | ~mask;
        if (subnet_bcast != htonl(INADDR_BROADCAST)) {
            dst.sin_addr.s_addr = subnet_bcast;
            send_packet_to_addr(fd, pkt, &dst);
            sent_subnet = true;
        }
    }

    dst.sin_addr.s_addr = htonl(INADDR_BROADCAST);
    send_packet_to_addr(fd, pkt, &dst);

    if (peer != NULL && peer->valid) {
        send_packet_to_addr(fd, pkt, &peer->addr);
    }
    (void)sent_subnet;
}

static void handle_udp_probes(int fd, const uint8_t pkt[NXRPC_PACKET_SIZE], LastPeer *peer) {
    if (fd < 0) {
        return;
    }

    uint8_t buf[16];
    for (int i = 0; i < MAX_PROBES_PER_TICK; i++) {
        struct sockaddr_in src;
        socklen_t src_len = sizeof(src);
        memset(&src, 0, sizeof(src));
        ssize_t n = recvfrom(fd, buf, sizeof(buf), 0, (struct sockaddr *)&src, &src_len);
        if (n <= 0) {
            break;
        }
        if (n == NXRPC_PROBE_LEN &&
            src.sin_family == AF_INET &&
            src.sin_port != 0 &&
            memcmp(buf, NXRPC_PROBE, NXRPC_PROBE_LEN) == 0) {
            send_packet_to_addr(fd, pkt, &src);
            if (peer != NULL) {
                peer->valid = true;
                peer->ttl_ticks = PEER_TTL_TICKS;
                peer->addr = src;
            }
        }
    }
}

int main(int argc, char *argv[]) {
    (void)argc;
    (void)argv;

    init_psc_monitor();

    int sock = open_udp_socket();
    RunningApp app;
    memset(&app, 0, sizeof(app));
    LastPeer peer;
    memset(&peer, 0, sizeof(peer));

    uint8_t pkt[NXRPC_PACKET_SIZE];
    nxrpc_encode_packet(pkt, NXRPC_STATE_IDLE, 0, NULL);

    uint32_t ticks_since_bcast = HEARTBEAT_TICKS;

    while (true) {
        if (g_woke_up) {
            g_woke_up = false;
            g_asleep = false;
            if (sock < 0) {
                sock = open_udp_socket();
            }
            ticks_since_bcast = HEARTBEAT_TICKS;
        }

        if (!g_asleep) {
            if (sock < 0 && is_network_connected()) {
                sock = open_udp_socket();
            }

            bool changed = poll_running_app(&app);
            nxrpc_encode_packet(pkt, app.state, app.tid, app.name);

            handle_udp_probes(sock, pkt, &peer);

            ticks_since_bcast++;
            if (changed || ticks_since_bcast >= HEARTBEAT_TICKS) {
                broadcast_packet(sock, pkt, &peer);
                ticks_since_bcast = 0;
            }

            if (peer.valid) {
                if (peer.ttl_ticks > 0) {
                    peer.ttl_ticks--;
                }
                if (peer.ttl_ticks == 0) {
                    peer.valid = false;
                }
            }
        }

        waitSingle(waiterForUEvent(&g_psc_wake_main), TICK_INTERVAL_NS);

        if (g_sleep_pending) {
            g_sleep_pending = false;
            uint8_t sleep_pkt[NXRPC_PACKET_SIZE];
            nxrpc_encode_packet(sleep_pkt, NXRPC_STATE_SLEEPING, 0, NULL);
            broadcast_packet(sock, sleep_pkt, &peer);
            broadcast_packet(sock, sleep_pkt, &peer);
            g_asleep = true;
            ueventSignal(&g_sleep_prep_done);
        }
    }

    if (sock >= 0) {
        close(sock);
    }
    return 0;
}

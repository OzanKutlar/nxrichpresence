#include <arpa/inet.h>
#include <errno.h>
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

#define INNER_HEAP_SIZE     0x40000
#define TICK_INTERVAL_NS    (500ULL * 1000ULL * 1000ULL)
#define HEARTBEAT_TICKS     10
#define INIT_RETRY_TICKS    10
#define MAX_PROBES_PER_TICK 4
#define PEER_TTL_TICKS      120
#define PSC_MODULE_ID       ((PscPmModuleId)0x4E52)
#define SLEEP_PREP_WAIT_NS  (3ULL * 1000ULL * 1000ULL * 1000ULL)
#define ATMOSPHERE_PMDMNT_CMD_GET_PROCESS_INFO 65000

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
    u64 program_id;
    u8  storage_id;
    u8  pad[7];
    u64 keys_held;
    u64 flags;
} AtmosphereProcessInfoOut;

_Static_assert(sizeof(AtmosphereProcessInfoOut) == 32,
               "AtmosphereProcessInfoOut must match Atmosphere pm:dmnt cmd 65000 layout");

typedef enum {
    HBL_QUERY_OK = 0,
    HBL_QUERY_MISMATCH = 1,
    HBL_QUERY_UNSUPPORTED = 2
} HblQueryResult;

typedef struct {
    uint8_t state;
    uint64_t pid;
    uint64_t tid;
    bool is_hbl;
    char name[NXRP_MAX_NAME_LEN + 1];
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

static bool init_socket_service(void) {
    if (g_socket_ready) {
        return true;
    }
    static const SocketInitConfig sys_conf = {
        .tcp_tx_buf_size     = 0x800,
        .tcp_rx_buf_size     = 0x1000,
        .tcp_tx_buf_max_size = 0x2EE0,
        .tcp_rx_buf_max_size = 0x2EE0,
        .udp_tx_buf_size     = 0x1000,
        .udp_rx_buf_size     = 0x1000,
        .sb_efficiency       = 4,
        .num_bsd_sessions    = 3,
        .bsd_service_type    = BsdServiceType_System,
    };
    if (R_SUCCEEDED(socketInitialize(&sys_conf))) {
        g_socket_ready = true;
        return true;
    }
    static const SocketInitConfig user_conf = {
        .tcp_tx_buf_size     = 0x800,
        .tcp_rx_buf_size     = 0x1000,
        .tcp_tx_buf_max_size = 0x2EE0,
        .tcp_rx_buf_max_size = 0x2EE0,
        .udp_tx_buf_size     = 0x1000,
        .udp_rx_buf_size     = 0x1000,
        .sb_efficiency       = 4,
        .num_bsd_sessions    = 3,
        .bsd_service_type    = BsdServiceType_User,
    };
    if (R_SUCCEEDED(socketInitialize(&user_conf))) {
        g_socket_ready = true;
        return true;
    }
    return false;
}

static void init_runtime_services(void) {
    if (!g_nifm_ready) {
        g_nifm_ready = R_SUCCEEDED(nifmInitialize(NifmServiceType_System)) ||
                       R_SUCCEEDED(nifmInitialize(NifmServiceType_User));
    }
    if (!g_socket_ready) {
        (void)init_socket_service();
    }
    if (!g_pmdmnt_ready) {
        g_pmdmnt_ready = R_SUCCEEDED(pmdmntInitialize());
    }
    if (!g_ns_ready) {
        g_ns_ready = R_SUCCEEDED(nsInitialize());
    }
    if (!g_set_ready) {
        g_set_ready = R_SUCCEEDED(setInitialize());
    }
    if (!g_pscm_ready) {
        g_pscm_ready = R_SUCCEEDED(pscmInitialize());
    }
}

static void retry_missing_services(void) {
    if (g_nifm_ready && g_socket_ready && g_pmdmnt_ready && g_ns_ready && g_set_ready) {
        return;
    }
    if (R_FAILED(smInitialize())) {
        return;
    }
    init_runtime_services();
    smExit();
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

    init_runtime_services();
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

static bool get_lan_ipv4(u32 *out_ip, u32 *out_mask) {
    if (!g_nifm_ready) {
        return false;
    }
    u32 ip = 0, mask = 0, gw = 0, dns1 = 0, dns2 = 0;
    if (R_SUCCEEDED(nifmGetCurrentIpConfigInfo(&ip, &mask, &gw, &dns1, &dns2)) && ip != 0) {
        if (out_ip != NULL) *out_ip = ip;
        if (out_mask != NULL) *out_mask = mask;
        return true;
    }
    NifmInternetConnectionType conn_type;
    u32 wifi_strength = 0;
    NifmInternetConnectionStatus status = NifmInternetConnectionStatus_ConnectingUnknown1;
    if (R_SUCCEEDED(nifmGetInternetConnectionStatus(&conn_type, &wifi_strength, &status)) &&
        status == NifmInternetConnectionStatus_Connected) {
        if (out_ip != NULL) *out_ip = 0;
        if (out_mask != NULL) *out_mask = 0;
        return true;
    }
    return false;
}

static void close_udp_socket(int *fd) {
    if (fd != NULL && *fd >= 0) {
        close(*fd);
        *fd = -1;
    }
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
    bind_addr.sin_port = htons(NXRP_PORT);
    bind_addr.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(fd, (struct sockaddr *)&bind_addr, sizeof(bind_addr)) < 0) {
        close(fd);
        return -1;
    }

    return fd;
}

static void lookup_title_name(uint64_t tid, char out_name[NXRP_MAX_NAME_LEN + 1]) {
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
                size_t clamped = nxrp_utf8_clamped_len(entry->name, NXRP_MAX_NAME_LEN);
                memcpy(out_name, entry->name, clamped);
                out_name[clamped] = '\0';
                return;
            }
        }
    }

    snprintf(out_name, NXRP_MAX_NAME_LEN + 1, "Switch Title (%016llX)", (unsigned long long)tid);
}

static void reset_running_app(RunningApp *app) {
    app->state = NXRP_STATE_IDLE;
    app->pid = 0;
    app->tid = 0;
    app->is_hbl = false;
    app->name[0] = '\0';
}

static HblQueryResult query_hbl_override(u64 pid, u64 expected_tid, bool *out_is_hbl) {
    if (!g_pmdmnt_ready || pid == 0 || out_is_hbl == NULL) {
        return HBL_QUERY_UNSUPPORTED;
    }

    Service *pm_srv = pmdmntGetServiceSession();
    if (pm_srv == NULL) {
        return HBL_QUERY_UNSUPPORTED;
    }

    Handle proc_handle = INVALID_HANDLE;
    AtmosphereProcessInfoOut info;
    memset(&info, 0, sizeof(info));

    Result rc = serviceDispatchInOut(
        pm_srv,
        ATMOSPHERE_PMDMNT_CMD_GET_PROCESS_INFO,
        pid,
        info,
        .out_handle_attrs = { SfOutHandleAttr_HipcCopy },
        .out_handles = &proc_handle
    );
    if (R_SUCCEEDED(rc) && proc_handle != INVALID_HANDLE) {
        svcCloseHandle(proc_handle);
    }
    if (R_FAILED(rc)) {
        return HBL_QUERY_UNSUPPORTED;
    }
    if (info.program_id != expected_tid) {
        return HBL_QUERY_MISMATCH;
    }

    *out_is_hbl = nxrp_is_hbl_override_flags(info.flags) != 0;
    return HBL_QUERY_OK;
}

static bool poll_running_app(RunningApp *app) {
    uint64_t prev_tid = app->tid;
    uint8_t prev_state = app->state;

    if (!g_pmdmnt_ready) {
        reset_running_app(app);
        return (prev_state != app->state || prev_tid != app->tid);
    }

    u64 pid = 0;
    u64 tid = 0;
    if (R_FAILED(pmdmntGetApplicationProcessId(&pid)) ||
        pid == 0 ||
        R_FAILED(pmdmntGetProgramId(&tid, pid)) ||
        tid == 0) {
        reset_running_app(app);
        return (prev_state != app->state || prev_tid != app->tid);
    }

    if (pid != app->pid) {
        bool is_hbl = false;
        HblQueryResult qres = query_hbl_override(pid, tid, &is_hbl);
        if (qres == HBL_QUERY_MISMATCH) {
            return false;
        }
        app->pid = pid;
        app->is_hbl = (qres == HBL_QUERY_OK) && is_hbl;
    }

    if (app->is_hbl) {
        app->state = NXRP_STATE_IDLE;
        app->tid = 0;
        app->name[0] = '\0';
        return (prev_state != app->state || prev_tid != app->tid);
    }

    app->state = NXRP_STATE_PLAYING;
    if (tid != prev_tid || app->name[0] == '\0') {
        app->tid = tid;
        lookup_title_name(tid, app->name);
    }
    return (prev_state != app->state || prev_tid != app->tid);
}

static bool send_packet_to_addr(int fd, const uint8_t pkt[NXRP_PACKET_SIZE], const struct sockaddr_in *dst) {
    if (fd < 0 || dst == NULL) {
        return false;
    }
    ssize_t sent = sendto(fd, pkt, NXRP_PACKET_SIZE, 0, (const struct sockaddr *)dst, sizeof(*dst));
    return sent == NXRP_PACKET_SIZE;
}

static bool broadcast_packet(int fd, const uint8_t pkt[NXRP_PACKET_SIZE], const LastPeer *peer) {
    u32 ip = 0, mask = 0;
    if (fd < 0 || !get_lan_ipv4(&ip, &mask)) {
        return false;
    }

    struct sockaddr_in dst;
    memset(&dst, 0, sizeof(dst));
    dst.sin_family = AF_INET;
    dst.sin_port = htons(NXRP_PORT);

    bool any_ok = false;
    if (ip != 0 && mask != 0 && mask != 0xFFFFFFFFu) {
        u32 subnet_bcast = ip | ~mask;
        if (subnet_bcast != htonl(INADDR_BROADCAST)) {
            dst.sin_addr.s_addr = subnet_bcast;
            any_ok |= send_packet_to_addr(fd, pkt, &dst);
        }
    }

    dst.sin_addr.s_addr = htonl(INADDR_BROADCAST);
    any_ok |= send_packet_to_addr(fd, pkt, &dst);

    if (peer != NULL && peer->valid) {
        any_ok |= send_packet_to_addr(fd, pkt, &peer->addr);
    }
    return any_ok;
}

static void handle_udp_probes(int fd, const uint8_t pkt[NXRP_PACKET_SIZE], LastPeer *peer) {
    if (fd < 0) {
        return;
    }

    uint8_t buf[16];
    for (int i = 0; i < MAX_PROBES_PER_TICK; i++) {
        struct sockaddr_in src;
        socklen_t src_len = sizeof(src);
        memset(&src, 0, sizeof(src));
        ssize_t n = recvfrom(fd, buf, sizeof(buf), MSG_DONTWAIT, (struct sockaddr *)&src, &src_len);
        if (n <= 0) {
            break;
        }
        if (n == NXRP_PROBE_LEN &&
            src.sin_family == AF_INET &&
            src.sin_port != 0 &&
            memcmp(buf, NXRP_PROBE, NXRP_PROBE_LEN) == 0) {
            (void)send_packet_to_addr(fd, pkt, &src);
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

    int sock = -1;
    RunningApp app;
    memset(&app, 0, sizeof(app));
    LastPeer peer;
    memset(&peer, 0, sizeof(peer));

    uint8_t pkt[NXRP_PACKET_SIZE];
    nxrp_encode_packet(pkt, NXRP_STATE_IDLE, 0, NULL);

    uint32_t ticks_since_bcast = HEARTBEAT_TICKS;
    uint32_t ticks_since_retry = INIT_RETRY_TICKS;
    uint32_t send_failures = 0;

    while (true) {
        if (g_woke_up) {
            g_woke_up = false;
            g_asleep = false;
            close_udp_socket(&sock);
            ticks_since_bcast = HEARTBEAT_TICKS;
            send_failures = 0;
        }

        if (!g_asleep) {
            ticks_since_retry++;
            if (ticks_since_retry >= INIT_RETRY_TICKS) {
                retry_missing_services();
                ticks_since_retry = 0;
            }

            bool lan_up = get_lan_ipv4(NULL, NULL);
            if (lan_up && sock < 0) {
                sock = open_udp_socket();
                send_failures = 0;
            } else if (!lan_up && sock >= 0) {
                close_udp_socket(&sock);
            }

            bool changed = poll_running_app(&app);
            nxrp_encode_packet(pkt, app.state, app.tid, app.name);

            handle_udp_probes(sock, pkt, &peer);

            ticks_since_bcast++;
            if (lan_up && sock >= 0 && (changed || ticks_since_bcast >= HEARTBEAT_TICKS)) {
                if (broadcast_packet(sock, pkt, &peer)) {
                    send_failures = 0;
                } else {
                    send_failures++;
                    if (send_failures >= 3) {
                        close_udp_socket(&sock);
                        send_failures = 0;
                    }
                }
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
            uint8_t sleep_pkt[NXRP_PACKET_SIZE];
            nxrp_encode_packet(sleep_pkt, NXRP_STATE_SLEEPING, 0, NULL);
            (void)broadcast_packet(sock, sleep_pkt, &peer);
            (void)broadcast_packet(sock, sleep_pkt, &peer);
            close_udp_socket(&sock);
            g_asleep = true;
            ueventSignal(&g_sleep_prep_done);
        }
    }

    close_udp_socket(&sock);
    return 0;
}

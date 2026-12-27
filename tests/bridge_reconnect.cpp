// Deterministically interleave the MCU seriallink thread with Bridge.update()
// and route probes. Both ends run the bundled link state machine. One byte
// stands for each RPC so that any stale response on the new wire is visible.
#include <cassert>
#include <cstdint>
#include <deque>
#include <set>
#include <string>
#include <tuple>
#include <type_traits>
#include <utility>
#include <vector>
#include "seriallink/link.h"
#include "transport.h"

using std::string;
static uint32_t now;
static void tick();
static void resetPeer();
static bool resetWhileWaiting, stopReading, simulateTimeout;
static unsigned waits;

struct k_mutex { bool held = false; };
struct k_condvar { unsigned wakes = 0; };
constexpr int K_FOREVER = -1, K_NO_WAIT = 0;
int K_MSEC(int ms) { return ms; }
void k_mutex_init(k_mutex*) {}
int k_mutex_lock(k_mutex* m, int) { assert(!m->held); m->held = true; return 0; }
void k_mutex_unlock(k_mutex* m) { assert(m->held); m->held = false; }
void k_condvar_init(k_condvar*) {}
void k_condvar_broadcast(k_condvar* c) { ++c->wakes; }
void k_condvar_wait(k_condvar* c, k_mutex* m, int) {
    assert(++waits < 10000);  // deterministic failure even if the peer keeps sending heartbeats
    const unsigned before = c->wakes;
    k_mutex_unlock(m);
    if (std::exchange(resetWhileWaiting, false)) resetPeer();
    else tick();
    k_mutex_lock(m, K_FOREVER);
    assert(c->wakes > before);
}

using k_tid_t = int;
using k_thread_stack_t = int;
struct k_thread {};
using Entry = void (*)(void*, void*, void*);
static Entry serialThread;
static void* context;
int* k_thread_stack_alloc(int, int) { return nullptr; }
int k_thread_create(k_thread*, int*, int, Entry fn, void* p, void*, void*, int priority, int, int) {
    if (priority == 4) { serialThread = fn; context = p; }
    return priority;
}
void k_thread_name_set(int, const char*) {}
struct EndOfTick {};
static bool inSerialThread;
void k_msleep(int ms) {
    if (inSerialThread) throw EndOfTick{};
    while (ms--) tick();
}
void k_yield() {}
using atomic_t = int;
#define ATOMIC_INIT(x) x
int atomic_get(const int* i) { return *i; }
int atomic_inc(int* i) { return (*i)++; }
bool atomic_cas(int* i, int old, int value) {
    if (*i != old) return false;
    *i = value;
    return true;
}
uint32_t k_uptime_get_32() { return now; }
uint32_t sys_clock_cycle_get_32() { return now * 1000; }
void duckEnableRouterFifo() {}

struct HardwareSerial {
    std::deque<uint8_t> rx;
    std::vector<uint8_t> tx;
    void begin(unsigned) {}
    explicit operator bool() const { return true; }
    void flush() {}
    int available() { return rx.size(); }
    int read() { int b = rx.front(); rx.pop_front(); return b; }
    void write(const uint8_t* b, size_t n) { tx.insert(tx.end(), b, b + n); }
    void setTimeout(int) {}
    size_t readBytes(uint8_t*, size_t) { return 0; }
} uart;
using Stream = HardwareSerial;
#include "SerialTransport.h"

static string received;
static unsigned nonce = 42;
static bool delayedStart;
static seriallink::Link peer([](void*, const uint8_t* b, size_t n) {
    uart.rx.insert(uart.rx.end(), b, b + n);
}, nullptr);

static void tick() {
    ++now;
    if (delayedStart && now == 4500) peer.begin(nonce, now);
    inSerialThread = true;
    try { serialThread(context, nullptr, nullptr); }
    catch (const EndOfTick&) {}
    inSerialThread = false;
    if (!uart.tx.empty()) {
        peer.onRx(uart.tx.data(), uart.tx.size(), now);
        uart.tx.clear();
    }
    uint8_t buf[512];
    while (!stopReading && peer.available()) {
        const size_t n = peer.read(buf, sizeof(buf));
        received.append(reinterpret_cast<const char*>(buf), n);
    }
    peer.poll(now);
}

static void resetPeer() {
    if (simulateTimeout) {
        uart.rx.clear();
        // Withhold RX until the MCU's own protocol timer closes the link.
        now += seriallink::Timing{}.linkTimeoutMs + 1;
        tick();
        assert(peer.state() == seriallink::State::Closed);
    }
    received.clear();
    peer.begin(++nonce, now);
    k_msleep(20);
    assert(peer.state() == seriallink::State::Established);
}

// Match RPClite's all-bytes write contract, pending IDs and ID reuse on reset.
namespace MsgPack {
using str_t = string;
using arr_size_t = int;
template<typename T> using bin_t = std::vector<T>;
namespace object { struct nil_t {}; }
struct Packer {
    template<typename... A> void serialize(A&&...) {}
    const uint8_t* data() const { return reinterpret_cast<const uint8_t*>("T"); }
    size_t size() const { return 1; }
};
}
constexpr int NOTIFY_SIZE = 3, NOTIFY_MSG = 2, GENERIC_ERR = 255, TIMEOUT_ERR = 251;
constexpr int NO_ERR = 0, DEFAULT_RPC_BUFFER_SIZE = 512;
struct RpcError { int code = 0; string traceback; };
template<size_t> struct RPCRequest {};
static bool request, resetInCallback, resetInResponse, resetInCall, resetInNotify;
static bool resetWhileReading, loseReply;
static std::set<uint32_t> pending;
static unsigned cancelled;
struct RPCServer {
    ITransport& t;
    explicit RPCServer(ITransport& tr) : t(tr) {}
    template<typename... A> bool bind(A&&...) { return true; }
    template<typename... A> bool get_rpc(A&&...) { return std::exchange(request, false); }
    template<typename T> void process_request(T&) {
        if (std::exchange(resetInCallback, false)) resetPeer();
    }
    template<typename T> bool send_response(T&) {
        if (std::exchange(resetInResponse, false)) resetPeer();
        uint8_t b = 'R';
        return t.write(&b, 1) == 1;
    }
};
struct RPCClient {
    ITransport& t;
    uint32_t next = 0;
    explicit RPCClient(ITransport& tr) : t(tr) {}
    RPCClient* get_decoder() { return this; }
    void reset() { next = 0; pending.clear(); }
    void cancel(uint32_t id) { assert(pending.erase(id) == 1); ++cancelled; }
    template<typename... A> void notify(A&&...) {
        if (std::exchange(resetInNotify, false)) resetPeer();
        uint8_t b = 'N';
        assert(t.write(&b, 1) == 1);
    }
    template<typename... A> bool send_rpc(const string& method, uint32_t& id, const A&... args) {
        if (std::exchange(resetInCall, false)) resetPeer();
        uint8_t b = 'S';
        if (method == "$/register") ((b = string(args).back()), ...);
        assert(t.write(&b, 1) == 1);
        id = next++;
        assert(pending.insert(id).second);
        return true;
    }
    template<typename T> bool get_response(uint32_t id, T& out, RpcError&) {
        if (std::exchange(resetWhileReading, false)) {
            resetPeer();
            return false;
        }
        if (loseReply) return false;
        assert(pending.erase(id) == 1);
        if constexpr (std::is_same_v<T, bool>) out = true;
        return true;
    }
};
#include "bridge.h"
BridgeClass Bridge(uart);

int main(int argc, char** argv) {
    const string where = argv[1];
    simulateTimeout = argc > 2 && string(argv[2]) == "link-timeout";
    delayedStart = where == "handshake";
    if (!delayedStart) peer.begin(nonce, now);
    assert(Bridge.begin(115200, BridgeProtocol::Reliable));
    auto* link = Bridge.getLinkTransport();
    assert(link->connected());
    for (auto name : {"duck_command", "duck_cal", "duck_servo", "duck_tof", "duck_show_ip", "duck_imu_cod"})
        assert(Bridge.provide(name, []{}));
    k_msleep(40);
    assert(received == "SNdlofpd");
    received.clear();
    waits = 0;

    if (where == "lost-reply") {
        loseReply = true;
        bool ok = false;
        auto&& rpc = Bridge.call(BIND_METHOD, "duck_tof");
        assert(!rpc.result(ok) && rpc.getErrorCode() == TIMEOUT_ERR);
        assert(cancelled == 1 && pending.empty() && link->connected());
        loseReply = false;
        assert(Bridge.call(BIND_METHOD, "duck_tof").result(ok) && ok);
        k_msleep(40);
        assert(received == "ff");
    } else if (where == "handshake") {
        assert(now >= 4500 && link->session() == 1 && cancelled == 1);
    } else {
        if (where == "idle") {
            resetPeer();
        } else if (where == "response" || where == "callback") {
            request = true;
            resetInCallback = where == "callback";
            resetInResponse = where == "response";
            Bridge.update();
        } else if (where == "rebind" || where == "notification") {
            resetPeer();
            resetInCall = where == "rebind";
            resetInNotify = where == "notification";
            Bridge.update();
            assert(link->session() == 2);
        } else if (where == "probe" || where == "waiting-reply") {
            resetInCall = where == "probe";
            resetWhileReading = where == "waiting-reply";
            bool ok = false;
            assert(!Bridge.call(BIND_METHOD, "duck_tof").result(ok));
        } else {
            assert(where == "partial" || where == "zero-window");
            stopReading = where == "zero-window";
            resetWhileWaiting = !stopReading;
            std::vector<uint8_t> data(4096, 'X');
            assert(link->write(data.data(), data.size()) == data.size());
            if (stopReading) {
                stopReading = false;
                tick();
                assert(peer.state() == seriallink::State::Closed);
                resetPeer();
            }
            assert(link->lastWriteSession() != link->session());
        }
        assert(!link->connected());
        assert(!Bridge.tryNotify("duck_state", {}));
        Bridge.update();
        k_msleep(40);
        assert(link->connected());
        assert(received == "dlofpdN");  // all six routes + buffer notification, no stale bytes
    }
    received.clear();
    request = true;
    Bridge.update();
    assert(Bridge.tryNotify("duck_state", {}));
    k_msleep(40);
    assert(received == "RT" && pending.empty());
}

// State the C handle and the attach path keep, and used to get wrong.
//
//   a. keepalive on a handle with no role yet moves both heartbeats.
//   b. keepalive on a timer thread may overlap the handle's first operation
//      (ThreadSanitizer is the judge).
//   c. shuttle_read into a buffer that is too small leaves no hidden borrow.
//   d. a segment whose cursors point past the ring is refused at open.
//   e. staleness counts silence observed while blocked, not time nobody was
//      looking (a stopped process, a suspended machine).
//   f. create refuses a ring the filesystem has no room for, instead of handing
//      out memory that raises SIGBUS later.
#include <sys/statvfs.h>
#include <unistd.h>

#include <atomic>
#include <cstdio>
#include <cstring>
#include <initializer_list>
#include <thread>

#include "shuttle/platform.hpp"
#include "shuttle/shuttle.hpp"
#include "shuttle/shuttle_c.h"
#include "shuttle/spsc.hpp"

namespace {

int fail(const char* what, long code) {
    std::fprintf(stderr, "FAIL: %s (code=%ld)\n", what, code);
    return 1;
}

char* name_for(char* buf, size_t n, const char* tag) {
    std::snprintf(buf, n, "/shhs%s.%d", tag,
                  static_cast<int>(getpid()) % 1000000);
    shuttle::unlink(buf);
    return buf;
}

int case_keepalive_before_role() {
    char name[64];
    name_for(name, sizeof name, "ka");
    int err = 0;
    shuttle_channel* h = shuttle_create(name, 4096, 1024, &err);
    shuttle::Channel* view = shuttle::open(name, &err);
    if (h == nullptr || view == nullptr) return fail("keepalive: setup", err);
    int fails = 0;
    shuttle_keepalive(h);
    if (view->hdr->producer_heartbeat.load() != 1 ||
        view->hdr->consumer_heartbeat.load() != 1)
        fails += fail("keepalive before a role moved nothing", 0);
    // Once the role is known only that side is vouched for.
    if (shuttle_write(h, "x", 1, SHUTTLE_NONBLOCK) != SHUTTLE_OK)
        fails += fail("keepalive: write", 0);
    const uint64_t c = view->hdr->consumer_heartbeat.load();
    shuttle_keepalive(h);
    if (view->hdr->consumer_heartbeat.load() != c)
        fails += fail("a producer vouched for the consumer", 0);
    shuttle::close(view);
    shuttle_close(h);
    shuttle::unlink(name);
    return fails;
}

int case_keepalive_thread() {
    char name[64];
    name_for(name, sizeof name, "kt");
    int fails = 0;
    for (int i = 0; i < 200 && fails == 0; ++i) {
        int err = 0;
        shuttle_channel* h = shuttle_create(name, 4096, 1024, &err);
        if (h == nullptr) return fail("keepalive thread: create", err);
        std::atomic<bool> stop{false}, up{false};
        std::thread timer([&] {
            while (!stop.load(std::memory_order_relaxed)) {
                shuttle_keepalive(h);
                up.store(true, std::memory_order_relaxed);
            }
        });
        while (!up.load(std::memory_order_relaxed)) std::this_thread::yield();
        char out[8];
        if (shuttle_write(h, "abc", 3, SHUTTLE_NONBLOCK) != SHUTTLE_OK ||
            shuttle_read(h, out, sizeof out, SHUTTLE_NONBLOCK) != 3)
            fails += fail("keepalive thread: transfer", i);
        stop.store(true, std::memory_order_relaxed);
        timer.join();
        shuttle_close(h);
        shuttle::unlink(name);
    }
    return fails;
}

int case_small_buffer() {
    char name[64];
    name_for(name, sizeof name, "sb");
    int err = 0;
    shuttle_channel* h = shuttle_create(name, 4096, 1024, &err);
    if (h == nullptr) return fail("small buffer: create", err);
    int fails = 0;
    char out[16] = {};
    size_t len = 0;
    shuttle_write(h, "first", 5, 0);
    shuttle_write(h, "2nd", 3, 0);
    if (shuttle_read(h, out, 1, 0) != SHUTTLE_ERR_MSG_TOO_LARGE)
        fails += fail("small buffer: want MSG_TOO_LARGE", 0);
    // The caller holds nothing: peek sees the refused message, not the one
    // after it, and a release has nothing to drop.
    if (shuttle_peek_next(h, &len) != SHUTTLE_OK || len != 5)
        fails += fail("small buffer: peek", static_cast<long>(len));
    if (shuttle_release_read(h) != SHUTTLE_ERR_INVALID_ARGS)
        fails += fail("small buffer: release dropped a message", 0);
    if (shuttle_read(h, out, sizeof out, 0) != 5 ||
        std::memcmp(out, "first", 5) != 0)
        fails += fail("small buffer: retry", 0);

    // A borrow the caller DID take survives a refused copy of it.
    const void* p = nullptr;
    if (shuttle_acquire_read(h, &p, &len, 0) != SHUTTLE_OK || len != 3)
        fails += fail("small buffer: acquire", static_cast<long>(len));
    if (shuttle_read(h, out, 1, 0) != SHUTTLE_ERR_MSG_TOO_LARGE)
        fails += fail("small buffer: want MSG_TOO_LARGE under a borrow", 0);
    if (shuttle_release_read(h) != SHUTTLE_OK)
        fails += fail("small buffer: the caller's borrow was lost", 0);
    shuttle_close(h);
    shuttle::unlink(name);
    return fails;
}

int case_damaged_cursors() {
    char name[64];
    name_for(name, sizeof name, "dc");
    int err = 0, fails = 0;
    shuttle::Channel* ch = shuttle::create(name, 4096, 1024, &err);
    if (ch == nullptr) return fail("cursors: create", err);
    std::atomic<uint64_t>* cursors[] = {&ch->hdr->write, &ch->hdr->read,
                                        &ch->hdr->watermark};
    for (int i = 0; i < 3; ++i) {
        for (const uint64_t bad : {uint64_t{4097}, ~uint64_t{0}}) {
            cursors[i]->store(bad);
            shuttle::Channel* o = shuttle::open(name, &err);
            if (o != nullptr || err != shuttle::kErrCorrupt)
                fails += fail("cursors: opened with a bad cursor", i);
            shuttle::close(o);
        }
        // The end of the ring itself is a position a cursor really takes.
        cursors[i]->store(4096);
        shuttle::Channel* o = shuttle::open(name, &err);
        if (o == nullptr) fails += fail("cursors: refused capacity", err);
        shuttle::close(o);
        cursors[i]->store(0);
    }
    shuttle::close(ch);
    shuttle::unlink(name);
    return fails;
}

int case_staleness() {
    constexpr uint64_t kThreshold = 300ull * 1000000;
    int fails = 0;
    shuttle::detail::StaleTracker t;
    if (t.stale(7, kThreshold)) fails += fail("stale: first sample", 0);
    usleep(1000 * 1000);  // nobody looked for a second
    if (t.stale(7, kThreshold))
        fails += fail("stale: an unobserved gap counted in full", 0);
    int samples = 0;
    while (samples < 20 && !t.stale(7, kThreshold)) {
        ++samples;
        usleep(50 * 1000);
    }
    if (samples == 20) fails += fail("stale: real silence never counted", 0);
    if (!t.stale(7, kThreshold))
        fails += fail("stale: a retry on a dead peer waited again", 0);
    if (t.stale(8, kThreshold) || t.stale(8, kThreshold))
        fails += fail("stale: a revived peer was still dead", 0);
    return fails;
}

// More than the filesystem holding `dir` has free, or 0 if it does not say.
size_t too_much(const char* dir) {
    struct statvfs v;
    if (statvfs(dir, &v) != 0 || v.f_blocks == 0) return 0;
    return static_cast<size_t>(v.f_bfree) * v.f_frsize + (size_t{1} << 30);
}

int case_no_room() {
    int fails = 0, err = 0;
    char name[64], path[128];
    name_for(name, sizeof name, "nr");
    // macOS has no /dev/shm to ask, and Shuttle cannot ask there either.
    if (const size_t cap = too_much("/dev/shm")) {
        shuttle::Channel* ch = shuttle::create(name, cap, 1024, &err);
        if (ch != nullptr || err != shuttle::kErrSys)
            fails += fail("no room: shm create", err);
        shuttle::close(ch);
        if (shuttle::unlink(name) != shuttle::kErrNotFound)
            fails += fail("no room: shm create left its name behind", 0);
    } else {
        std::printf("  no room: /dev/shm SKIPPED (reports no size)\n");
    }
    std::snprintf(path, sizeof path, "/tmp/shuttle_no_room.%d",
                  static_cast<int>(getpid()));
    if (const size_t cap = too_much("/tmp")) {
        shuttle::Channel* ch = shuttle::create_file(path, cap, 1024, &err);
        if (ch != nullptr || err != shuttle::kErrSys)
            fails += fail("no room: file create", err);
        shuttle::close(ch);
        if (shuttle::unlink_file(path) != shuttle::kErrNotFound)
            fails += fail("no room: file create left its file behind", 0);
    } else {
        std::printf("  no room: /tmp SKIPPED (reports no size)\n");
    }
    return fails;
}

}  // namespace

int main() {
    int fails = 0;
    fails += case_keepalive_before_role();
    fails += case_keepalive_thread();
    fails += case_small_buffer();
    fails += case_damaged_cursors();
    fails += case_staleness();
    fails += case_no_room();
    if (fails == 0)
        std::printf("handle_state_test ok (platform=%s)\n",
                    shuttle::platform_name());
    return fails == 0 ? 0 : 1;
}

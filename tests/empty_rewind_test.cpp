// EMPTY REWIND: any payload <= max_payload must go through once the consumer
// drains, even when one frame is larger than half the ring.
//
// Before the rewind existed, an empty ring resting at read == write == x could
// refuse a frame longer than both [x, cap) and [0, x) forever. The two blocked
// peers kept each other's heartbeat fresh, so it was a silent deadlock with no
// kErrPeerDead. See EMPTY REWIND in include/shuttle/spsc.hpp.
//
//   a. EVERY OFFSET. For every resting offset x and every frame size n of a
//      small ring: at most one refused attempt, then success, byte-exact. The
//      number of genuinely stuck (x, n) pairs is counted and must be nonzero,
//      or the sweep would prove nothing.
//   b. PEEK. In the rewind window peek says "would block" and moves nothing.
//   c. BLOCKING THREADS. capacity == exactly one max frame, random sizes,
//      both sides parking, classic and page-aligned framing.
//   d. C ABI. NONBLOCK, DROP_NEWEST and the zero-copy acquire path.
#include <unistd.h>

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <thread>
#include <vector>

#include "shuttle/shuttle.hpp"
#include "shuttle/shuttle_c.h"
#include "shuttle/spsc.hpp"

namespace {

int fail(const char* what, long code) {
    std::fprintf(stderr, "FAIL: %s (code=%ld)\n", what, code);
    return 1;
}

unsigned char fill_byte(uint64_t msg, uint64_t i) {
    return static_cast<unsigned char>(msg * 131u + i * 7u + (i >> 8));
}

char* name_for(char* buf, size_t n, const char* tag) {
    std::snprintf(buf, n, "/shrw%s.%d", tag,
                  static_cast<int>(getpid()) % 1000000);
    shuttle::unlink(buf);
    return buf;
}

// --- (a) every resting offset, every frame size ------------------------------

int case_every_offset() {
    constexpr uint64_t kCap = 64;
    constexpr uint64_t kMaxP = kCap - shuttle::kFrameHeader;
    char name[64];
    name_for(name, sizeof name, "all");
    int stuck = 0;
    int fails = 0;
    for (uint64_t x = shuttle::kFrameHeader; x <= kCap && fails == 0; ++x) {
        for (uint64_t len = 0; len <= kMaxP && fails == 0; ++len) {
            int err = 0;
            shuttle::Channel* ch = shuttle::create(name, kCap, kMaxP, &err);
            if (ch == nullptr) return fail("every_offset: create", err);
            shuttle::Producer p(ch);
            shuttle::Consumer c(ch);
            unsigned char msg[kCap];
            const unsigned char* got = nullptr;
            uint64_t got_len = 0;

            // One message of span x parks both cursors at x.
            for (uint64_t i = 0; i < kCap; ++i) msg[i] = fill_byte(len, i);
            if (p.try_write(msg, x - shuttle::kFrameHeader) != shuttle::kOk ||
                c.try_read(&got, &got_len) != shuttle::kOk) {
                fails += fail("every_offset: positioning", (long)x);
            }
            c.release();

            const uint64_t span = shuttle::kFrameHeader + len;
            const bool is_stuck = kCap - x < span && x <= span;
            stuck += is_stuck ? 1 : 0;

            int rc = p.try_write(msg, len);
            if (rc != (is_stuck ? shuttle::kErrWouldBlock : shuttle::kOk))
                fails += fail("every_offset: first attempt", rc);
            if (is_stuck) {
                // The consumer finds nothing, but its attempt completes the
                // rewind, so the retry must succeed.
                if (c.try_read(&got, &got_len) != shuttle::kErrWouldBlock)
                    fails += fail("every_offset: rewind invented data", 0);
                rc = p.try_write(msg, len);
                if (rc != shuttle::kOk)
                    fails += fail("every_offset: retry refused", rc);
            }
            if (c.try_read(&got, &got_len) != shuttle::kOk || got_len != len ||
                std::memcmp(got, msg, len) != 0) {
                fails += fail("every_offset: payload", (long)got_len);
            }
            c.release();
            shuttle::close(ch);
            shuttle::unlink(name);
        }
    }
    if (stuck == 0) fails += fail("every_offset: no stuck state reached", 0);
    std::printf("  every offset: %d stuck states resolved\n", stuck);
    return fails;
}

// --- (b) peek inside the rewind window ---------------------------------------

int case_peek() {
    char name[64];
    name_for(name, sizeof name, "peek");
    int err = 0;
    shuttle::Channel* ch = shuttle::create(name, 100, 60, &err);
    if (ch == nullptr) return fail("peek: create", err);
    shuttle::Producer p(ch);
    shuttle::Consumer c(ch);
    int fails = 0;
    unsigned char msg[60] = {};
    const unsigned char* got = nullptr;
    uint64_t len = 0;
    // Leave plausible-looking stale bytes at offset 0: a peek that decoded them
    // would report a message that does not exist.
    if (p.try_write(msg, 42) != shuttle::kOk ||
        c.try_read(&got, &len) != shuttle::kOk) {
        fails += fail("peek: positioning", 0);
    }
    c.release();
    if (p.try_write(msg, 52) != shuttle::kErrWouldBlock)
        fails += fail("peek: expected the stuck state", 0);
    if (ch->hdr->write.load() != 0 || ch->hdr->watermark.load() != 50)
        fails += fail("peek: producer did not rewind", 0);
    len = 777;
    const int rc = c.peek_next(&len);
    if (rc != shuttle::kErrWouldBlock || len != 777)
        fails += fail("peek: in the rewind window", rc);
    if (ch->hdr->read.load() != 50) fails += fail("peek: moved read", 0);
    if (c.try_read(&got, &len) != shuttle::kErrWouldBlock ||
        p.try_write(msg, 52) != shuttle::kOk ||
        c.peek_next(&len) != shuttle::kOk || len != 52) {
        fails += fail("peek: after the rewind", (long)len);
    }
    shuttle::close(ch);
    shuttle::unlink(name);
    return fails;
}

// --- (c) both sides blocking, capacity == one max frame ----------------------

int case_threads(const char* tag, uint32_t flags, size_t cap, size_t max_len,
                 uint64_t messages) {
    char name[64];
    name_for(name, sizeof name, tag);
    int err = 0;
    shuttle::Channel* ch = shuttle::create(name, cap, max_len, &err, flags);
    if (ch == nullptr) return fail("threads: create", err);
    int prc = shuttle::kOk;
    int crc = shuttle::kOk;
    uint64_t bad = 0;
    auto len_of = [max_len](uint64_t i) {
        return (i * 2654435761ull >> 7) % (max_len + 1);
    };
    std::thread producer([&] {
        shuttle::Producer p(ch);
        std::vector<unsigned char> buf(max_len + 1);
        for (uint64_t i = 0; i < messages && prc == shuttle::kOk; ++i) {
            const uint64_t n = len_of(i);
            for (uint64_t b = 0; b < n; ++b) buf[b] = fill_byte(i, b);
            prc = p.write(buf.data(), n);
        }
    });
    std::thread consumer([&] {
        shuttle::Consumer c(ch);
        for (uint64_t i = 0; i < messages; ++i) {
            const unsigned char* got = nullptr;
            uint64_t n = 0;
            crc = c.read(&got, &n);
            if (crc != shuttle::kOk) return;
            if (n != len_of(i)) ++bad;
            for (uint64_t b = 0; b < n; ++b) bad += got[b] != fill_byte(i, b);
            c.release();
        }
    });
    producer.join();
    consumer.join();
    shuttle::close(ch);
    shuttle::unlink(name);
    int fails = 0;
    if (prc != shuttle::kOk) fails += fail("threads: producer", prc);
    if (crc != shuttle::kOk) fails += fail("threads: consumer", crc);
    if (bad != 0) fails += fail("threads: corrupt payload", (long)bad);
    return fails;
}

// --- (d) the C ABI entry points ----------------------------------------------

int case_cabi() {
    char name[64];
    name_for(name, sizeof name, "abi");
    int err = 0;
    shuttle_channel* tx = shuttle_create(name, 100, 60, &err);
    if (tx == nullptr) return fail("cabi: create", err);
    shuttle_channel* rx = shuttle_open(name, &err);
    if (rx == nullptr) return fail("cabi: open", err);
    int fails = 0;
    char msg[60] = {};
    char out[60];

    auto position = [&](size_t len) {
        return shuttle_write(tx, msg, len, 0) == SHUTTLE_OK &&
               shuttle_read(rx, out, sizeof out, 0) == static_cast<long>(len);
    };
    // Cursors at 50; a 52-byte payload (span 60) fits on neither side.
    if (!position(42)) fails += fail("cabi: positioning", 0);
    int rc = shuttle_write(tx, msg, 52, SHUTTLE_DROP_NEWEST);
    if (rc != SHUTTLE_DROPPED) fails += fail("cabi: drop-newest", rc);
    long n = shuttle_read(rx, out, sizeof out, SHUTTLE_NONBLOCK);
    if (n != SHUTTLE_ERR_WOULD_BLOCK) fails += fail("cabi: empty read", n);
    rc = shuttle_write(tx, msg, 52, SHUTTLE_DROP_NEWEST);
    if (rc != SHUTTLE_OK) fails += fail("cabi: drop-newest retry", rc);
    n = shuttle_read(rx, out, sizeof out, 0);
    if (n != 52) fails += fail("cabi: read", n);

    // Cursors at 60 now; a 60-byte payload (span 68) is stuck again.
    void* span = nullptr;
    rc = shuttle_acquire_write(tx, &span, 60, SHUTTLE_NONBLOCK);
    if (rc != SHUTTLE_ERR_WOULD_BLOCK) fails += fail("cabi: acquire", rc);
    n = shuttle_read(rx, out, sizeof out, SHUTTLE_NONBLOCK);
    if (n != SHUTTLE_ERR_WOULD_BLOCK) fails += fail("cabi: empty read 2", n);
    rc = shuttle_acquire_write(tx, &span, 60, SHUTTLE_NONBLOCK);
    if (rc != SHUTTLE_OK) {
        fails += fail("cabi: acquire retry", rc);
    } else {
        std::memset(span, 0x5A, 60);
        if (shuttle_commit_write(tx, 60) != SHUTTLE_OK ||
            shuttle_read(rx, out, sizeof out, 0) != 60 || out[59] != 0x5A) {
            fails += fail("cabi: zero-copy payload", 0);
        }
    }
    shuttle_close(rx);
    shuttle_close(tx);
    shuttle_unlink(name);
    return fails;
}

}  // namespace

int main() {
    const size_t page = static_cast<size_t>(shuttle::page_size());
    int fails = 0;
    fails += case_every_offset();
    fails += case_peek();
    fails += case_threads("cls", 0, 1000 + shuttle::kFrameHeader, 1000, 20000);
    fails += case_threads("aln", shuttle::kFlagAlignedSpans, 4 * page,
                          3 * page, 3000);
    fails += case_cabi();
    if (fails == 0) {
        std::printf("empty_rewind_test ok (platform=%s)\n",
                    shuttle::platform_name());
    }
    return fails == 0 ? 0 : 1;
}

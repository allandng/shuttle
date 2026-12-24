// open() racing create(): between creating the segment object and sizing it, a
// healthy creator's object is zero bytes long. open() must wait that out under
// its init deadline instead of reporting kErrCorrupt.
//
//   a. HELD WINDOW. The zero-length window is held open for 200 ms by hand,
//      then the object is sized and published. open() must succeed.
//   b. STILL CORRUPT. A nonzero object too small for any header is a verdict,
//      not a race: kErrCorrupt, immediately.
//   c. LIVE RACE. A create/unlink loop against an open loop. Only kOk and
//      kErrNotFound are legal outcomes.
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#include <atomic>
#include <cstdio>
#include <cstring>
#include <thread>

#include "shuttle/platform.hpp"
#include "shuttle/shuttle.hpp"

namespace {

int fail(const char* what, long code) {
    std::fprintf(stderr, "FAIL: %s (code=%ld)\n", what, code);
    return 1;
}

char* name_for(char* buf, size_t n, const char* tag) {
    std::snprintf(buf, n, "/shor%s.%d", tag,
                  static_cast<int>(getpid()) % 1000000);
    shuttle::unlink(buf);
    return buf;
}

int case_held_window() {
    char donor_name[64], name[64];
    name_for(donor_name, sizeof donor_name, "don");
    name_for(name, sizeof name, "win");
    // A real channel supplies the header bytes to publish by hand.
    int err = 0;
    shuttle::Channel* donor = shuttle::create(donor_name, 4096, 1024, &err);
    if (donor == nullptr) return fail("held window: donor create", err);
    const int fd = shm_open(name, O_CREAT | O_EXCL | O_RDWR, 0600);
    if (fd < 0) return fail("held window: shm_open", errno);

    shuttle::Channel* opened = nullptr;
    int open_err = 1;
    std::thread opener([&] { opened = shuttle::open(name, &open_err); });
    usleep(200 * 1000);
    int fails = 0;
    if (ftruncate(fd, static_cast<off_t>(donor->map_len)) != 0)
        fails += fail("held window: ftruncate", errno);
    void* p = mmap(nullptr, donor->map_len, PROT_READ | PROT_WRITE, MAP_SHARED,
                   fd, 0);
    if (p == MAP_FAILED) {
        fails += fail("held window: mmap", errno);
    } else {
        auto* h = static_cast<shuttle::ChannelHeader*>(p);
        h->magic = donor->hdr->magic;
        h->version = donor->hdr->version;
        h->flags = donor->hdr->flags;
        h->data_offset = donor->hdr->data_offset;
        h->data_capacity = donor->hdr->data_capacity;
        h->max_payload = donor->hdr->max_payload;
        h->init_state.store(shuttle::kInitReady, std::memory_order_release);
    }
    opener.join();
    if (opened == nullptr) fails += fail("held window: open", open_err);
    shuttle::close(opened);
    if (p != MAP_FAILED) munmap(p, donor->map_len);
    ::close(fd);
    shuttle::close(donor);
    shuttle::unlink(donor_name);
    shuttle::unlink(name);
    return fails;
}

int case_still_corrupt() {
    char path[128];
    std::snprintf(path, sizeof path, "/tmp/shuttle_open_race.%d",
                  static_cast<int>(getpid()));
    ::unlink(path);
    const int fd = ::open(path, O_CREAT | O_EXCL | O_RDWR, 0600);
    if (fd < 0 || ftruncate(fd, 16) != 0) return fail("small: setup", errno);
    int err = 0;
    const uint64_t t0 = shuttle::monotonic_ns();
    shuttle::Channel* ch = shuttle::open_file(path, &err);
    const uint64_t took = shuttle::monotonic_ns() - t0;
    int fails = 0;
    if (ch != nullptr || err != shuttle::kErrCorrupt)
        fails += fail("small: want kErrCorrupt", err);
    if (took > 2000000000ull) fails += fail("small: waited", (long)took);
    shuttle::close(ch);
    ::close(fd);
    ::unlink(path);
    return fails;
}

int case_live_race() {
    char name[64];
    name_for(name, sizeof name, "live");
    std::atomic<bool> stop{false};
    int bad_err = 0;
    long opens = 0;
    std::thread opener([&] {
        while (!stop.load(std::memory_order_relaxed)) {
            int err = 0;
            shuttle::Channel* ch = shuttle::open(name, &err);
            if (ch != nullptr) {
                ++opens;
                shuttle::close(ch);
            } else if (err != shuttle::kErrNotFound) {
                bad_err = err;
            }
        }
    });
    int fails = 0;
    for (int i = 0; i < 5000; ++i) {
        int err = 0;
        shuttle::Channel* ch = shuttle::create(name, 4096, 1024, &err);
        if (ch == nullptr) {
            fails += fail("live race: create", err);
            break;
        }
        shuttle::unlink(name);
        shuttle::close(ch);
    }
    stop.store(true);
    opener.join();
    if (bad_err != 0) fails += fail("live race: open", bad_err);
    std::printf("  live race: %ld opens landed\n", opens);
    return fails;
}

}  // namespace

int main() {
    int fails = 0;
    fails += case_held_window();
    fails += case_still_corrupt();
    fails += case_live_race();
    if (fails == 0) {
        std::printf("open_race_test ok (platform=%s)\n",
                    shuttle::platform_name());
    }
    return fails == 0 ? 0 : 1;
}

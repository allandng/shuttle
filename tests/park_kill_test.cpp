// A peer SIGKILLed while PARKED, then replaced. This is an ordinary service
// restart: a blocked process spends nearly all its time parked, so that is where
// a kill lands. The survivor must keep making progress with every replacement.
//
//   a. the consumer is killed while parked on an empty ring; the producer
//      survives.
//   b. the producer is killed while parked on a full ring; the consumer
//      survives.
//
// Before v1.4.0 Linux parked on a process-shared condvar. glibc keeps counting a
// waiter that died inside pthread_cond_timedwait, so after a kill or two the
// survivor's pthread_cond_signal blocked forever, inside a NONBLOCK write as
// readily as a blocking one. No heartbeat verdict could end that, because the
// survivor was not waiting for its peer.
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <sys/select.h>
#include <sys/wait.h>
#include <unistd.h>

#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#include "shuttle/platform.hpp"
#include "shuttle/shuttle.hpp"
#include "shuttle/spsc.hpp"

extern char** environ;

namespace {

constexpr int kRounds = 10;
constexpr uint64_t kLen = 1000;
constexpr uint64_t kDeadlineNs = 10ull * 1000000000ull;

int fail(const char* what, long code) {
    std::fprintf(stderr, "FAIL: %s (code=%ld)\n", what, code);
    return 1;
}

template <typename Pred>
bool wait_for(Pred pred) {
    const uint64_t t0 = shuttle::monotonic_ns();
    while (!pred()) {
        if (shuttle::monotonic_ns() - t0 > kDeadlineNs) return false;
        usleep(1000);
    }
    return true;
}

// Runs this binary again as `role` ("victim" or "survivor").
pid_t spawn(const char* self, const char* role, const char* name, bool consumer,
            int cmd, int ack) {
    char fds[2][16];
    std::snprintf(fds[0], sizeof fds[0], "%d", cmd);
    std::snprintf(fds[1], sizeof fds[1], "%d", ack);
    const char* argv[] = {self,   role,   name, consumer ? "consumer" : "producer",
                          fds[0], fds[1], nullptr};
    pid_t pid = -1;
    if (posix_spawn(&pid, self, nullptr, nullptr, const_cast<char**>(argv),
                    environ) != 0)
        return -1;
    return pid;
}

void kill_and_reap(pid_t pid) {
    if (pid <= 0) return;
    kill(pid, SIGKILL);
    waitpid(pid, nullptr, 0);
}

// The victim: does its half of the traffic forever, parked whenever the ring
// gives it nothing to do.
[[noreturn]] void victim(const char* name, bool consumer) {
    int err = 0;
    shuttle::Channel* ch = shuttle::open(name, &err);
    if (ch == nullptr) _exit(3);
    unsigned char buf[kLen] = {};
    if (consumer) {
        shuttle::Consumer c(ch);
        for (;;) {
            const unsigned char* p = nullptr;
            uint64_t len = 0;
            if (c.read(&p, &len) != shuttle::kOk) _exit(4);
            c.release();
        }
    }
    shuttle::Producer p(ch);
    for (;;) {
        if (p.write(buf, kLen) != shuttle::kOk) _exit(4);
    }
}

// The survivor: one turn per byte received on `cmd`, one byte back on
// `ack`. A separate process so that a hang is something the parent can see.
[[noreturn]] void survivor(const char* name, bool consumer, int cmd, int ack) {
    int err = 0;
    shuttle::Channel* ch = shuttle::open(name, &err);
    if (ch == nullptr) _exit(3);
    shuttle::Producer p(ch);
    shuttle::Consumer c(ch);
    unsigned char buf[kLen] = {};
    char b;
    while (::read(cmd, &b, 1) == 1) {
        if (consumer) {
            // Two: a frame freed at the very start of the ring is not yet
            // enough for the producer to wrap into.
            for (int i = 0; i < 2; ++i) {
                const unsigned char* q = nullptr;
                uint64_t len = 0;
                if (c.try_read(&q, &len) != shuttle::kOk) _exit(5);
                c.release();
            }
        } else if (p.try_write(buf, kLen) != shuttle::kOk) {
            _exit(5);
        }
        if (::write(ack, &b, 1) != 1) _exit(6);
    }
    _exit(0);
}

int run(const char* self, bool victim_consumes) {
    const char* what = victim_consumes ? "parked consumer" : "parked producer";
    char name[64];
    std::snprintf(name, sizeof name, "/shpk%d.%d", victim_consumes ? 1 : 0,
                  static_cast<int>(getpid()) % 1000000);
    shuttle::unlink(name);
    int err = 0;
    shuttle::Channel* ch = shuttle::create(name, 4096, 1024, &err);
    if (ch == nullptr) return fail("create", err);
    auto& victim_hb = victim_consumes ? ch->hdr->consumer_heartbeat
                                      : ch->hdr->producer_heartbeat;
    auto& victim_cursor = victim_consumes ? ch->hdr->read : ch->hdr->write;

    int cmd[2], ack[2];
    if (pipe(cmd) != 0 || pipe(ack) != 0) return fail("pipe", errno);
    // The parent's ends must not leak into the children, or the survivor would
    // hold its own command pipe open.
    fcntl(cmd[1], F_SETFD, FD_CLOEXEC);
    fcntl(ack[0], F_SETFD, FD_CLOEXEC);
    const pid_t surv =
        spawn(self, "survivor", name, !victim_consumes, cmd[0], ack[1]);
    ::close(cmd[0]);
    ::close(ack[1]);

    int fails = 0;
    pid_t vic = -1;
    for (int round = 0; round < kRounds && fails == 0; ++round) {
        kill_and_reap(vic);  // it is parked: see below
        vic = spawn(self, "victim", name, victim_consumes, -1, -1);

        // The waiting flag cannot tell us this victim is parked, because the
        // previous one died with it set. The heartbeat can: with nothing to do
        // it moves once per park, so three beats with the cursor still mean the
        // victim is asleep in a park.
        uint64_t cur = victim_cursor.load(), hb = victim_hb.load();
        const bool parked = wait_for([&] {
            const uint64_t c = victim_cursor.load();
            if (c != cur) {
                cur = c;
                hb = victim_hb.load();
            }
            return victim_hb.load() >= hb + 3;
        });
        if (!parked) {
            fails += fail("victim never parked, round", round);
            break;
        }
        usleep(5000);

        char b = 'x';
        if (::write(cmd[1], &b, 1) != 1) fails += fail("cmd pipe", errno);
        if (!wait_for([&] { return victim_cursor.load() != cur; })) {
            std::fprintf(stderr, "%s: no progress after %d kills\n", what,
                         round);
            fails += fail("replacement saw nothing, round", round);
            break;
        }
        // The victim moved, so the survivor's cursor store landed. Its call
        // must also RETURN, which is what used to hang.
        fd_set rd;
        FD_ZERO(&rd);
        FD_SET(ack[0], &rd);
        timeval tv{10, 0};
        if (select(ack[0] + 1, &rd, nullptr, nullptr, &tv) != 1 ||
            ::read(ack[0], &b, 1) != 1) {
            std::fprintf(stderr, "%s: survivor stuck after %d kills\n", what,
                         round);
            fails += fail("survivor call never returned, round", round);
        }
        // Let the victim use up what it was given and park again.
        const uint64_t hb2 = victim_hb.load();
        if (!wait_for([&] { return victim_hb.load() >= hb2 + 2; }))
            fails += fail("victim did not park again, round", round);
    }
    kill_and_reap(vic);
    kill_and_reap(surv);
    ::close(cmd[1]);
    ::close(ack[0]);
    shuttle::close(ch);
    shuttle::unlink(name);
    if (fails == 0) std::printf("  %s: %d kills survived\n", what, kRounds);
    return fails;
}

}  // namespace

int main(int argc, char** argv) {
    if (argc == 6) {
        const bool consumer = std::strcmp(argv[3], "consumer") == 0;
        if (std::strcmp(argv[1], "victim") == 0) victim(argv[2], consumer);
        survivor(argv[2], consumer, std::atoi(argv[4]), std::atoi(argv[5]));
    }
    int fails = 0;
    fails += run(argv[0], true);
    fails += run(argv[0], false);
    if (fails == 0)
        std::printf("park_kill_test ok (platform=%s)\n",
                    shuttle::platform_name());
    return fails == 0 ? 0 : 1;
}

// One message through the C++ API, linking shuttle::core only.
#include <cstdio>
#include <cstring>

#include <shuttle/shuttle.hpp>
#include <shuttle/spsc.hpp>

int main() {
    const char* name = "/shuttle-use-core";
    shuttle::unlink(name);  // a leftover from an interrupted run
    int err = 0;
    shuttle::Channel* a = shuttle::create(name, 4096, 1024, &err);
    shuttle::Channel* b = a != nullptr ? shuttle::open(name, &err) : nullptr;
    bool ok = false;
    if (b != nullptr) {
        shuttle::Producer tx(a);
        shuttle::Consumer rx(b);
        const unsigned char* p = nullptr;
        uint64_t len = 0;
        ok = tx.write("hello", 5) == shuttle::kOk &&
             rx.read(&p, &len) == shuttle::kOk && len == 5 &&
             std::memcmp(p, "hello", 5) == 0;
        if (ok) rx.release();
    }
    if (!ok) std::fprintf(stderr, "use_core: roundtrip failed (err=%d)\n", err);
    if (b != nullptr) shuttle::close(b);
    if (a != nullptr) shuttle::close(a);
    shuttle::unlink(name);
    return ok ? 0 : 1;
}

// One message through the C ABI, linking shuttle::c only.
#include <shuttle/shuttle_c.h>

#include <cstdio>
#include <cstring>

int main() {
    const char* name = "/shuttle-use-c";
    shuttle_unlink(name);  // a leftover from an interrupted run
    int err = 0;
    shuttle_channel* tx = shuttle_create(name, 4096, 1024, &err);
    shuttle_channel* rx = tx != nullptr ? shuttle_open(name, &err) : nullptr;
    char out[16] = {};
    const bool ok = rx != nullptr && shuttle_write(tx, "hello", 5, 0) == 0 &&
                    shuttle_read(rx, out, sizeof out, 0) == 5 &&
                    std::memcmp(out, "hello", 5) == 0;
    if (!ok) std::fprintf(stderr, "use_c: roundtrip failed (err=%d)\n", err);
    if (rx != nullptr) shuttle_close(rx);
    if (tx != nullptr) shuttle_close(tx);
    shuttle_unlink(name);
    return ok ? 0 : 1;
}

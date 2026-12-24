// The open/close bookkeeping in the CUDA device glue, run against a fake
// runtime (tests/fake_cuda/). It proves the handle cache closes the right
// allocation exactly once. It proves nothing about real GPU behavior.
#include <cuda_runtime.h>

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <map>

#include "shuttle/shuttle_cuda.h"

namespace {

unsigned char g_mem[4][256];  // fake device allocations, handle byte 0 = index
std::map<void*, int> g_mapped;
int g_fails = 0;

void check(bool ok, const char* what) {
    if (ok) return;
    std::fprintf(stderr, "FAIL: %s\n", what);
    ++g_fails;
}

shuttle_cuda_desc desc_for(int alloc, uint64_t offset) {
    shuttle_cuda_desc d;
    int cuda_err = 0;
    check(shuttle_cuda_desc_from_devptr(&d, g_mem[alloc], offset, 16, 0,
                                        &cuda_err) == SHUTTLE_CUDA_OK,
          "desc_from_devptr");
    return d;
}

}  // namespace

extern "C" {
cudaError_t cudaIpcGetMemHandle(cudaIpcMemHandle_t* h, void* p) {
    std::memset(h, 0, sizeof *h);
    for (int i = 0; i < 4; ++i) {
        if (p == g_mem[i]) {
            h->reserved[0] = static_cast<char>(i + 1);
            return cudaSuccess;
        }
    }
    return cudaErrorInvalidValue;
}
cudaError_t cudaIpcOpenMemHandle(void** p, cudaIpcMemHandle_t h, unsigned) {
    *p = g_mem[h.reserved[0] - 1];
    if (g_mapped.count(*p) != 0) return cudaErrorAlreadyMapped;
    g_mapped[*p] = 1;
    return cudaSuccess;
}
cudaError_t cudaIpcCloseMemHandle(void* p) {
    return g_mapped.erase(p) == 1 ? cudaSuccess : cudaErrorInvalidValue;
}
cudaError_t cudaIpcGetEventHandle(cudaIpcEventHandle_t* h, cudaEvent_t) {
    std::memset(h, 0, sizeof *h);
    return cudaSuccess;
}
}  // extern "C"

int main() {
    int e = 0;
    const shuttle_cuda_desc a = desc_for(0, 0), a2 = desc_for(0, 64);
    const shuttle_cuda_desc b = desc_for(1, 32), c = desc_for(2, 0);
    void *pa = nullptr, *pa2 = nullptr, *pb = nullptr, *pc = nullptr;
    check(shuttle_cuda_open(&a, &pa, &e) == SHUTTLE_CUDA_OK, "open a");
    check(shuttle_cuda_open(&b, &pb, &e) == SHUTTLE_CUDA_OK, "open b");
    check(shuttle_cuda_open(&c, &pc, &e) == SHUTTLE_CUDA_OK, "open c");
    // Same allocation, other offset: shares the mapping, never reopens it.
    check(shuttle_cuda_open(&a2, &pa2, &e) == SHUTTLE_CUDA_OK, "open a2");
    check(pa2 == g_mem[0] + 64 && pb == g_mem[1] + 32, "biased pointers");

    // Closing the highest address must not release a lower allocation.
    check(shuttle_cuda_close(pc, &e) == SHUTTLE_CUDA_OK, "close c");
    check(g_mapped.count(g_mem[2]) == 0 && g_mapped.count(g_mem[0]) == 1 &&
              g_mapped.count(g_mem[1]) == 1,
          "close c released only c");
    check(shuttle_cuda_close(pc, &e) == SHUTTLE_CUDA_ERR_NOT_OPEN,
          "double close");
    check(shuttle_cuda_close(g_mem[1], &e) == SHUTTLE_CUDA_ERR_NOT_OPEN,
          "close of a pointer never handed out");
    check(shuttle_cuda_close(pa, &e) == SHUTTLE_CUDA_OK, "close a");
    check(g_mapped.count(g_mem[0]) == 1, "a2 keeps the mapping alive");
    check(shuttle_cuda_close(pa2, &e) == SHUTTLE_CUDA_OK, "close a2");
    check(shuttle_cuda_close(pb, &e) == SHUTTLE_CUDA_OK, "close b");
    check(g_mapped.empty(), "everything released");
    if (g_fails == 0) std::printf("cuda_glue_test ok (fake runtime)\n");
    return g_fails == 0 ? 0 : 1;
}

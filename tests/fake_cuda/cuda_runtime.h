/* A FAKE cuda_runtime.h: just enough declarations to compile the device glue in
 * src/shuttle_cuda.cpp without a CUDA toolkit. Not a real CUDA header and never
 * installed. tests/cuda_glue_test.cpp supplies the definitions. It says nothing
 * about how a GPU behaves. */
#ifndef SHUTTLE_FAKE_CUDA_RUNTIME_H
#define SHUTTLE_FAKE_CUDA_RUNTIME_H

typedef enum cudaError {
    cudaSuccess = 0,
    cudaErrorInvalidValue = 1,
    cudaErrorAlreadyMapped = 207
} cudaError_t;
typedef struct CUevent_st* cudaEvent_t;
typedef struct cudaIpcMemHandle_st {
    char reserved[64];
} cudaIpcMemHandle_t;
typedef struct cudaIpcEventHandle_st {
    char reserved[64];
} cudaIpcEventHandle_t;
#define cudaIpcMemLazyEnablePeerAccess 0x01

#ifdef __cplusplus
extern "C" {
#endif
cudaError_t cudaIpcGetMemHandle(cudaIpcMemHandle_t* handle, void* devPtr);
cudaError_t cudaIpcOpenMemHandle(void** devPtr, cudaIpcMemHandle_t handle,
                                 unsigned int flags);
cudaError_t cudaIpcCloseMemHandle(void* devPtr);
cudaError_t cudaIpcGetEventHandle(cudaIpcEventHandle_t* handle,
                                  cudaEvent_t event);
#ifdef __cplusplus
}
#endif

#endif

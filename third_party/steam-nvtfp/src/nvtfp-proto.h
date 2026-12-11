/* Wire protocol between steamwebhelper-nv-tfp-vk.so and nvtfp-helper. */
#pragma once
#include <stdint.h>

#define NVTFP_SOCK_FD 3
enum { NVTFP_OP_SETUP = 1, NVTFP_OP_COPY = 2, NVTFP_OP_FREE = 3 };

typedef struct {
    uint32_t op, id;
    uint32_t w, h, depth, stride, offset, pad;
    uint64_t modifier;
} NvtfpReq;                 /* SETUP carries the pixmap dma-buf fd */

typedef struct {
    int32_t ok, pad;
    uint64_t size;          /* SETUP: allocation size of the returned memory fd */
} NvtfpRep;                 /* SETUP reply carries the shared memory fd */

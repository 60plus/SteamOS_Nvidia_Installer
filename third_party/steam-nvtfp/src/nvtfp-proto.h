/* Wire protocol between steamwebhelper-nv-tfp-vk.so and nvtfp-helper:
 * fixed-size messages over SOCK_SEQPACKET, with at most one fd (SCM_RIGHTS). */
#pragma once
#include <errno.h>
#include <stdint.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#define NVTFP_PROTO_VERSION 2
#define NVTFP_SOCK_FD 3
/* Device UUID (hex) of the GPU Steam renders on, passed in the environment. */
#define NVTFP_UUID_ENV "NVTFP_GPU_UUID"
#define NVTFP_UUID_SIZE 16

enum { NVTFP_OP_SETUP = 1, NVTFP_OP_COPY = 2, NVTFP_OP_FREE = 3 };

typedef struct {
    uint32_t op, id;
    uint32_t w, h, depth, stride, offset, pad;
    uint64_t modifier;
} NvtfpReq;                 /* SETUP carries the pixmap dma-buf fd */

typedef struct {
    int32_t ok;
    int32_t late;           /* COPY: pending writes did not finish in time, copy again */
    uint64_t size;          /* SETUP: size of the returned memory fd; hello: protocol version */
} NvtfpRep;                 /* SETUP reply carries the shared memory fd */

/* Send one message, optionally with an fd. Does not close the fd. */
static inline int nvtfp_send(int sock, const void *msg, size_t len, int fd) {
    union { char buf[CMSG_SPACE(sizeof(int))]; struct cmsghdr align; } ctl;
    struct iovec iov = { (void *)msg, len };
    struct msghdr m = { .msg_iov = &iov, .msg_iovlen = 1 };
    if (fd >= 0) {
        memset(&ctl, 0, sizeof(ctl));
        m.msg_control = ctl.buf;
        m.msg_controllen = sizeof(ctl.buf);
        struct cmsghdr *c = CMSG_FIRSTHDR(&m);
        c->cmsg_level = SOL_SOCKET;
        c->cmsg_type = SCM_RIGHTS;
        c->cmsg_len = CMSG_LEN(sizeof(int));
        memcpy(CMSG_DATA(c), &fd, sizeof(int));
    }
    ssize_t n;
    do n = sendmsg(sock, &m, MSG_NOSIGNAL); while (n < 0 && errno == EINTR);
    return n == (ssize_t)len;
}

/* Receive one message. *fd is the fd that came with it, or -1. */
static inline int nvtfp_recv(int sock, void *msg, size_t len, int *fd) {
    union { char buf[CMSG_SPACE(sizeof(int))]; struct cmsghdr align; } ctl;
    struct iovec iov = { msg, len };
    struct msghdr m = { .msg_iov = &iov, .msg_iovlen = 1, .msg_control = ctl.buf, .msg_controllen = sizeof(ctl.buf) };
    *fd = -1;
    ssize_t n;
    do n = recvmsg(sock, &m, MSG_CMSG_CLOEXEC); while (n < 0 && errno == EINTR);
    if (n < 0) return 0;
    for (struct cmsghdr *c = CMSG_FIRSTHDR(&m); c; c = CMSG_NXTHDR(&m, c))
        if (c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS) memcpy(fd, CMSG_DATA(c), sizeof(int));
    if (n == (ssize_t)len) return 1;
    if (*fd >= 0) { close(*fd); *fd = -1; }
    return 0;
}

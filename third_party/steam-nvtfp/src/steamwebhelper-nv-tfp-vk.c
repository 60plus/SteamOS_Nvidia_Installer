/*
 * steamwebhelper-nv-tfp-vk.c
 *
 * GPU-only variant of steamwebhelper-nv-tfp.c (kjvkjvop-lang + 60plus,
 * ValveSoftware/steam-for-linux#13372).
 *
 * Emulates GLX_EXT_texture_from_pixmap for the main steamwebhelper process on
 * NVIDIA + Xwayland without copying pixels through the CPU:
 *
 *   X pixmap --DRI3 BuffersFromPixmap--> dma-buf --> nvtfp-helper process:
 *            EGL import (NVIDIA compressed modifier) + glBlitFramebuffer on the
 *            GPU into an RGBA8 image whose memory is shared back as an opaque fd
 *   Steam's GLX context: GL_EXT_memory_object_fd import of that memory, then
 *            glCopyImageSubData (GPU->GPU) into the texture Steam bound.
 *
 * XDamage (on a private X connection) skips the copy when nothing changed.
 * The helper waits for Xwayland's pending rendering by polling the dma-buf.
 * If the GPU path cannot be set up for a pixmap, it falls back to the original
 * CPU copy (XShmGetImage) unless NVTFP_NO_CPU=1. NVTFP_STATS=1 prints counters
 * every 5 s on stderr. NVTFP_NO_GPU=1 disables the GPU path.
 *
 * Only active in the main steamwebhelper process (no --type= argument).
 *
 * Based on the CPU shim by kjvkjvop-lang, with the glXDestroyGLXPixmap
 * lifecycle fix by 60plus (ValveSoftware/steam-for-linux#13372). The
 * pass-through hooks, the fake-pixmap table and the CPU fallback come from
 * that code; the XDamage tracking and the GPU path are new.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/ipc.h>
#include <sys/shm.h>
#include <time.h>
#include <unistd.h>
#include <poll.h>
#include <xcb/xcb.h>
#include <xcb/dri3.h>
#include <signal.h>

static void health_write(const char *phase);
static int is_main = 0;
static pid_t original_main_pid = 0;
static int main_process(void) { return is_main && getpid() == original_main_pid; }

static int has_type_arg(void) {
    int fd = open("/proc/self/cmdline", O_RDONLY);
    if (fd < 0) return 1;
    char buf[4096];
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0 || n >= (ssize_t)sizeof(buf) - 1) return 1;
    buf[n] = '\0';
    for (ssize_t i = 0; i < n; ) {
        const char *arg = buf + i;
        if (strncmp(arg, "--type=", 7) == 0) return 1;
        i += strlen(arg) + 1;
    }
    return 0;
}

__attribute__((constructor))
static void init_nv_tfp(void) {
    /* Private test boundary: remove this preload before child execs. */
    const char *saved = getenv("NVTFP_SAVED_PRELOAD");
    if (saved) {
        if (*saved) setenv("LD_PRELOAD", saved, 1);
        else unsetenv("LD_PRELOAD");
        unsetenv("NVTFP_SAVED_PRELOAD");
    }
    if (!program_invocation_short_name || strcmp(program_invocation_short_name, "steamwebhelper") != 0)
        return;
    is_main = !has_type_arg();
    original_main_pid = getpid();
    if (is_main) { fprintf(stderr, "[nvtfp] isolated main pid=%ld\n", (long)original_main_pid); health_write("starting"); }
}

/* ---------------- minimal Xlib / XShm declarations (as in the original) ---------------- */
typedef struct {
    int width, height, xoffset, format;
    char *data;
    int byte_order, bitmap_unit, bitmap_bit_order, bitmap_pad, depth, bytes_per_line, bits_per_pixel;
    unsigned long red_mask, green_mask, blue_mask;
    void *obdata;
    struct {
        void *create_image;
        int (*destroy_image)(void*);
        void *get_pixel, *put_pixel, *sub_image, *add_pixel;
    } f;
} XImage;

typedef struct {
    unsigned long shmseg;
    int shmid;
    char *shmaddr;
    int readOnly;
} XShmSegmentInfo;

typedef unsigned long XID_;
typedef struct { short x, y; unsigned short width, height; } XRect_;

static void *(*orig_dlsym)(void*, const char*) = NULL;
static void *(*real_gpa)(const unsigned char*) = NULL;
static void *(*real_gpa_arb)(const unsigned char*) = NULL;
static const char *(*real_qes)(void*, int) = NULL;
static void (*real_qd)(void*, unsigned long, int, unsigned int*) = NULL;
static void *(*gl_gpa)(const unsigned char*) = NULL;   /* real glXGetProcAddressARB, for our own use */

/* GL */
static void (*p_glTexImage2D)(unsigned, int, int, int, int, int, unsigned, unsigned, const void*) = NULL;
static void (*p_glTexSubImage2D)(unsigned, int, int, int, int, int, unsigned, unsigned, const void*) = NULL;
static void (*p_glPixelStorei)(unsigned, int) = NULL;
static void (*p_glGetTexLevelParameteriv)(unsigned, int, unsigned, int*) = NULL;
static void (*p_glGetIntegerv)(unsigned, int*) = NULL;
static unsigned (*p_glGetError)(void) = NULL;
static void (*p_glGenTextures)(int, unsigned*) = NULL;
static void (*p_glDeleteTextures)(int, const unsigned*) = NULL;
static void (*p_glBindTexture)(unsigned, unsigned) = NULL;
static void (*p_glTexParameteri)(unsigned, unsigned, int) = NULL;
static void (*p_glCreateMemoryObjectsEXT)(int, unsigned*) = NULL;
static void (*p_glDeleteMemoryObjectsEXT)(int, const unsigned*) = NULL;
static void (*p_glMemoryObjectParameterivEXT)(unsigned, unsigned, const int*) = NULL;
static void (*p_glImportMemoryFdEXT)(unsigned, uint64_t, unsigned, int) = NULL;
static void (*p_glTexStorageMem2DEXT)(unsigned, int, unsigned, int, int, unsigned, uint64_t) = NULL;
static void (*p_glCopyImageSubData)(unsigned, unsigned, int, int, int, int, unsigned, unsigned, int, int, int, int, int, int, int) = NULL;
static void *(*p_glFenceSync)(unsigned, unsigned) = NULL;
static unsigned (*p_glClientWaitSync)(void*, unsigned, uint64_t) = NULL;
static void (*p_glDeleteSync)(void*) = NULL;
static void *(*p_glXGetCurrentContext)(void) = NULL;
static void (*p_glGenFramebuffers)(int, unsigned*) = NULL;
static void (*p_glDeleteFramebuffers)(int, const unsigned*) = NULL;
static void (*p_glBindFramebuffer)(unsigned, unsigned) = NULL;
static void (*p_glFramebufferTexture2D)(unsigned, unsigned, unsigned, unsigned, int) = NULL;
static void (*p_glBlitFramebuffer)(int, int, int, int, int, int, int, int, unsigned, unsigned) = NULL;
static unsigned char (*p_glIsEnabled)(unsigned) = NULL;
static void (*p_glEnable)(unsigned) = NULL;
static void (*p_glDisable)(unsigned) = NULL;

/* X11 / Xext / Xdamage / Xfixes / xcb-dri3 */
static int (*p_XGetGeometry)(void*, unsigned long, unsigned long*, int*, int*, unsigned*, unsigned*, unsigned*, unsigned*) = NULL;
static XImage *(*p_XShmCreateImage)(void*, void*, unsigned, int, char*, XShmSegmentInfo*, unsigned, unsigned) = NULL;
static int (*p_XShmAttach)(void*, XShmSegmentInfo*) = NULL;
static int (*p_XShmGetImage)(void*, unsigned long, XImage*, int, int, unsigned long) = NULL;
static void *(*p_DefaultVisual)(void*, int) = NULL;
static int (*p_DefaultScreen)(void*) = NULL;
static int (*p_XSync)(void*, int) = NULL;
static void *(*p_XSetErrorHandler)(void*) = NULL;
static void *(*p_XOpenDisplay)(const char*) = NULL;
static char *(*p_XDisplayString)(void*) = NULL;
static int (*p_XPending)(void*) = NULL;
static int (*p_XNextEvent)(void*, void*) = NULL;
static int (*p_XFree)(void*) = NULL;
static xcb_connection_t *(*p_XGetXCBConnection)(void*) = NULL;
static int (*p_XDamageQueryExtension)(void*, int*, int*) = NULL;
static XID_ (*p_XDamageCreate)(void*, XID_, int) = NULL;
static void (*p_XDamageDestroy)(void*, XID_) = NULL;
static void (*p_XDamageSubtract)(void*, XID_, XID_, XID_) = NULL;
static int (*p_XFixesQueryExtension)(void*, int*, int*) = NULL;
static XID_ (*p_XFixesCreateRegion)(void*, XRect_*, int) = NULL;
static XRect_ *(*p_XFixesFetchRegion)(void*, XID_, int*) = NULL;
static __typeof__(xcb_dri3_buffers_from_pixmap) *p_bfp = NULL;
static __typeof__(xcb_dri3_buffers_from_pixmap_reply) *p_bfp_reply = NULL;
static __typeof__(xcb_dri3_buffers_from_pixmap_reply_fds) *p_bfp_fds = NULL;
static __typeof__(xcb_dri3_buffers_from_pixmap_strides) *p_bfp_strides = NULL;
static __typeof__(xcb_dri3_buffers_from_pixmap_offsets) *p_bfp_offsets = NULL;

static volatile int g_xerr = 0;
static int ignore_xerr(void *dpy, void *ev) { (void)dpy; (void)ev; g_xerr = 1; return 0; }

static int g_stats = -1;
static void vlog(const char *msg) { fprintf(stderr, "[nvtfp] %s\n", msg); }

static void init_orig(void) {
    if (!orig_dlsym) {
        orig_dlsym = dlvsym(RTLD_NEXT, "dlsym", "GLIBC_2.2.5");
        if (!orig_dlsym) orig_dlsym = dlvsym(RTLD_NEXT, "dlsym", "GLIBC_2.34");
    }
}

static void *gl_fn(void *lgl, const char *name) {
    void *p = lgl ? orig_dlsym(lgl, name) : NULL;
    if (!p && gl_gpa) p = gl_gpa((const unsigned char*)name);
    return p;
}

static void init_xshm_and_gl(void) {
    static int done = 0;
    if (done) return;
    init_orig();
    void *lx11 = dlopen("libX11.so.6", RTLD_LAZY | RTLD_NOLOAD);
    if (!lx11) lx11 = dlopen("libX11.so.6", RTLD_LAZY);
    void *lxext = dlopen("libXext.so.6", RTLD_LAZY | RTLD_NOLOAD);
    if (!lxext) lxext = dlopen("libXext.so.6", RTLD_LAZY);
    void *lgl = dlopen("libGL.so.1", RTLD_LAZY | RTLD_NOLOAD);
    if (!lgl) lgl = dlopen("libGL.so.1", RTLD_LAZY);
    void *lx11xcb = dlopen("libX11-xcb.so.1", RTLD_LAZY);
    void *ldri3 = dlopen("libxcb-dri3.so.0", RTLD_LAZY);
    void *ldmg = dlopen("libXdamage.so.1", RTLD_LAZY);
    void *lfix = dlopen("libXfixes.so.3", RTLD_LAZY);
    if (lx11) {
        p_XGetGeometry = orig_dlsym(lx11, "XGetGeometry");
        p_DefaultVisual = orig_dlsym(lx11, "XDefaultVisual");
        p_DefaultScreen = orig_dlsym(lx11, "XDefaultScreen");
        p_XSync = orig_dlsym(lx11, "XSync");
        p_XSetErrorHandler = orig_dlsym(lx11, "XSetErrorHandler");
        p_XOpenDisplay = orig_dlsym(lx11, "XOpenDisplay");
        p_XDisplayString = orig_dlsym(lx11, "XDisplayString");
        p_XPending = orig_dlsym(lx11, "XPending");
        p_XNextEvent = orig_dlsym(lx11, "XNextEvent");
        p_XFree = orig_dlsym(lx11, "XFree");
    }
    if (lxext) {
        p_XShmCreateImage = orig_dlsym(lxext, "XShmCreateImage");
        p_XShmAttach = orig_dlsym(lxext, "XShmAttach");
        p_XShmGetImage = orig_dlsym(lxext, "XShmGetImage");
    }
    if (lx11xcb) p_XGetXCBConnection = orig_dlsym(lx11xcb, "XGetXCBConnection");
    if (ldri3) {
        p_bfp = orig_dlsym(ldri3, "xcb_dri3_buffers_from_pixmap");
        p_bfp_reply = orig_dlsym(ldri3, "xcb_dri3_buffers_from_pixmap_reply");
        p_bfp_fds = orig_dlsym(ldri3, "xcb_dri3_buffers_from_pixmap_reply_fds");
        p_bfp_strides = orig_dlsym(ldri3, "xcb_dri3_buffers_from_pixmap_strides");
        p_bfp_offsets = orig_dlsym(ldri3, "xcb_dri3_buffers_from_pixmap_offsets");
    }
    if (ldmg) {
        p_XDamageQueryExtension = orig_dlsym(ldmg, "XDamageQueryExtension");
        p_XDamageCreate = orig_dlsym(ldmg, "XDamageCreate");
        p_XDamageDestroy = orig_dlsym(ldmg, "XDamageDestroy");
        p_XDamageSubtract = orig_dlsym(ldmg, "XDamageSubtract");
    }
    if (lfix) {
        p_XFixesQueryExtension = orig_dlsym(lfix, "XFixesQueryExtension");
        p_XFixesCreateRegion = orig_dlsym(lfix, "XFixesCreateRegion");
        p_XFixesFetchRegion = orig_dlsym(lfix, "XFixesFetchRegion");
    }
    if (lgl) {
        gl_gpa = orig_dlsym(lgl, "glXGetProcAddressARB");
        p_glXGetCurrentContext = orig_dlsym(lgl, "glXGetCurrentContext");
        p_glTexImage2D = gl_fn(lgl, "glTexImage2D");
        p_glTexSubImage2D = gl_fn(lgl, "glTexSubImage2D");
        p_glPixelStorei = gl_fn(lgl, "glPixelStorei");
        p_glGetTexLevelParameteriv = gl_fn(lgl, "glGetTexLevelParameteriv");
        p_glGetIntegerv = gl_fn(lgl, "glGetIntegerv");
        p_glGetError = gl_fn(lgl, "glGetError");
        p_glGenTextures = gl_fn(lgl, "glGenTextures");
        p_glDeleteTextures = gl_fn(lgl, "glDeleteTextures");
        p_glBindTexture = gl_fn(lgl, "glBindTexture");
        p_glTexParameteri = gl_fn(lgl, "glTexParameteri");
        p_glCreateMemoryObjectsEXT = gl_fn(lgl, "glCreateMemoryObjectsEXT");
        p_glDeleteMemoryObjectsEXT = gl_fn(lgl, "glDeleteMemoryObjectsEXT");
        p_glMemoryObjectParameterivEXT = gl_fn(lgl, "glMemoryObjectParameterivEXT");
        p_glImportMemoryFdEXT = gl_fn(lgl, "glImportMemoryFdEXT");
        p_glTexStorageMem2DEXT = gl_fn(lgl, "glTexStorageMem2DEXT");
        p_glCopyImageSubData = gl_fn(lgl, "glCopyImageSubData");
        p_glFenceSync = gl_fn(lgl, "glFenceSync");
        p_glClientWaitSync = gl_fn(lgl, "glClientWaitSync");
        p_glDeleteSync = gl_fn(lgl, "glDeleteSync");
        p_glGenFramebuffers = gl_fn(lgl, "glGenFramebuffers");
        p_glDeleteFramebuffers = gl_fn(lgl, "glDeleteFramebuffers");
        p_glBindFramebuffer = gl_fn(lgl, "glBindFramebuffer");
        p_glFramebufferTexture2D = gl_fn(lgl, "glFramebufferTexture2D");
        p_glBlitFramebuffer = gl_fn(lgl, "glBlitFramebuffer");
        p_glIsEnabled = gl_fn(lgl, "glIsEnabled");
        p_glEnable = gl_fn(lgl, "glEnable");
        p_glDisable = gl_fn(lgl, "glDisable");
    }
    done = 1;
}

/* ---------------- state ---------------- */
typedef struct {
    unsigned w, h, d;
    void *dpy;
    XImage *img;
    XShmSegmentInfo shminfo;
    int shm_attached;
} ShmCache;

typedef struct {
    unsigned long gp;
    unsigned long pm;
    unsigned w, h, d;
    void *dpy;
    int in_use;
    XID_ damage;            /* 0 = no damage tracking */
    int uploaded, last_tex; /* texture already holds this pixmap */
    /* GPU path */
    int gpu_state;          /* 0 untried, 1 ready, -1 failed */
    unsigned gl_mem, gl_tex;  /* shared image imported in Steam's GLX context */
    void *gl_sync;
} FakeGlxPm;

#define MAX_SHM 16
#define MAX_PM 256
#define TEX_SLOTS 1024
static ShmCache g_shm[MAX_SHM];
static FakeGlxPm g_pms[MAX_PM];
static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static unsigned long g_next_gp = 0x5f000001UL;
static struct { int tex; unsigned long gp; } g_tex_owner[TEX_SLOTS];

/* private X connection for XDamage and DRI3 */
static void *g_ddpy = NULL;
static int g_damage_ok = -1;
static XID_ g_region = 0;

static unsigned long st_bind, st_skip, st_gpu, st_cpu, st_fail;
static time_t st_last;

static unsigned long total_gpu, total_cpu, total_fail;
static void health_write(const char *phase) {
    const char *dir = getenv("NVTFP_HEALTH_DIR");
    if (!main_process() || !dir || dir[0] != '/' || strlen(dir) > 3500) return;
    struct stat st;
    if (lstat(dir, &st) || !S_ISDIR(st.st_mode) || st.st_uid != getuid() || (st.st_mode & 0077)) return;
    char path[4096], tmp[4096], data[512];
    snprintf(path, sizeof(path), "%s/%ld.json", dir, (long)getpid());
    snprintf(tmp, sizeof(tmp), "%s/.%ld.tmp", dir, (long)getpid());
    int n = snprintf(data, sizeof(data), "{\"pid\":%ld,\"phase\":\"%s\",\"gpu\":%lu,\"cpu\":%lu,\"gpu_fail\":%lu,\"updated\":%ld}\n",
                     (long)getpid(), phase, total_gpu, total_cpu, total_fail, (long)time(NULL));
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return;
    ssize_t done = write(fd, data, (size_t)n);
    close(fd);
    if (done == n) rename(tmp, path); else unlink(tmp);
}


static void *guard_begin(void) {
    g_xerr = 0;
    return p_XSetErrorHandler ? p_XSetErrorHandler(ignore_xerr) : NULL;
}
static int guard_end(void *prev) {
    if (p_XSync && g_ddpy) p_XSync(g_ddpy, 0);
    if (p_XSetErrorHandler) p_XSetErrorHandler(prev);
    return g_xerr;
}

static int damage_init(void *dpy) {
    if (g_damage_ok != -1) return g_damage_ok;
    g_damage_ok = 0;
    if (getenv("NVTFP_NO_DAMAGE")) return 0;
    if (!p_XOpenDisplay || !p_XDamageQueryExtension || !p_XDamageCreate || !p_XDamageDestroy ||
        !p_XDamageSubtract || !p_XFixesQueryExtension || !p_XFixesCreateRegion ||
        !p_XFixesFetchRegion || !p_XPending || !p_XNextEvent || !p_XFree || !p_glGetIntegerv)
        return 0;
    const char *name = p_XDisplayString ? p_XDisplayString(dpy) : NULL;
    g_ddpy = p_XOpenDisplay(name);
    if (!g_ddpy) return 0;
    int ev = 0, er = 0;
    if (!p_XFixesQueryExtension(g_ddpy, &ev, &er)) return 0;
    if (!p_XDamageQueryExtension(g_ddpy, &ev, &er)) return 0;
    g_region = p_XFixesCreateRegion(g_ddpy, NULL, 0);
    if (!g_region) return 0;
    g_damage_ok = 1;
    return 1;
}

static void damage_drain(void) {
    char ev[256];
    while (p_XPending(g_ddpy) > 0) p_XNextEvent(g_ddpy, ev);
}

static void stats_tick(void) {
    if (g_stats == -1) g_stats = getenv("NVTFP_STATS") ? 1 : 0;
    if (!g_stats) return;
    time_t now = time(NULL);
    if (!st_last) st_last = now;
    if (now - st_last >= 5) {
        double secs = (double)(now - st_last);
        fprintf(stderr, "[nvtfp] binds/s=%.0f skip=%lu gpu=%lu cpu=%lu gpu_fail=%lu damage=%d\n",
                st_bind / secs, st_skip, st_gpu, st_cpu, st_fail, g_damage_ok);
        total_gpu += st_gpu; total_cpu += st_cpu; total_fail += st_fail;
        health_write(total_fail ? "gpu-error" : (total_gpu ? "copying" : "waiting"));
        st_bind = st_skip = st_gpu = st_cpu = st_fail = 0;
        st_last = now;
    }
}

/* ---------------- GPU path (via nvtfp-helper) ----------------
 * NVIDIA's GLX and EGL cannot both be current in one process, and Vulkan
 * cannot import Xwayland's compressed pixmaps. A separate helper process
 * (nvtfp-helper, next to this library) imports the pixmap's dma-buf with EGL
 * and blits it on the GPU into an RGBA8 image whose memory it shares with us
 * through an opaque fd. Here we only import that memory into Steam's GLX
 * context and do a GPU->GPU glCopyImageSubData into the bound texture. */
#include <spawn.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include "nvtfp-proto.h"
extern char **environ;

static int h_sock = -1, h_state = -1;   /* -1 not started, 0 dead, 1 running */
static pid_t h_pid = -1;

static void helper_kill(void) {
    if (h_sock >= 0) close(h_sock);
    h_sock = -1; h_state = 0;
    if (h_pid > 0) { kill(h_pid, SIGTERM); waitpid(h_pid, NULL, WNOHANG); }
    vlog("helper stopped: GPU path disabled");
}

static int helper_recv(NvtfpRep *r, int *fd) {
    struct pollfd pfd = { .fd = h_sock, .events = POLLIN };
    if (poll(&pfd, 1, 2000) <= 0) { vlog("helper timeout"); return 0; }
    char cbuf[CMSG_SPACE(sizeof(int))];
    struct iovec iov = { r, sizeof(*r) };
    struct msghdr m = { .msg_iov = &iov, .msg_iovlen = 1, .msg_control = cbuf, .msg_controllen = sizeof(cbuf) };
    if (recvmsg(h_sock, &m, MSG_CMSG_CLOEXEC) != (ssize_t)sizeof(*r)) return 0;
    if (fd) *fd = -1;
    for (struct cmsghdr *c = CMSG_FIRSTHDR(&m); c; c = CMSG_NXTHDR(&m, c))
        if (c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS) {
            int f; memcpy(&f, CMSG_DATA(c), sizeof(int));
            if (fd) *fd = f; else close(f);
        }
    return 1;
}

static int helper_start(void) {
    if (h_state != -1) return h_state;
    h_state = 0;
    if (getenv("NVTFP_NO_GPU")) return 0;
    char path[4096];
    const char *env = getenv("NVTFP_HELPER");
    if (env) snprintf(path, sizeof(path), "%s", env);
    else {
        Dl_info di;
        if (!dladdr((void*)helper_start, &di) || !di.dli_fname) return 0;
        snprintf(path, sizeof(path), "%s", di.dli_fname);
        char *slash = strrchr(path, '/');
        if (!slash) return 0;
        snprintf(slash + 1, sizeof(path) - (size_t)(slash + 1 - path), "nvtfp-helper");
    }
    int sv[2];
    if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, sv) != 0) return 0;
    /* environment without LD_PRELOAD */
    int ne = 0; while (environ[ne]) ne++;
    char **envp = calloc((size_t)ne + 1, sizeof(char*)); int k = 0;
    for (int i = 0; i < ne; i++) if (strncmp(environ[i], "LD_PRELOAD=", 11) != 0) envp[k++] = environ[i];
    posix_spawn_file_actions_t fa;
    posix_spawn_file_actions_init(&fa);
    posix_spawn_file_actions_adddup2(&fa, sv[1], NVTFP_SOCK_FD);
    char *argv[] = { "nvtfp-helper", NULL };
    int rc = posix_spawn(&h_pid, path, &fa, NULL, argv, envp);
    posix_spawn_file_actions_destroy(&fa);
    free(envp);
    close(sv[1]);
    if (rc != 0) { close(sv[0]); vlog("cannot start nvtfp-helper"); return 0; }
    h_sock = sv[0]; h_state = 1;
    NvtfpRep hello;
    if (!helper_recv(&hello, NULL) || !hello.ok) { helper_kill(); return 0; }
    if (getenv("NVTFP_STATS")) vlog("GPU helper ready");
    health_write("helper-ready");
    return 1;
}

/* send a request (optionally with an fd) and wait for the reply */
static int helper_call(const NvtfpReq *q, int fd_send, NvtfpRep *r, int *fd_recv) {
    if (h_state != 1) { if (fd_send >= 0) close(fd_send); return 0; }
    char cbuf[CMSG_SPACE(sizeof(int))];
    struct iovec iov = { (void*)q, sizeof(*q) };
    struct msghdr m = { .msg_iov = &iov, .msg_iovlen = 1 };
    if (fd_send >= 0) {
        memset(cbuf, 0, sizeof(cbuf));
        m.msg_control = cbuf; m.msg_controllen = sizeof(cbuf);
        struct cmsghdr *c = CMSG_FIRSTHDR(&m);
        c->cmsg_level = SOL_SOCKET; c->cmsg_type = SCM_RIGHTS; c->cmsg_len = CMSG_LEN(sizeof(int));
        memcpy(CMSG_DATA(c), &fd_send, sizeof(int));
    }
    ssize_t n = sendmsg(h_sock, &m, MSG_NOSIGNAL);
    if (fd_send >= 0) close(fd_send);
    if (n != (ssize_t)sizeof(*q) || !helper_recv(r, fd_recv)) { helper_kill(); return 0; }
    return 1;
}

static void gpu_free(FakeGlxPm *s) {
    if (s->gpu_state == 1 && h_state == 1) {
        NvtfpReq q = { .op = NVTFP_OP_FREE, .id = (uint32_t)s->gp };
        NvtfpRep r;
        helper_call(&q, -1, &r, NULL);
    }
    int have_ctx = p_glXGetCurrentContext && p_glXGetCurrentContext();
    if (s->gl_sync && have_ctx && p_glDeleteSync) p_glDeleteSync(s->gl_sync);
    if (s->gl_tex && have_ctx && p_glDeleteTextures) p_glDeleteTextures(1, &s->gl_tex);
    if (s->gl_mem && have_ctx && p_glDeleteMemoryObjectsEXT) p_glDeleteMemoryObjectsEXT(1, &s->gl_mem);
    s->gl_sync = NULL; s->gl_tex = s->gl_mem = 0;
}

static int gpu_setup(FakeGlxPm *s) {
    if (!g_ddpy || !p_XGetXCBConnection || !p_bfp || !p_bfp_reply || !p_bfp_fds ||
        !p_bfp_strides || !p_bfp_offsets || !p_glCreateMemoryObjectsEXT || !p_glImportMemoryFdEXT ||
        !p_glTexStorageMem2DEXT || !p_glCopyImageSubData || !p_glMemoryObjectParameterivEXT ||
        !p_glGenTextures || !p_glBindTexture || !p_glTexParameteri || !p_glFenceSync ||
        !p_glClientWaitSync || !p_glDeleteSync || !p_glGetError)
        return 0;
    if (!helper_start()) return 0;

    xcb_connection_t *xc = p_XGetXCBConnection(g_ddpy);
    xcb_dri3_buffers_from_pixmap_reply_t *rp = p_bfp_reply(xc, p_bfp(xc, (xcb_pixmap_t)s->pm), NULL);
    if (!rp) { vlog("DRI3: BuffersFromPixmap failed"); return 0; }
    int *fds = p_bfp_fds(xc, rp);
    if (rp->nfd != 1 || rp->bpp != 32 || rp->width != s->w || rp->height != s->h) {
        for (int i = 0; i < rp->nfd; i++) close(fds[i]);
        free(rp);
        return 0;
    }
    NvtfpReq q = { .op = NVTFP_OP_SETUP, .id = (uint32_t)s->gp, .w = s->w, .h = s->h, .depth = s->d,
                   .stride = p_bfp_strides(rp)[0], .offset = p_bfp_offsets(rp)[0], .modifier = rp->modifier };
    int dmabuf = fds[0];
    free(rp);
    NvtfpRep r; int memfd = -1;
    if (!helper_call(&q, dmabuf, &r, &memfd)) return 0;
    if (!r.ok || memfd < 0) { if (memfd >= 0) close(memfd); return 0; }

    /* Import the shared memory into Steam's GLX context; restore its binding. */
    while (p_glGetError() != 0) { }
    int saved = 0;
    p_glGetIntegerv(0x8069 /* GL_TEXTURE_BINDING_2D */, &saved);
    p_glCreateMemoryObjectsEXT(1, &s->gl_mem);
    int dedicated = 1;
    p_glMemoryObjectParameterivEXT(s->gl_mem, 0x9581 /* GL_DEDICATED_MEMORY_OBJECT_EXT */, &dedicated);
    p_glImportMemoryFdEXT(s->gl_mem, r.size, 0x9586 /* GL_HANDLE_TYPE_OPAQUE_FD_EXT */, memfd);
    p_glGenTextures(1, &s->gl_tex);
    p_glBindTexture(0x0DE1, s->gl_tex);
    p_glTexParameteri(0x0DE1, 0x9580 /* GL_TEXTURE_TILING_EXT */, 0x9584 /* GL_OPTIMAL_TILING_EXT */);
    p_glTexStorageMem2DEXT(0x0DE1, 1, 0x8058 /* GL_RGBA8 */, s->w, s->h, s->gl_mem, 0);
    p_glBindTexture(0x0DE1, (unsigned)saved);
    if (p_glGetError() != 0) { vlog("GLX: memory import failed"); s->gpu_state = 1; gpu_free(s); s->gpu_state = 0; return 0; }
    return 1;
}

/* GPU blit between two textures through temporary framebuffers, for targets
 * glCopyImageSubData refuses (e.g. textures that are not mipmap-complete).
 * Saves and restores every bit of Steam's state the blit depends on. */
static int blit_into(unsigned src, unsigned dst, unsigned w, unsigned h) {
    if (!p_glGenFramebuffers || !p_glBindFramebuffer || !p_glFramebufferTexture2D ||
        !p_glBlitFramebuffer || !p_glDeleteFramebuffers || !p_glIsEnabled || !p_glEnable || !p_glDisable)
        return 0;
    int rfb = 0, dfb = 0;
    p_glGetIntegerv(0x8CAA /* READ_FRAMEBUFFER_BINDING */, &rfb);
    p_glGetIntegerv(0x8CA6 /* DRAW_FRAMEBUFFER_BINDING */, &dfb);
    unsigned char scissor = p_glIsEnabled(0x0C11), srgb = p_glIsEnabled(0x8DB9);
    if (scissor) p_glDisable(0x0C11);
    if (srgb) p_glDisable(0x8DB9);
    unsigned fb[2] = { 0, 0 };
    p_glGenFramebuffers(2, fb);
    p_glBindFramebuffer(0x8CA8, fb[0]);
    p_glFramebufferTexture2D(0x8CA8, 0x8CE0, 0x0DE1, src, 0);
    p_glBindFramebuffer(0x8CA9, fb[1]);
    p_glFramebufferTexture2D(0x8CA9, 0x8CE0, 0x0DE1, dst, 0);
    p_glBlitFramebuffer(0, 0, w, h, 0, 0, w, h, 0x4000 /* COLOR */, 0x2600 /* NEAREST */);
    p_glBindFramebuffer(0x8CA8, (unsigned)rfb);
    p_glBindFramebuffer(0x8CA9, (unsigned)dfb);
    p_glDeleteFramebuffers(2, fb);
    if (scissor) p_glEnable(0x0C11);
    if (srgb) p_glEnable(0x8DB9);
    int ok = p_glGetError() == 0;
    if (!ok) vlog("GLX: blit into Steam texture failed");
    return ok;
}

/* Copy the pixmap into Steam's currently bound texture, all on the GPU. */
static int gpu_copy(FakeGlxPm *s, int steam_tex, int size_ok) {
    /* Steam's GL must be done reading the shared image from the previous copy. */
    if (s->gl_sync) {
        p_glClientWaitSync(s->gl_sync, 0x1 /* GL_SYNC_FLUSH_COMMANDS_BIT */, 100000000ULL);
        p_glDeleteSync(s->gl_sync);
        s->gl_sync = NULL;
    }
    NvtfpReq q = { .op = NVTFP_OP_COPY, .id = (uint32_t)s->gp };
    NvtfpRep r;
    if (!helper_call(&q, -1, &r, NULL) || !r.ok) return 0;   /* helper: pixmap -> shared image, finished */
    int ifmt = 0;
    if (size_ok && p_glGetTexLevelParameteriv)
        p_glGetTexLevelParameteriv(0x0DE1, 0, 0x1003 /* GL_TEXTURE_INTERNAL_FORMAT */, &ifmt);
    if (!size_ok || ifmt != 0x8058)
        p_glTexImage2D(0x0DE1, 0, 0x8058, s->w, s->h, 0, 0x80E1, 0x1401, NULL);
    while (p_glGetError() != 0) { }
    p_glCopyImageSubData(s->gl_tex, 0x0DE1, 0, 0, 0, 0,
                         (unsigned)steam_tex, 0x0DE1, 0, 0, 0, 0, s->w, s->h, 1);
    if (p_glGetError() != 0 && !blit_into(s->gl_tex, (unsigned)steam_tex, s->w, s->h)) return 0;
    s->gl_sync = p_glFenceSync(0x9117 /* GL_SYNC_GPU_COMMANDS_COMPLETE */, 0);
    return 1;
}

/* ---------------- CPU fallback (original code path) ---------------- */
static ShmCache *get_shm_for(void *dpy, unsigned w, unsigned h, unsigned d) {
    for (int i = 0; i < MAX_SHM; i++) {
        if (g_shm[i].shm_attached && g_shm[i].dpy == dpy && g_shm[i].w == w && g_shm[i].h == h && g_shm[i].d == d)
            return &g_shm[i];
    }
    for (int i = 0; i < MAX_SHM; i++) {
        if (!g_shm[i].shm_attached) {
            ShmCache *c = &g_shm[i];
            memset(c, 0, sizeof(*c));
            c->shminfo.shmid = -1;
            int scr = p_DefaultScreen ? p_DefaultScreen(dpy) : 0;
            void *vis = p_DefaultVisual ? p_DefaultVisual(dpy, scr) : NULL;
            c->img = p_XShmCreateImage(dpy, vis, d, 2, NULL, &c->shminfo, w, h);
            if (!c->img) return NULL;
            size_t sz = (size_t)c->img->bytes_per_line * c->img->height;
            c->shminfo.shmid = shmget(IPC_PRIVATE, sz, IPC_CREAT | 0600);
            if (c->shminfo.shmid < 0) return NULL;
            c->shminfo.shmaddr = c->img->data = shmat(c->shminfo.shmid, NULL, 0);
            c->shminfo.readOnly = 0;
            shmctl(c->shminfo.shmid, IPC_RMID, NULL);
            if (c->shminfo.shmaddr == (char*)-1) return NULL;
            c->shm_attached = p_XShmAttach(dpy, &c->shminfo);
            if (p_XSync) p_XSync(dpy, 0);
            if (!c->shm_attached) return NULL;
            c->dpy = dpy; c->w = w; c->h = h; c->d = d;
            return c;
        }
    }
    return NULL;
}

static int cpu_copy(FakeGlxPm *s, void *dpy, int size_ok) {
    if (!p_XShmCreateImage || !p_XShmGetImage || !p_glTexImage2D || !p_glTexSubImage2D) return 0;
    ShmCache *c = get_shm_for(dpy, s->w, s->h, s->d);
    if (!c) return 0;
    void *prev = p_XSetErrorHandler ? p_XSetErrorHandler(ignore_xerr) : NULL;
    int ok = p_XShmGetImage(dpy, s->pm, c->img, 0, 0, 0xFFFFFFFFUL);
    if (p_XSetErrorHandler) p_XSetErrorHandler(prev);
    if (!ok) return 0;
    if (p_glPixelStorei) p_glPixelStorei(0x0CF2, 0);
    if (size_ok) p_glTexSubImage2D(0x0DE1, 0, 0, 0, s->w, s->h, 0x80E1, 0x1401, c->img->data);
    else p_glTexImage2D(0x0DE1, 0, 0x8058, s->w, s->h, 0, 0x80E1, 0x1401, c->img->data);
    return 1;
}

/* ---------------- GLX entry points ---------------- */
const char *glXQueryExtensionsString(void *dpy, int screen) {
    if (!real_qes) { init_orig(); real_qes = orig_dlsym(RTLD_NEXT, "glXQueryExtensionsString"); }
    const char *orig = real_qes ? real_qes(dpy, screen) : "";
    if (!main_process()) return orig;
    if (strstr(orig, "GLX_EXT_texture_from_pixmap")) return orig;
    static char patched[8192];
    snprintf(patched, sizeof(patched), "%s GLX_EXT_texture_from_pixmap", orig);
    return patched;
}

unsigned long my_glXCreatePixmap(void *dpy, void *cfg, unsigned long pm, const int *attr) {
    (void)cfg; (void)attr;
    init_xshm_and_gl();
    if (!pm || !p_XGetGeometry) return 0;
    unsigned long r=0; int x=0,y=0; unsigned w=0,h=0,bw=0,dep=0;
    void *prev = p_XSetErrorHandler ? p_XSetErrorHandler(ignore_xerr) : NULL;
    int ok = p_XGetGeometry(dpy, pm, &r, &x, &y, &w, &h, &bw, &dep);
    if (p_XSync) p_XSync(dpy, 0);
    if (p_XSetErrorHandler) p_XSetErrorHandler(prev);
    if (!ok || w == 0 || h == 0) return 0;
    pthread_mutex_lock(&g_lock);
    int idx = -1;
    for (int i = 0; i < MAX_PM; i++) if (!g_pms[i].in_use) { idx = i; break; }
    if (idx < 0) { pthread_mutex_unlock(&g_lock); return 0; }
    FakeGlxPm *s = &g_pms[idx];
    memset(s, 0, sizeof(*s));
    s->in_use = 1;
    s->gp = g_next_gp++;
    s->pm = pm; s->w = w; s->h = h; s->d = dep; s->dpy = dpy;
    if (damage_init(dpy)) {
        void *prevh = guard_begin();
        XID_ dmg = p_XDamageCreate(g_ddpy, pm, 3 /* XDamageReportNonEmpty */);
        if (guard_end(prevh) || !dmg) dmg = 0;
        s->damage = dmg;
    }
    unsigned long gp = s->gp;
    pthread_mutex_unlock(&g_lock);
    return gp;
}

/* Lifecycle fix (60plus, steam-for-linux#13372): Steam also frees pixmaps
 * through glXDestroyGLXPixmap. Free only our own fake handles and forward
 * every other handle to the real implementation. */
static void (*real_destroy_modern)(void *, unsigned long);
static void (*real_destroy_legacy)(void *, unsigned long);

static int free_fake(void *dpy, unsigned long gp) {
    int found = 0;
    pthread_mutex_lock(&g_lock);
    for (int i = 0; i < MAX_PM; i++) {
        if (g_pms[i].in_use && g_pms[i].gp == gp && g_pms[i].dpy == dpy) {
            FakeGlxPm *s = &g_pms[i];
            s->in_use = 0;
            gpu_free(s);
            if (s->damage && g_ddpy) {
                void *prevh = guard_begin();
                p_XDamageDestroy(g_ddpy, s->damage);
                guard_end(prevh);
                s->damage = 0;
            }
            found = 1;
            break;
        }
    }
    pthread_mutex_unlock(&g_lock);
    return found;
}

void my_glXDestroyPixmap(void *dpy, unsigned long gp) {
    if (free_fake(dpy, gp)) return;
    if (!real_destroy_modern) { init_orig(); real_destroy_modern = orig_dlsym(RTLD_NEXT, "glXDestroyPixmap"); }
    if (real_destroy_modern) real_destroy_modern(dpy, gp);
}

void my_glXDestroyGLXPixmap(void *dpy, unsigned long gp) {
    if (free_fake(dpy, gp)) return;
    if (!real_destroy_legacy) { init_orig(); real_destroy_legacy = orig_dlsym(RTLD_NEXT, "glXDestroyGLXPixmap"); }
    if (real_destroy_legacy) real_destroy_legacy(dpy, gp);
}

void my_glXReleaseTexImageEXT(void *dpy, unsigned long gp, int buf) {
    (void)dpy; (void)gp; (void)buf;
}

void my_glXQueryDrawable(void *dpy, unsigned long draw, int attr, unsigned int *val) {
    pthread_mutex_lock(&g_lock);
    FakeGlxPm *s = NULL;
    for (int i = 0; i < MAX_PM; i++) if (g_pms[i].in_use && g_pms[i].gp == draw) { s = &g_pms[i]; break; }
    unsigned w = s ? s->w : 0, h = s ? s->h : 0;
    pthread_mutex_unlock(&g_lock);
    if (s) {
        if (val) {
            if (attr == 0x20D4) *val = 0;
            else if (attr == 0x801D) *val = w;
            else if (attr == 0x801E) *val = h;
            else if (attr == 0x20D5) *val = 0x20DA;
            else if (attr == 0x20D6) *val = 0x20DC;
            else *val = 0;
        }
        return;
    }
    if (!real_qd) { init_orig(); real_qd = orig_dlsym(RTLD_NEXT, "glXQueryDrawable"); }
    if (real_qd) real_qd(dpy, draw, attr, val);
}

void my_glXBindTexImageEXT(void *dpy, unsigned long gp, int buf, const int *attr) {
    (void)buf; (void)attr;
    init_xshm_and_gl();
    pthread_mutex_lock(&g_lock);
    FakeGlxPm *s = NULL;
    for (int i = 0; i < MAX_PM; i++) if (g_pms[i].in_use && g_pms[i].gp == gp) { s = &g_pms[i]; break; }
    if (!s || !s->pm || !s->w || !s->h) { pthread_mutex_unlock(&g_lock); return; }
    st_bind++;

    int cur_w = 0, cur_h = 0, tex = 0;
    if (p_glGetTexLevelParameteriv) {
        p_glGetTexLevelParameteriv(0x0DE1, 0, 0x1000, &cur_w);
        p_glGetTexLevelParameteriv(0x0DE1, 0, 0x1001, &cur_h);
    }
    if (p_glGetIntegerv) p_glGetIntegerv(0x8069 /* GL_TEXTURE_BINDING_2D */, &tex);
    int size_ok = ((unsigned)cur_w == s->w && (unsigned)cur_h == s->h);
    int slot = (tex >= 0 ? tex : -tex) % TEX_SLOTS;
    int tex_ok = tex != 0 && s->uploaded && s->last_tex == tex &&
                 g_tex_owner[slot].tex == tex && g_tex_owner[slot].gp == gp;

    /* Did anything change since the last bind? (also clears the damage) */
    int changed = 1;
    if (s->damage && g_ddpy) {
        damage_drain();
        void *prevh = guard_begin();
        p_XDamageSubtract(g_ddpy, s->damage, 0, g_region);
        int nr = 0;
        XRect_ *rects = p_XFixesFetchRegion(g_ddpy, g_region, &nr);
        int err = guard_end(prevh);
        if (rects) p_XFree(rects);
        if (!err) changed = nr > 0;
    }
    if (size_ok && tex_ok && !changed) {
        st_skip++;
        stats_tick();
        pthread_mutex_unlock(&g_lock);
        return;
    }

    int done = 0;
    if (tex != 0) {
        if (s->gpu_state == 0) {
            s->gpu_state = gpu_setup(s) ? 1 : -1;
            if (s->gpu_state < 0) st_fail++;
        }
        if (s->gpu_state == 1) {
            done = gpu_copy(s, tex, size_ok);
            if (done) st_gpu++;
            else st_fail++;
        }
    }
    if (!done && !getenv("NVTFP_NO_CPU")) {
        done = cpu_copy(s, dpy, size_ok);
        if (done) st_cpu++;
    }
    if (done) {
        s->uploaded = 1; s->last_tex = tex;
        g_tex_owner[slot].tex = tex; g_tex_owner[slot].gp = gp;
    } else {
        s->uploaded = 0;
    }
    stats_tick();
    pthread_mutex_unlock(&g_lock);
}

static void *hook_sym(const char *name, void *orig_ptr) {
    if (!main_process() || !name) return orig_ptr;
    if (strcmp(name, "glXCreatePixmap") == 0) return my_glXCreatePixmap;
    if (strcmp(name, "glXDestroyPixmap") == 0) { if (orig_ptr) real_destroy_modern = orig_ptr; return my_glXDestroyPixmap; }
    if (strcmp(name, "glXDestroyGLXPixmap") == 0) { if (orig_ptr) real_destroy_legacy = orig_ptr; return my_glXDestroyGLXPixmap; }
    if (strcmp(name, "glXBindTexImageEXT") == 0) return my_glXBindTexImageEXT;
    if (strcmp(name, "glXReleaseTexImageEXT") == 0) return my_glXReleaseTexImageEXT;
    if (strcmp(name, "glXQueryExtensionsString") == 0) { if (orig_ptr) real_qes = orig_ptr; return glXQueryExtensionsString; }
    if (strcmp(name, "glXQueryDrawable") == 0) { if (orig_ptr) real_qd = orig_ptr; return my_glXQueryDrawable; }
    return orig_ptr;
}

void *glXGetProcAddressARB(const unsigned char *name) {
    if (!real_gpa_arb) { init_orig(); real_gpa_arb = orig_dlsym(RTLD_NEXT, "glXGetProcAddressARB"); }
    void *p = real_gpa_arb ? real_gpa_arb(name) : NULL;
    return hook_sym((const char*)name, p);
}

void *glXGetProcAddress(const unsigned char *name) {
    if (!real_gpa) { init_orig(); real_gpa = orig_dlsym(RTLD_NEXT, "glXGetProcAddress"); }
    void *p = real_gpa ? real_gpa(name) : NULL;
    return hook_sym((const char*)name, p);
}

void *dlsym(void *handle, const char *symbol) {
    init_orig();
    void *p = orig_dlsym(handle, symbol);
    if (main_process() && symbol && p) {
        if (strcmp(symbol, "glXGetProcAddressARB") == 0) { real_gpa_arb = p; return glXGetProcAddressARB; }
        if (strcmp(symbol, "glXGetProcAddress") == 0) { real_gpa = p; return glXGetProcAddress; }
        return hook_sym(symbol, p);
    }
    return p;
}

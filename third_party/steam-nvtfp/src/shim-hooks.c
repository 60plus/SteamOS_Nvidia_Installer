/*
 * steamwebhelper-nv-tfp-vk.so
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
 * If the GPU path does not work for a pixmap, it falls back to the original
 * CPU copy (XShmGetImage) unless NVTFP_NO_CPU=1. See README.md for the
 * environment variables and shim.h for the other source files.
 *
 * Only active in the main steamwebhelper process (no --type= argument).
 *
 * Based on the CPU shim by kjvkjvop-lang, with the glXDestroyGLXPixmap
 * lifecycle fix by 60plus (ValveSoftware/steam-for-linux#13372). The
 * pass-through hooks, the fake-pixmap table and the CPU fallback come from
 * that code; the XDamage tracking and the GPU path are new.
 */
#include "shim.h"
#include <dlfcn.h>
#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#define EXPORT __attribute__((visibility("default")))

/* ---------------- activation ---------------- */
int is_main;    /* not static: read by the dlsym entry stub written in assembly */
pid_t original_main_pid; /* Also checked by the dlsym stub after a fork. */
static int main_process(void) { return is_main && getpid() == original_main_pid; }
static void health_write(const char *phase);

static int has_type_arg(void) {
    FILE *f = fopen("/proc/self/cmdline", "re");
    if (!f) return 1;
    char *arg = NULL;
    size_t cap = 0;
    int found = 0;
    while (!found && getdelim(&arg, &cap, '\0', f) > 0)
        found = strncmp(arg, "--type=", 7) == 0;
    found = found || ferror(f);
    free(arg);
    fclose(f);
    return found;
}

/* Remove this library from LD_PRELOAD, so that processes started from here
 * (the game and everything it launches) no longer load it. */
static void scrub_ld_preload(void) {
    Dl_info di;
    if (!dladdr((void *)scrub_ld_preload, &di) || !di.dli_fname) return;
    const char *self = strrchr(di.dli_fname, '/');
    self = self ? self + 1 : di.dli_fname;
    const char *lp = getenv("LD_PRELOAD");
    if (!lp || !strstr(lp, self)) return;
    char *in = strdup(lp), *out = calloc(strlen(lp) + 1, 1);
    if (!in || !out) { free(in); free(out); return; }
    char *save = NULL;
    for (char *tok = strtok_r(in, ": ", &save); tok; tok = strtok_r(NULL, ": ", &save)) {
        const char *base = strrchr(tok, '/');
        base = base ? base + 1 : tok;
        if (strcmp(base, self) == 0) continue;
        if (*out) strcat(out, ":");
        strcat(out, tok);
    }
    if (*out) setenv("LD_PRELOAD", out, 1);
    else unsetenv("LD_PRELOAD");
    free(in);
    free(out);
}

__attribute__((constructor))
static void init_nv_tfp(void) {
    /* The managed launcher injects only this browser, not its later execs. */
    const char *saved = getenv("NVTFP_SAVED_PRELOAD");
    if (saved) {
        if (*saved) setenv("LD_PRELOAD", saved, 1);
        else unsetenv("LD_PRELOAD");
        unsetenv("NVTFP_SAVED_PRELOAD");
    }
    if (program_invocation_short_name && strcmp(program_invocation_short_name, "steamwebhelper") == 0) {
        is_main = !has_type_arg();
        original_main_pid = getpid();
        if (is_main) {
            logmsg("isolated main pid=%ld", (long)original_main_pid);
            health_write("starting");
        }
        return;
    }
    /* Steam sets SteamAppId/SteamGameId for games and their launch chain
     * (reaper, Proton, the runtime container). Nothing there needs this
     * library: drop it so the game itself starts without it. */
    if (env_set("SteamAppId") || env_set("SteamGameId"))
        scrub_ld_preload();
}

/* ---------------- the real GLX functions ---------------- */
static struct {
    const char *(*QueryExtensionsString)(Display *, int);
    GLXPixmap (*CreatePixmap)(Display *, GLXFBConfig, Pixmap, const int *);
    void (*DestroyPixmap)(Display *, GLXPixmap);
    void (*DestroyGLXPixmap)(Display *, GLXPixmap);
    void (*DestroyContext)(Display *, GLXContext);
    __typeof__(glXSwapBuffers) *SwapBuffers;
    __typeof__(glXMakeCurrent) *MakeCurrent;
    __typeof__(glXMakeContextCurrent) *MakeContextCurrent;
    void (*QueryDrawable)(Display *, GLXDrawable, int, unsigned int *);
    void (*BindTexImageEXT)(Display *, GLXDrawable, int, const int *);
    void (*ReleaseTexImageEXT)(Display *, GLXDrawable, int);
    __GLXextFuncPtr (*GetProcAddress)(const GLubyte *);
    __GLXextFuncPtr (*GetProcAddressARB)(const GLubyte *);
} real;

/* Use the pointer found by the application, or look it up ourselves. */
#define REAL(fn) (real.fn ? real.fn : (real.fn = (__typeof__(real.fn))real_sym("glX" #fn)))

#define TFP_EXT "GLX_EXT_texture_from_pixmap"

/* If the driver supports the extension itself, stay out of the way. */
static int native_tfp(Display *dpy, int screen) {
    static int native = -1;
    if (native < 0) {
        const char *ext = REAL(QueryExtensionsString) ? real.QueryExtensionsString(dpy, screen) : NULL;
        if (!ext) return 0;
        native = strstr(ext, TFP_EXT) != NULL;
        if (native) logmsg("the driver supports " TFP_EXT ": nothing to do, this workaround can be removed");
    }
    return native;
}

/* ---------------- fake pixmaps ----------------
 * g_io serializes everything that talks to the X server, the helper or GL.
 * g_lock only protects the table, so that lookups never wait for a copy.
 * Entries change with both held; order: g_io, then g_lock. */
#define MAX_PM 256
#define TEX_SLOTS 1024
static FakePixmap g_pms[MAX_PM];
static pthread_mutex_t g_io = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static GLXPixmap g_next_gp = 0x5f000001UL;     /* above every id the X server hands out */
/* which pixmap was last copied into each texture */
static struct { GLuint tex; GLXContext ctx; GLXPixmap gp; } g_tex_owner[TEX_SLOTS];

static FakePixmap *find_pm(GLXPixmap gp) {
    for (int i = 0; i < MAX_PM; i++) if (g_pms[i].in_use && g_pms[i].gp == gp) return &g_pms[i];
    return NULL;
}

static int is_fake(GLXPixmap gp, unsigned *w, unsigned *h) {
    pthread_mutex_lock(&g_lock);
    FakePixmap *s = find_pm(gp);
    if (s && w) { *w = s->w; *h = s->h; }
    pthread_mutex_unlock(&g_lock);
    return s != NULL;
}

static struct { unsigned long bind, skip, gpu, cpu, fail; double since; } st;
static unsigned long total_gpu, total_cpu, total_fail;

/* Cumulative counters consumed by the SteamOS startup supervisor. */
static void health_write(const char *phase) {
    const char *dir = getenv("NVTFP_HEALTH_DIR");
    if (!main_process() || !dir || dir[0] != '/' || strlen(dir) > 3500) return;
    struct stat info;
    if (lstat(dir, &info) || !S_ISDIR(info.st_mode) || info.st_uid != getuid() || (info.st_mode & 0077)) return;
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

static void stats_tick(void) {
    double now = now_s();
    if (st.since == 0) st.since = now;
    double secs = now - st.since;
    if (secs < 5) return;
    if (opt.stats) logmsg("last %.0f s: binds=%lu (%.0f/s) skip=%lu gpu=%lu cpu=%lu fail=%lu",
           secs, st.bind, (double)st.bind / secs, st.skip, st.gpu, st.cpu, st.fail);
    total_gpu += st.gpu; total_cpu += st.cpu; total_fail += st.fail;
    health_write(total_fail ? "gpu-error" : (total_gpu ? "copying" : "waiting"));
    memset(&st, 0, sizeof(st));
    st.since = now;
}

/* On NVIDIA the GLX context can be current on a different X connection
 * from the window's Present subscription. Following a mode change the
 * driver can then keep presenting the old pixmaps. Use the window's live
 * connection at a frame boundary after seeing that exact handoff. */
#include <X11/Xlibint.h>
#include "resize-policy.h"

static __thread ResizeState resize;
static __thread int resize_busy;
static pthread_once_t resize_once = PTHREAD_ONCE_INIT;
static __typeof__(xcb_get_setup) *get_setup;
static __typeof__(glXGetCurrentDisplay) *current_display;
static __typeof__(glXGetCurrentDrawable) *current_draw;
static __typeof__(glXGetCurrentReadDrawable) *current_read;

static void load_resize_symbols(void) {
    init_libs();
    void *lib = dlopen("libxcb.so.1", RTLD_LAZY | RTLD_NOLOAD);
    if (lib) {
        get_setup = (__typeof__(get_setup))orig_dlsym(lib, "xcb_get_setup");
        dlclose(lib);
    }
    current_display = (__typeof__(current_display))real_sym("glXGetCurrentDisplay");
    current_draw = (__typeof__(current_draw))real_sym("glXGetCurrentDrawable");
    current_read = (__typeof__(current_read))real_sym("glXGetCurrentReadDrawable");
}

static const xcb_setup_t *connection_setup(Display *dpy) {
    if (!dpy || !p_XGetXCBConnection || !get_setup) return NULL;
    xcb_connection_t *connection = p_XGetXCBConnection(dpy);
    return connection ? get_setup(connection) : NULL;
}

static void note_binding(Display *dpy, GLXDrawable draw, GLXDrawable read, GLXContext ctx) {
    if (resize_busy || !main_process()) return;
    if (!dpy || !draw || !ctx || draw != read) {
        resize.stage = RESIZE_IDLE;
        return;
    }
    resize_busy = 1;
    pthread_once(&resize_once, load_resize_symbols);
    const xcb_setup_t *info = connection_setup(dpy);
    if (info && have.x11 && have.dri3 && !opt.no_gpu)
        resize_bind(&resize, (uintptr_t)dpy, (uintptr_t)ctx, draw, read,
                    info->resource_id_base, info->resource_id_mask, now_s());
    else
        resize.stage = RESIZE_IDLE;
    resize_busy = 0;
}

#define RESIZE_REAL(fn) __atomic_load_n(&real.fn, __ATOMIC_ACQUIRE)
static Bool owner_make_current(Display *dpy, GLXDrawable draw, GLXContext ctx) {
    Bool ok = RESIZE_REAL(MakeCurrent)(dpy, draw, ctx);
    if (ok) note_binding(dpy, draw, draw, ctx);
    return ok;
}

static Bool owner_make_both(Display *dpy, GLXDrawable draw, GLXDrawable read, GLXContext ctx) {
    Bool ok = RESIZE_REAL(MakeContextCurrent)(dpy, draw, read, ctx);
    if (ok) note_binding(dpy, draw, read, ctx);
    return ok;
}

static int binding_matches(Display *dpy, GLXDrawable draw, GLXContext ctx) {
    return p_glXGetCurrentContext() == ctx && current_display() == dpy &&
           current_draw() == draw && current_read() == draw;
}

static Bool bind_window(Display *dpy, GLXDrawable draw, GLXContext ctx) {
    __typeof__(real.MakeCurrent) make = RESIZE_REAL(MakeCurrent);
    if (make) return make(dpy, draw, ctx);
    __typeof__(real.MakeContextCurrent) both = RESIZE_REAL(MakeContextCurrent);
    return both && both(dpy, draw, draw, ctx);
}

static void align_window_connection(Display *dpy, GLXDrawable draw) {
    ResizeState candidate = resize;
    resize.stage = RESIZE_IDLE;
    if (!dpy || !draw || !current_display || !current_draw || !current_read ||
        !p_glXGetCurrentContext || is_fake(draw, NULL, NULL)) return;
    Display *other = current_display();
    GLXContext ctx = p_glXGetCurrentContext();
    if (!other || !ctx) return;
    int locked = dpy->lock && dpy->lock_fns && other->lock && other->lock_fns;
    const xcb_setup_t *info = connection_setup(dpy);
    if (!info || !resize_take(&candidate, (uintptr_t)dpy, (uintptr_t)other, (uintptr_t)ctx,
                              current_draw(), current_read(), draw, info->resource_id_base,
                              locked, now_s())) return;
    if (native_tfp(dpy, p_XDefaultScreen(dpy))) return;

    /* Never detach, create another context or replay the completed swap. */
    if (bind_window(dpy, draw, ctx) && binding_matches(dpy, draw, ctx)) {
        candidate.stage = RESIZE_RESTORED;
        resize = candidate;
        if (opt.stats) logmsg("GLX presentation aligned with the window connection");
        return;
    }
    if (binding_matches(other, draw, ctx)) return;
    GLXContext active = p_glXGetCurrentContext();
    if ((!active || active == ctx) &&
        (!bind_window(other, draw, ctx) || !binding_matches(other, draw, ctx)))
        logmsg("GLX could not restore the previous window binding");
}

static void owner_swap(Display *dpy, GLXDrawable draw) {
    RESIZE_REAL(SwapBuffers)(dpy, draw);
    if (resize.stage != RESIZE_OTHER || resize_busy || !main_process()) return;
    resize_busy = 1;
    align_window_connection(dpy, draw);
    resize_busy = 0;
}
#undef RESIZE_REAL

/* ---------------- GLX entry points ---------------- */
EXPORT const char *glXQueryExtensionsString(Display *dpy, int screen) {
    const char *orig = REAL(QueryExtensionsString) ? real.QueryExtensionsString(dpy, screen) : NULL;
    if (!main_process() || !orig || native_tfp(dpy, screen)) return orig;
    static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
    static char *patched;           /* kept forever: the caller may hold on to it */
    pthread_mutex_lock(&lock);
    if (!patched && asprintf(&patched, "%s " TFP_EXT, orig) < 0) patched = NULL;
    pthread_mutex_unlock(&lock);
    return patched ? patched : orig;
}

static GLXPixmap my_glXCreatePixmap(Display *dpy, GLXFBConfig cfg, Pixmap pm, const int *attr) {
    init_libs();
    if (!have.x11 || native_tfp(dpy, p_XDefaultScreen(dpy)))
        return REAL(CreatePixmap) ? real.CreatePixmap(dpy, cfg, pm, attr) : 0;
    if (!pm) return 0;
    p_XSync(dpy, False);            /* the pixmap must exist before our connection asks for it */

    GLXPixmap gp = 0;
    pthread_mutex_lock(&g_io);
    PrivDpy *pd = priv_dpy(dpy);
    if (pd) {
        Window root;
        int x, y;
        unsigned w = 0, h = 0, bw, depth = 0;
        guard_begin();
        int ok = p_XGetGeometry(pd->dpy, pm, &root, &x, &y, &w, &h, &bw, &depth);
        if (guard_end(pd)) ok = 0;
        FakePixmap *s = NULL;
        for (int i = 0; i < MAX_PM && !s; i++) if (!g_pms[i].in_use) s = &g_pms[i];
        if (ok && w && h && s) {
            Damage dmg = damage_create(pd, pm);
            pthread_mutex_lock(&g_lock);
            *s = (FakePixmap){ .in_use = 1, .gp = g_next_gp++, .pm = pm, .w = w, .h = h, .d = depth,
                               .dpy = dpy, .pd = pd, .damage = dmg };
            gp = s->gp;
            pthread_mutex_unlock(&g_lock);
        }
    }
    pthread_mutex_unlock(&g_io);
    return gp;
}

/* Lifecycle fix (60plus, steam-for-linux#13372): Steam also frees pixmaps
 * through glXDestroyGLXPixmap. Free only our own fake handles and forward
 * every other handle to the real implementation. */
static int free_fake(GLXPixmap gp) {
    if (!is_fake(gp, NULL, NULL)) return 0;
    pthread_mutex_lock(&g_io);
    FakePixmap *s = find_pm(gp);
    if (s) {
        gpu_free(s);
        damage_destroy(s->pd, s->damage);
        pthread_mutex_lock(&g_lock);
        s->in_use = 0;
        pthread_mutex_unlock(&g_lock);
    }
    pthread_mutex_unlock(&g_io);
    return 1;
}

static void my_glXDestroyPixmap(Display *dpy, GLXPixmap gp) {
    if (!free_fake(gp) && REAL(DestroyPixmap)) real.DestroyPixmap(dpy, gp);
}

static void my_glXDestroyGLXPixmap(Display *dpy, GLXPixmap gp) {
    if (!free_fake(gp) && REAL(DestroyGLXPixmap)) real.DestroyGLXPixmap(dpy, gp);
}

/* A later context may get the same address: forget everything tied to it. */
static void my_glXDestroyContext(Display *dpy, GLXContext ctx) {
    if (resize.ctx == (uintptr_t)ctx) resize.stage = RESIZE_IDLE;
    if (ctx) {
        pthread_mutex_lock(&g_io);
        for (int i = 0; i < MAX_PM; i++) {
            FakePixmap *s = &g_pms[i];
            if (!s->in_use) continue;
            if (s->last_ctx == ctx) { s->last_ctx = NULL; s->last_tex = 0; }
            if (s->gl_ctx == ctx) gpu_free(s);
        }
        for (int i = 0; i < TEX_SLOTS; i++) if (g_tex_owner[i].ctx == ctx) g_tex_owner[i].ctx = NULL;
        gpu_context_destroyed(ctx);
        pthread_mutex_unlock(&g_io);
    }
    if (REAL(DestroyContext)) real.DestroyContext(dpy, ctx);
}

static void my_glXQueryDrawable(Display *dpy, GLXDrawable draw, int attr, unsigned int *val) {
    unsigned w = 0, h = 0;
    if (!is_fake(draw, &w, &h)) {
        if (REAL(QueryDrawable)) real.QueryDrawable(dpy, draw, attr, val);
        return;
    }
    if (!val) return;
    switch (attr) {
    case GLX_WIDTH:              *val = w; break;
    case GLX_HEIGHT:             *val = h; break;
    case GLX_TEXTURE_FORMAT_EXT: *val = GLX_TEXTURE_FORMAT_RGBA_EXT; break;
    case GLX_TEXTURE_TARGET_EXT: *val = GLX_TEXTURE_2D_EXT; break;
    default:                     *val = 0; break;   /* includes GLX_Y_INVERTED_EXT */
    }
}

/* Copy the pixmap into the texture bound in the current context. */
static void bind_fake(FakePixmap *s) {
    GLXContext ctx = p_glXGetCurrentContext();
    if (!ctx) return;
    gpu_context_current(ctx);
    st.bind++;

    GLint cur_w = 0, cur_h = 0, bound = 0;
    p_glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
    if (!bound) return;
    GLuint tex = (GLuint)bound;
    p_glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_WIDTH, &cur_w);
    p_glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_HEIGHT, &cur_h);
    int size_ok = (unsigned)cur_w == s->w && (unsigned)cur_h == s->h;
    __typeof__(&g_tex_owner[0]) owner = &g_tex_owner[tex % TEX_SLOTS];
    int tex_ok = s->last_tex == tex && s->last_ctx == ctx &&
                 owner->tex == tex && owner->ctx == ctx && owner->gp == s->gp;

    int changed = damage_take(s->pd, s->damage);
    if (size_ok && tex_ok && !changed) { st.skip++; return; }

    enum CopyResult r = gpu_copy(s, ctx, tex, size_ok);
    if (r == COPY_OK || r == COPY_LATE) st.gpu++;
    if (r == COPY_FAILED) st.fail++;
    if ((r == COPY_FAILED || r == COPY_UNAVAILABLE) && !opt.no_cpu) {
        r = cpu_copy(s, size_ok);
        if (r == COPY_OK) st.cpu++;
        else st.fail++;
    }
    int done = r == COPY_OK;
    s->last_tex = done ? tex : 0;
    s->last_ctx = done ? ctx : NULL;
    owner->tex = tex; owner->ctx = ctx; owner->gp = done ? s->gp : 0;
}

static void my_glXBindTexImageEXT(Display *dpy, GLXDrawable draw, int buf, const int *attr) {
    init_libs();
    if (!is_fake(draw, NULL, NULL)) {
        if (native_tfp(dpy, 0) && REAL(BindTexImageEXT)) real.BindTexImageEXT(dpy, draw, buf, attr);
        return;
    }
    if (!have.gl_core) return;
    pthread_mutex_lock(&g_io);
    FakePixmap *s = find_pm(draw);
    if (s) bind_fake(s);
    stats_tick();
    pthread_mutex_unlock(&g_io);
}

static void my_glXReleaseTexImageEXT(Display *dpy, GLXDrawable draw, int buf) {
    if (is_fake(draw, NULL, NULL)) return;
    if (native_tfp(dpy, 0) && REAL(ReleaseTexImageEXT)) real.ReleaseTexImageEXT(dpy, draw, buf);
}

/* ---------------- symbol lookup ---------------- */

/* Replace the functions above; remember the real ones the application found. */
static void *hook_sym(const char *name, void *found) {
    if (!main_process() || !name || strncmp(name, "glX", 3) != 0) return found;
#define HOOK(fn, mine) if (strcmp(name, "glX" #fn) == 0) { \
        if (found && found != (void *)mine) real.fn = (__typeof__(real.fn))found; \
        return (void *)mine; }
    HOOK(CreatePixmap, my_glXCreatePixmap)
    HOOK(DestroyPixmap, my_glXDestroyPixmap)
    HOOK(DestroyGLXPixmap, my_glXDestroyGLXPixmap)
    HOOK(DestroyContext, my_glXDestroyContext)
    HOOK(BindTexImageEXT, my_glXBindTexImageEXT)
    HOOK(ReleaseTexImageEXT, my_glXReleaseTexImageEXT)
    HOOK(QueryExtensionsString, glXQueryExtensionsString)
    HOOK(QueryDrawable, my_glXQueryDrawable)
    /* A later GL dispatch provider may expose a different entry point.
     * Wrap only the function that won the first lookup. */
    if (found) {
#define OWN_HOOK(f,wrap) if (!strcmp(name,"glX" #f)) { \
        __typeof__(real.f) orig=NULL; \
        if (found==(void*)wrap) return found; \
        if (__atomic_compare_exchange_n(&real.f,&orig,(__typeof__(real.f))found,0,__ATOMIC_RELEASE,__ATOMIC_ACQUIRE) || orig==(__typeof__(real.f))found) \
            return (void*)wrap; \
        return found; }
        OWN_HOOK(SwapBuffers,owner_swap)
        OWN_HOOK(MakeCurrent,owner_make_current)
        OWN_HOOK(MakeContextCurrent,owner_make_both)
#undef OWN_HOOK
    }
    return found;
}

EXPORT __GLXextFuncPtr glXGetProcAddressARB(const GLubyte *name) {
    void *p = REAL(GetProcAddressARB) ? (void *)real.GetProcAddressARB(name) : NULL;
    return (__GLXextFuncPtr)hook_sym((const char *)name, p);
}

EXPORT __GLXextFuncPtr glXGetProcAddress(const GLubyte *name) {
    void *p = REAL(GetProcAddress) ? (void *)real.GetProcAddress(name) : NULL;
    return (__GLXextFuncPtr)hook_sym((const char *)name, p);
}

/* dlsym() entry point.
 *
 * Outside the main steamwebhelper process (games, their launch chain, every
 * other child of Steam) this library must be invisible. A C wrapper is not:
 * glibc resolves dlsym(RTLD_NEXT, ...) relative to the return address of the
 * dlsym() call, which would then point into this library instead of the real
 * caller. A hook library loaded after this one (the Steam overlay, MangoHud)
 * would get its own function back and recurse until the stack overflows.
 * So the stub jumps (not calls) into the real dlsym(): the return address on
 * the stack is still the caller's, and glibc sees the true caller.
 *
 * Only in the main steamwebhelper process, where the GLX entry points must be
 * replaced, does it go through nvtfp_dlsym_main() below. */
#ifndef __x86_64__
#error "steam-nvtfp supports x86-64 only (the dlsym() entry point is written in assembly)"
#endif

__asm__(
    ".text\n"
    ".globl dlsym\n"
    ".type dlsym, @function\n"
    "dlsym:\n"
    "    cmpl $0, is_main(%rip)\n"
    "    je 2f\n"
    "    movl $39, %eax\n"         /* Linux x86-64 getpid, preserving the caller. */
    "    syscall\n"
    "    cmpl original_main_pid(%rip), %eax\n"
    "    je nvtfp_dlsym_main\n"
    "2:\n"
    "    movq orig_dlsym(%rip), %rax\n"
    "    testq %rax, %rax\n"
    "    jnz 1f\n"
    "    pushq %rdi\n"
    "    pushq %rsi\n"
    "    subq $8, %rsp\n"          /* keep the stack 16-byte aligned for the call */
    "    call init_orig\n"
    "    addq $8, %rsp\n"
    "    popq %rsi\n"
    "    popq %rdi\n"
    "    movq orig_dlsym(%rip), %rax\n"
    "1:  jmp *%rax\n"
    ".size dlsym, .-dlsym\n");

void *nvtfp_dlsym_main(void *handle, const char *symbol) {
    init_orig();
    void *p = orig_dlsym(handle, symbol);
    if (!symbol || !p) return p;
    if (strcmp(symbol, "glXGetProcAddressARB") == 0) {
        if (p != (void *)glXGetProcAddressARB) real.GetProcAddressARB = (__typeof__(real.GetProcAddressARB))p;
        return (void *)glXGetProcAddressARB;
    }
    if (strcmp(symbol, "glXGetProcAddress") == 0) {
        if (p != (void *)glXGetProcAddress) real.GetProcAddress = (__typeof__(real.GetProcAddress))p;
        return (void *)glXGetProcAddress;
    }
    return hook_sym(symbol, p);
}

/*
 * shim.h - internal declarations shared by the files of
 * steamwebhelper-nv-tfp-vk.so:
 *
 *   shim-hooks.c  activation, dlsym()/GLX entry points, the fake-pixmap table
 *   shim-libs.c   lookup of the real libdl/X11/GL functions, small GL helpers
 *   shim-x11.c    private X connections, X error guard, XDamage
 *   shim-gpu.c    GPU path: nvtfp-helper process and shared-memory textures
 *   shim-cpu.c    CPU fallback (XShmGetImage)
 *
 * The library links against nothing but libc: it is preloaded into many
 * processes, and only the main steamwebhelper process needs X11 and GL.
 */
#pragma once
#define _GNU_SOURCE
#define GL_GLEXT_PROTOTYPES
#include <stdint.h>
#include <time.h>
#include <X11/Xlib.h>
#include <X11/Xlib-xcb.h>
#include <X11/Xutil.h>
#include <X11/extensions/XShm.h>
#include <X11/extensions/Xdamage.h>
#include <X11/extensions/Xfixes.h>
#include <xcb/dri3.h>
#include <GL/gl.h>
#include <GL/glext.h>
#include <GL/glx.h>

/* ---------------- functions looked up at run time, as p_<name> ---------------- */
#define X11_FUNCS(F) F(XGetGeometry) F(XDefaultVisual) F(XDefaultScreen) F(XSync) F(XSetErrorHandler) \
    F(XOpenDisplay) F(XDisplayString) F(XPending) F(XNextEvent) F(XFree)
#define XEXT_FUNCS(F) F(XShmQueryExtension) F(XShmCreateImage) F(XShmAttach) F(XShmDetach) F(XShmGetImage)
#define X11XCB_FUNCS(F) F(XGetXCBConnection)
#define DRI3_FUNCS(F) F(xcb_dri3_buffers_from_pixmap) F(xcb_dri3_buffers_from_pixmap_reply) \
    F(xcb_dri3_buffers_from_pixmap_reply_fds) F(xcb_dri3_buffers_from_pixmap_strides) \
    F(xcb_dri3_buffers_from_pixmap_offsets)
#define XDAMAGE_FUNCS(F) F(XDamageQueryExtension) F(XDamageCreate) F(XDamageDestroy) F(XDamageSubtract)
#define XFIXES_FUNCS(F) F(XFixesQueryExtension) F(XFixesCreateRegion) F(XFixesFetchRegion)
/* needed by every path */
#define GL_CORE_FUNCS(F) F(glGetError) F(glGetIntegerv) F(glGetTexLevelParameteriv) F(glTexImage2D) \
    F(glTexSubImage2D) F(glPixelStorei) F(glBindBuffer)
/* needed by the GPU path */
#define GL_GPU_FUNCS(F) F(glGenTextures) F(glDeleteTextures) F(glBindTexture) F(glTexParameteri) \
    F(glCreateMemoryObjectsEXT) F(glDeleteMemoryObjectsEXT) F(glMemoryObjectParameterivEXT) \
    F(glImportMemoryFdEXT) F(glTexStorageMem2DEXT) F(glCopyImageSubData) F(glFenceSync) \
    F(glClientWaitSync) F(glDeleteSync) F(glGenFramebuffers) F(glDeleteFramebuffers) \
    F(glBindFramebuffer) F(glFramebufferTexture2D) F(glBlitFramebuffer) F(glIsEnabled) \
    F(glEnable) F(glDisable)
/* optional */
#define GL_OPT_FUNCS(F) F(glGetUnsignedBytei_vEXT)

#define DECLARE_FN(name) extern __typeof__(name) *p_##name;
X11_FUNCS(DECLARE_FN) XEXT_FUNCS(DECLARE_FN) X11XCB_FUNCS(DECLARE_FN) DRI3_FUNCS(DECLARE_FN)
XDAMAGE_FUNCS(DECLARE_FN) XFIXES_FUNCS(DECLARE_FN)
GL_CORE_FUNCS(DECLARE_FN) GL_GPU_FUNCS(DECLARE_FN) GL_OPT_FUNCS(DECLARE_FN)
extern __typeof__(glXGetCurrentContext) *p_glXGetCurrentContext;

/* Which groups were found completely. */
extern struct Have { int x11, shm, dri3, damage, gl_core, gl_gpu; } have;

/* ---------------- shim-libs.c ---------------- */
extern void *(*orig_dlsym)(void *, const char *);
void init_orig(void);
void init_libs(void);               /* thread-safe, runs once */
void *real_sym(const char *name);   /* the next definition after this library, or the one in libGL */

/* Options from the environment: unset, "" and "0" mean off. */
extern struct Options { int stats, no_cpu, no_gpu, no_damage; } opt;
int env_set(const char *name);
void logmsg(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
double now_s(void);                 /* monotonic */

void gl_clear_errors(void);
/* glTexImage2D/glTexSubImage2D on the bound 2D texture, independent of the
 * application's pixel unpack state. */
void gl_tex_image(GLint internal, int w, int h, GLenum type, const void *data, int respecify);

/* ---------------- shim-x11.c ---------------- */
typedef struct {
    Display *dpy;                   /* our own connection to the same X server */
    char *name;
    int has_damage;
    XserverRegion region;
} PrivDpy;

PrivDpy *priv_dpy(Display *app);    /* NULL if it cannot be opened */
/* X errors on our connections between begin and end are recorded, not fatal.
 * Errors on any other connection still reach the application's handler. */
void guard_begin(void);
int guard_end(PrivDpy *pd);         /* nonzero: there was an error */
Damage damage_create(PrivDpy *pd, Pixmap pm);
void damage_destroy(PrivDpy *pd, Damage dmg);
int damage_take(PrivDpy *pd, Damage dmg);   /* changed since the last call? */

/* ---------------- fake GLX pixmaps ---------------- */
enum GpuState { GPU_UNTRIED = 0, GPU_READY, GPU_UNSUPPORTED };

typedef struct {
    int in_use;
    GLXPixmap gp;                   /* the handle given to Steam */
    Pixmap pm;
    unsigned w, h, d;
    Display *dpy;                   /* Steam's connection */
    PrivDpy *pd;
    Damage damage;                  /* 0 = no damage tracking */
    /* last texture filled from this pixmap (0 = none) */
    GLuint last_tex;
    GLXContext last_ctx;
    /* GPU path: shared image imported into context gl_ctx */
    enum GpuState gpu_state;
    unsigned helper_gen;            /* helper instance that knows this pixmap */
    GLXContext gl_ctx;
    GLuint gl_mem, gl_tex;
    GLsync gl_sync;
} FakePixmap;

/* COPY_LATE: copied, but possibly before pending rendering finished; copy
 * again on the next bind even if nothing changes. */
enum CopyResult { COPY_FAILED = 0, COPY_OK, COPY_LATE, COPY_UNAVAILABLE };

/* ---------------- shim-gpu.c ---------------- */
enum CopyResult gpu_copy(FakePixmap *s, GLXContext ctx, GLuint tex, int size_ok);
void gpu_free(FakePixmap *s);
void gpu_context_current(GLXContext ctx);    /* delete what was left behind in ctx */
void gpu_context_destroyed(GLXContext ctx);  /* forget ctx */

/* ---------------- shim-cpu.c ---------------- */
enum CopyResult cpu_copy(FakePixmap *s, int size_ok);

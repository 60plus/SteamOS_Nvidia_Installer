/* shim-libs.c - lookup of the real functions, options, small GL helpers. */
#include "shim.h"
#include <dlfcn.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define DEFINE_FN(name) __typeof__(name) *p_##name;
X11_FUNCS(DEFINE_FN) XEXT_FUNCS(DEFINE_FN) X11XCB_FUNCS(DEFINE_FN) DRI3_FUNCS(DEFINE_FN)
XDAMAGE_FUNCS(DEFINE_FN) XFIXES_FUNCS(DEFINE_FN)
GL_CORE_FUNCS(DEFINE_FN) GL_GPU_FUNCS(DEFINE_FN) GL_OPT_FUNCS(DEFINE_FN)
__typeof__(glXGetCurrentContext) *p_glXGetCurrentContext;

struct Have have;
struct Options opt;
void *(*orig_dlsym)(void *, const char *);

void init_orig(void) {
    if (orig_dlsym) return;
    void *p = dlvsym(RTLD_NEXT, "dlsym", "GLIBC_2.2.5");
    if (!p) p = dlvsym(RTLD_NEXT, "dlsym", "GLIBC_2.34");
    orig_dlsym = (void *(*)(void *, const char *))p;
}

void *real_sym(const char *name) {
    init_orig();
    void *p = orig_dlsym(RTLD_NEXT, name);
    /* libGL may be loaded only as a dependency of a dlopen()ed, RTLD_LOCAL
     * library: RTLD_NEXT does not search there. */
    static const char *const libs[] = { "libGL.so.1", "libGLX.so.0" };
    for (int i = 0; i < 2 && !p; i++) {
        void *h = dlopen(libs[i], RTLD_LAZY | RTLD_NOLOAD);
        if (!h) continue;
        p = orig_dlsym(h, name);
        dlclose(h);
    }
    return p;
}

static void *(*gl_gpa)(const GLubyte *);

static void *gl_fn(void *lib, const char *name) {
    void *p = orig_dlsym(lib, name);
    if (!p && gl_gpa) p = gl_gpa((const GLubyte *)name);
    return p;
}

static void load_libs(void) {
    init_orig();
    opt.stats = env_set("NVTFP_STATS");
    opt.no_cpu = env_set("NVTFP_NO_CPU");
    opt.no_gpu = env_set("NVTFP_NO_GPU");
    opt.no_damage = env_set("NVTFP_NO_DAMAGE");

    void *lib;
    int ok;
#define LOAD_X(name) if (!(p_##name = (__typeof__(p_##name))orig_dlsym(lib, #name))) ok = 0;
#define LOAD_GL(name) if (!(p_##name = (__typeof__(p_##name))gl_fn(lib, #name))) ok = 0;
#define LOAD_LIB(file, funcs) (ok = 0, lib = dlopen(file, RTLD_LAZY)); if (lib) { ok = 1; funcs(LOAD_X) }
    LOAD_LIB("libX11.so.6", X11_FUNCS)
    have.x11 = ok;
    LOAD_LIB("libXext.so.6", XEXT_FUNCS)
    have.shm = ok;
    LOAD_LIB("libX11-xcb.so.1", X11XCB_FUNCS)
    have.dri3 = ok;
    LOAD_LIB("libxcb-dri3.so.0", DRI3_FUNCS)
    have.dri3 = have.dri3 && ok;
    LOAD_LIB("libXdamage.so.1", XDAMAGE_FUNCS)
    have.damage = ok;
    LOAD_LIB("libXfixes.so.3", XFIXES_FUNCS)
    have.damage = have.damage && ok;

    lib = dlopen("libGL.so.1", RTLD_LAZY);
    if (!lib) return;
    gl_gpa = (void *(*)(const GLubyte *))orig_dlsym(lib, "glXGetProcAddressARB");
    p_glXGetCurrentContext = (__typeof__(p_glXGetCurrentContext))orig_dlsym(lib, "glXGetCurrentContext");
    ok = p_glXGetCurrentContext != NULL;
    GL_CORE_FUNCS(LOAD_GL)
    have.gl_core = ok;
    ok = 1;
    GL_GPU_FUNCS(LOAD_GL)
    have.gl_gpu = have.gl_core && ok;
    GL_OPT_FUNCS(LOAD_GL)
}

void init_libs(void) {
    static pthread_once_t once = PTHREAD_ONCE_INIT;
    pthread_once(&once, load_libs);
}

int env_set(const char *name) {
    const char *v = getenv(name);
    return v && *v && strcmp(v, "0") != 0;
}

void logmsg(const char *fmt, ...) {
    char buf[512];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    fprintf(stderr, "[nvtfp] %s\n", buf);
}

double now_s(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}

/* Bounded: after a context loss glGetError() may never return GL_NO_ERROR. */
void gl_clear_errors(void) {
    for (int i = 0; i < 16 && p_glGetError() != GL_NO_ERROR; i++) { }
}

void gl_tex_image(GLint internal, int w, int h, GLenum type, const void *data, int respecify) {
    static const GLenum param[] = { GL_UNPACK_ROW_LENGTH, GL_UNPACK_SKIP_ROWS, GL_UNPACK_SKIP_PIXELS, GL_UNPACK_ALIGNMENT };
    static const GLint want[] = { 0, 0, 0, 4 };
    GLint saved[4], pbo = 0;
    p_glGetIntegerv(GL_PIXEL_UNPACK_BUFFER_BINDING, &pbo);
    if (pbo) p_glBindBuffer(GL_PIXEL_UNPACK_BUFFER, 0);
    for (int i = 0; i < 4; i++) {
        p_glGetIntegerv(param[i], &saved[i]);
        if (saved[i] != want[i]) p_glPixelStorei(param[i], want[i]);
    }
    if (respecify) p_glTexImage2D(GL_TEXTURE_2D, 0, internal, w, h, 0, GL_BGRA, type, data);
    else p_glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, w, h, GL_BGRA, type, data);
    for (int i = 0; i < 4; i++)
        if (saved[i] != want[i]) p_glPixelStorei(param[i], saved[i]);
    if (pbo) p_glBindBuffer(GL_PIXEL_UNPACK_BUFFER, (GLuint)pbo);
}

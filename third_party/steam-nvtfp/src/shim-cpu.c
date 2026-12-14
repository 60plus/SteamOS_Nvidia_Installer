/* shim-cpu.c - CPU fallback: XShmGetImage + texture upload (the original
 * shim's code path). Called with g_io held. */
#include "shim.h"
#include <string.h>
#include <sys/ipc.h>
#include <sys/shm.h>

/* One buffer per pixmap size; the least recently used one is replaced. */
#define MAX_SHM 8
typedef struct {
    PrivDpy *pd;
    unsigned w, h, d;
    XImage *img;
    XShmSegmentInfo shm;
    int attached;
    unsigned long used;
} ShmBuf;
static ShmBuf g_shm[MAX_SHM];
static unsigned long g_clock;

static void shm_release(ShmBuf *c) {
    if (c->attached) {
        guard_begin();
        p_XShmDetach(c->pd->dpy, &c->shm);
        guard_end(c->pd);
    }
    if (c->img) {
        c->img->data = NULL;
        XDestroyImage(c->img);
    }
    if (c->shm.shmaddr) shmdt(c->shm.shmaddr);
    memset(c, 0, sizeof(*c));
}

static ShmBuf *shm_get(PrivDpy *pd, unsigned w, unsigned h, unsigned d) {
    ShmBuf *c = &g_shm[0];
    for (int i = 0; i < MAX_SHM; i++) {
        ShmBuf *b = &g_shm[i];
        if (b->attached && b->pd == pd && b->w == w && b->h == h && b->d == d) {
            b->used = ++g_clock;
            return b;
        }
        if (b->used < c->used) c = b;
    }
    shm_release(c);
    c->pd = pd; c->w = w; c->h = h; c->d = d;
    Visual *vis = p_XDefaultVisual(pd->dpy, p_XDefaultScreen(pd->dpy));
    c->img = p_XShmCreateImage(pd->dpy, vis, d, ZPixmap, NULL, &c->shm, w, h);
    /* uploads below assume tightly packed 32-bit pixels */
    if (!c->img || c->img->bits_per_pixel != 32 || c->img->bytes_per_line != (int)(w * 4)) goto fail;
    int id = shmget(IPC_PRIVATE, (size_t)c->img->bytes_per_line * h, IPC_CREAT | 0600);
    if (id < 0) goto fail;
    void *addr = shmat(id, NULL, 0);
    if (addr == (void *)-1) { shmctl(id, IPC_RMID, NULL); goto fail; }
    c->shm.shmid = id;
    c->shm.shmaddr = c->img->data = addr;
    c->shm.readOnly = False;
    guard_begin();
    c->attached = p_XShmAttach(pd->dpy, &c->shm);
    if (guard_end(pd)) c->attached = 0;
    shmctl(id, IPC_RMID, NULL);     /* freed once both sides detach */
    if (!c->attached) goto fail;
    c->used = ++g_clock;
    return c;
fail:
    shm_release(c);
    return NULL;
}

enum CopyResult cpu_copy(FakePixmap *s, int size_ok) {
    if (!have.shm || !have.gl_core || (s->d != 24 && s->d != 30 && s->d != 32)) return COPY_UNAVAILABLE;
    ShmBuf *c = shm_get(s->pd, s->w, s->h, s->d);
    if (!c) return COPY_FAILED;
    guard_begin();
    int ok = p_XShmGetImage(s->pd->dpy, s->pm, c->img, 0, 0, AllPlanes);
    if (guard_end(s->pd) || !ok) return COPY_FAILED;

    /* Without an alpha channel the padding bits are undefined: GL_RGB8 makes
     * the texture read as opaque. */
    GLint want = s->d == 32 ? GL_RGBA8 : GL_RGB8, cur = 0;
    GLenum type = s->d == 30 ? GL_UNSIGNED_INT_2_10_10_10_REV : GL_UNSIGNED_INT_8_8_8_8_REV;
    if (size_ok) p_glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_INTERNAL_FORMAT, &cur);
    gl_clear_errors();
    gl_tex_image(want, (int)s->w, (int)s->h, type, c->img->data, cur != want);
    if (p_glGetError() == GL_NO_ERROR) return COPY_OK;
    /* immutable texture of another format: keep it and only replace the pixels */
    if (!size_ok) return COPY_FAILED;
    gl_tex_image(want, (int)s->w, (int)s->h, type, c->img->data, 0);
    return p_glGetError() == GL_NO_ERROR ? COPY_OK : COPY_FAILED;
}

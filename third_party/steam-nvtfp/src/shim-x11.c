/* shim-x11.c - private X connections, X error guard, XDamage.
 *
 * Everything we ask the X server goes through our own connection, so Steam's
 * event queue never sees DamageNotify and its error handler never sees our
 * errors. All functions are called with g_io held (see shim-hooks.c). */
#include "shim.h"
#include <stdlib.h>
#include <string.h>

#define MAX_DPY 4
static PrivDpy g_dpys[MAX_DPY];
static int g_ndpys;

static XErrorHandler g_prev_handler;
static volatile int g_xerr;

static int on_xerror(Display *dpy, XErrorEvent *ev) {
    for (int i = 0; i < g_ndpys; i++)
        if (g_dpys[i].dpy == dpy) { g_xerr = 1; return 0; }
    return g_prev_handler ? g_prev_handler(dpy, ev) : 0;
}

void guard_begin(void) {
    g_xerr = 0;
    XErrorHandler prev = p_XSetErrorHandler(on_xerror);
    if (prev != on_xerror) g_prev_handler = prev;
}

int guard_end(PrivDpy *pd) {
    p_XSync(pd->dpy, False);
    XErrorHandler cur = p_XSetErrorHandler(g_prev_handler);
    /* someone else installed a handler meanwhile: theirs wins */
    if (cur != on_xerror) p_XSetErrorHandler(cur);
    return g_xerr;
}

PrivDpy *priv_dpy(Display *app) {
    if (!have.x11) return NULL;
    const char *name = p_XDisplayString(app);
    if (!name) return NULL;
    for (int i = 0; i < g_ndpys; i++)
        if (strcmp(g_dpys[i].name, name) == 0) return &g_dpys[i];
    if (g_ndpys == MAX_DPY) return NULL;
    PrivDpy *pd = &g_dpys[g_ndpys];
    memset(pd, 0, sizeof(*pd));
    pd->name = strdup(name);
    pd->dpy = pd->name ? p_XOpenDisplay(name) : NULL;
    if (!pd->dpy) {
        logmsg("cannot open a connection to X display %s", name);
        free(pd->name);
        return NULL;
    }
    g_ndpys++;
    int ev, er;
    if (!opt.no_damage && have.damage && p_XFixesQueryExtension(pd->dpy, &ev, &er) &&
        p_XDamageQueryExtension(pd->dpy, &ev, &er)) {
        pd->region = p_XFixesCreateRegion(pd->dpy, NULL, 0);
        pd->has_damage = pd->region != 0;
    }
    return pd;
}

Damage damage_create(PrivDpy *pd, Pixmap pm) {
    if (!pd->has_damage) return 0;
    guard_begin();
    Damage dmg = p_XDamageCreate(pd->dpy, pm, XDamageReportNonEmpty);
    return guard_end(pd) ? 0 : dmg;
}

void damage_destroy(PrivDpy *pd, Damage dmg) {
    if (!dmg) return;
    guard_begin();      /* the server may already have freed it with the pixmap */
    p_XDamageDestroy(pd->dpy, dmg);
    guard_end(pd);
}

int damage_take(PrivDpy *pd, Damage dmg) {
    if (!dmg) return 1;
    XEvent ev;
    while (p_XPending(pd->dpy) > 0) p_XNextEvent(pd->dpy, &ev);
    guard_begin();
    p_XDamageSubtract(pd->dpy, dmg, None, pd->region);
    int n = 0;
    XRectangle *rects = p_XFixesFetchRegion(pd->dpy, pd->region, &n);
    int err = guard_end(pd);
    if (rects) p_XFree(rects);
    return err || n > 0;
}

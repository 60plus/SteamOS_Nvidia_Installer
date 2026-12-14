#pragma once
#include <stdint.h>

/* One state per rendering thread. These integer identities are never used
 * as pointers. The live swap and current context supply the real handles. */
enum ResizeStage { RESIZE_IDLE, RESIZE_OWNER, RESIZE_OTHER, RESIZE_RESTORED };
typedef struct {
    uintptr_t owner, other, ctx;
    unsigned long window, base;
    enum ResizeStage stage;
    double since;
} ResizeState;

static void resize_bind(ResizeState *s, uintptr_t display, uintptr_t ctx,
                        unsigned long draw, unsigned long read,
                        unsigned long base, unsigned long mask, double now) {
    if (!display || !ctx || !draw || draw != read || !base || !mask) {
        s->stage = RESIZE_IDLE;
    } else if ((draw & ~mask) == base) {
        *s = (ResizeState){ .owner = display, .ctx = ctx, .window = draw,
                            .base = base, .stage = RESIZE_OWNER, .since = now };
    } else if (s->owner != display && s->ctx == ctx && s->window == draw &&
               ((s->stage == RESIZE_OWNER && now >= s->since && now - s->since <= 10.) ||
                (s->stage == RESIZE_RESTORED && s->other == display))) {
        /* After a successful correction only a new, explicit bind on the
         * same secondary connection can re-arm the same window. */
        s->other = display;
        s->stage = RESIZE_OTHER;
        s->since = now;
    } else {
        s->stage = RESIZE_IDLE;
    }
}

static int resize_take(ResizeState *s, uintptr_t swap, uintptr_t current, uintptr_t ctx,
                       unsigned long draw, unsigned long read, unsigned long target,
                       unsigned long base, int locked, double now) {
    if (s->stage != RESIZE_OTHER) return 0;
    s->stage = RESIZE_IDLE;
    return locked && s->owner == swap && s->other == current && s->ctx == ctx &&
           s->window == target && s->base == base && target == draw && target == read &&
           now >= s->since && now - s->since <= 10.;
}

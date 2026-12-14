/* Build and run without GLX or a live X server. */
#include <assert.h>
#include <stdio.h>
#include "../../third_party/steam-nvtfp/src/resize-policy.h"

int main(void) {
    const unsigned long w = 0x4200028, b = 0x4200000, a = 0x6600000, m = 0x1fffff;
    ResizeState s = {0};
#define TAKE(s) resize_take(&s,2,1,7,w,w,w,b,1,1.1)
    assert(!TAKE(s));
    resize_bind(&s, 2, 7, w, w, b, m, 1.);
    ResizeState owner = s;
    resize_bind(&s, 1, 7, w, w, a, m, 1.05);
    assert(s.stage == RESIZE_OTHER);
    ResizeState waiting = s;
    assert(TAKE(s) && !TAKE(s));
    for (int i = 0; i < 10; ++i) {
        ResizeState f = waiting;
        assert(!resize_take(&f, i == 0 ? 1 : 2, i == 1 ? 2 : 1, i == 2 ? 8 : 7,
                            i == 3 ? 0 : w, i == 4 ? 0 : w, i == 5 ? w + 1 : w,
                            i == 6 ? a : b, i != 7, i == 8 ? 11.2 : i == 9 ? .9 : 1.1));
        assert(!TAKE(f));
    }
    for (int i = 0; i < 9; ++i) {
        ResizeState f = owner;
        resize_bind(&f, i == 0 ? 2 : 1, i == 1 ? 8 : 7, i == 2 ? w + 1 : w,
                    i == 3 ? 0 : w, i == 4 ? 0 : a, i == 5 ? 0 : m,
                    i == 6 ? 20. : i == 7 ? .9 : 1.05);
        if (i == 8) resize_bind(&f, 0, 0, 0, 0, 0, 0, 1.08);
        assert(!TAKE(f));
    }
    s.stage = RESIZE_RESTORED;
    assert(!TAKE(s));
    ResizeState foreign = s;
    resize_bind(&foreign, 3, 7, w, w, a, m, 50.);
    assert(foreign.stage == RESIZE_IDLE);
    resize_bind(&s, 1, 7, w, w, a, m, 50.);
    assert(resize_take(&s, 2, 1, 7, w, w, w, b, 1, 50.1));
    assert(!resize_take(&s, 2, 1, 7, w, w, w, b, 1, 50.2));
    puts("PASS GLX window ownership, rebind, time, locks and isolation");
    return 0;
}

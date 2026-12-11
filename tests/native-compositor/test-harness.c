/*
 * Functional test for steamwebhelper-nv-tfp-vk.so. Build it as a binary named
 * "steamwebhelper" and run it with the shim preloaded (see "make test").
 * Draws into an X pixmap, binds it through the emulated
 * GLX_EXT_texture_from_pixmap and reads the texture back.
 */
#include <X11/Xlib.h>
#include <GL/gl.h>
#include <GL/glx.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <string.h>
typedef GLXPixmap (*CreateFn)(Display*, GLXFBConfig, Pixmap, const int*);
typedef void (*BindFn)(Display*, GLXDrawable, int, const int*);
typedef void (*DestroyFn)(Display*, GLXPixmap);
static Display *d; static Pixmap pm; static GC gc; static unsigned char buf[64*64*4];
static void fill(unsigned long color, int x, int y, int w, int h) { XSetForeground(d, gc, color); XFillRectangle(d, pm, gc, x, y, w, h); XSync(d, False); }
static unsigned px(int x, int y) { glGetTexImage(GL_TEXTURE_2D, 0, GL_BGRA, GL_UNSIGNED_BYTE, buf); unsigned char *p = buf + (y*64+x)*4; return (p[2]<<16)|(p[1]<<8)|p[0]; }
int main(void) {
  d = XOpenDisplay(NULL); if (!d) { puts("no display"); return 1; }
  int att[] = {GLX_RGBA, GLX_DOUBLEBUFFER, None};
  XVisualInfo *vi = glXChooseVisual(d, DefaultScreen(d), att);
  XSetWindowAttributes swa = {0}; swa.colormap = XCreateColormap(d, RootWindow(d, vi->screen), vi->visual, AllocNone);
  Window win = XCreateWindow(d, RootWindow(d, vi->screen), 0, 0, 64, 64, 0, vi->depth, InputOutput, vi->visual, CWColormap, &swa);
  GLXContext ctx = glXCreateContext(d, vi, NULL, True); glXMakeCurrent(d, win, ctx);
  printf("GL: %s | TFP extension advertised: %s\n", glGetString(GL_RENDERER), strstr(glXQueryExtensionsString(d, 0), "texture_from_pixmap") ? "yes" : "no");
  pm = XCreatePixmap(d, RootWindow(d, 0), 64, 64, DefaultDepth(d, 0)); gc = XCreateGC(d, pm, 0, NULL);
  CreateFn create = (CreateFn)glXGetProcAddressARB((const GLubyte*)"glXCreatePixmap");
  BindFn bind = (BindFn)glXGetProcAddressARB((const GLubyte*)"glXBindTexImageEXT");
  DestroyFn destroy = (DestroyFn)glXGetProcAddressARB((const GLubyte*)"glXDestroyPixmap");
  GLuint tex; glGenTextures(1, &tex); glBindTexture(GL_TEXTURE_2D, tex);
  int ok = 1;
  fill(0xFF0000, 0, 0, 64, 64);
  GLXPixmap gp = create(d, NULL, pm, NULL); printf("fake glxpixmap: 0x%lx\n", gp);
  bind(d, gp, 0, NULL); printf("1) solid red         -> (0,0)=%06x\n", px(0,0)); ok &= px(0,0)==0xFF0000;
  fill(0x0000FF, 10, 10, 5, 5);
  bind(d, gp, 0, NULL); printf("2) blue square       -> (12,12)=%06x (0,0)=%06x\n", px(12,12), px(0,0)); ok &= px(12,12)==0x0000FF && px(0,0)==0xFF0000;
  fill(0x00FF00, 40, 50, 20, 3);
  bind(d, gp, 0, NULL); printf("3) green line        -> (45,51)=%06x (12,12)=%06x\n", px(45,51), px(12,12)); ok &= px(45,51)==0x00FF00 && px(12,12)==0x0000FF;
  /* second pixmap into the SAME texture: must force a full copy */
  Pixmap pm2 = XCreatePixmap(d, RootWindow(d, 0), 64, 64, DefaultDepth(d, 0)); Pixmap save = pm; pm = pm2; fill(0xFFFF00, 0, 0, 64, 64); pm = save;
  GLXPixmap gp2 = create(d, NULL, pm2, NULL);
  bind(d, gp2, 0, NULL); printf("4) other pixmap      -> (45,51)=%06x (expected ffff00)\n", px(45,51)); ok &= px(45,51)==0xFFFF00;
  bind(d, gp, 0, NULL); printf("5) back to the first -> (45,51)=%06x (expected 00ff00)\n", px(45,51)); ok &= px(45,51)==0x00FF00;
  for (int i = 0; i < 700; i++) { bind(d, gp, 0, NULL); usleep(9000); }   /* ~6 s with no changes */
  destroy(d, gp); destroy(d, gp2);
  printf("RESULT: %s\n", ok ? "OK" : "FAILED"); return !ok;
}

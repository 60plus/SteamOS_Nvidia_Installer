/*
 * nvtfp-helper.c - GPU copy helper for steamwebhelper-nv-tfp-vk.so
 *
 * NVIDIA's GLX and EGL cannot both be current inside one process, and Vulkan
 * cannot import Xwayland's compressed pixmaps; only EGL can. So the heavy
 * lifting happens here, in a separate process started by the shim:
 *
 *   SETUP: receives a pixmap dma-buf, imports it with EGL, allocates an RGBA8
 *          image with Vulkan, imports it into the EGL context and sends back
 *          an opaque fd of that memory (Steam imports it into its GLX context).
 *   COPY:  waits for pending writes on the dma-buf, blits pixmap -> shared
 *          image on the GPU, glFinish, replies.
 *   FREE:  releases everything for one id.
 *
 * Protocol: SOCK_SEQPACKET on fd 3, fixed-size messages, fds via SCM_RIGHTS.
 * The helper exits when the socket closes (Steam's webhelper exited). It must
 * not use PR_SET_PDEATHSIG: that fires when the *thread* that started it exits.
 */
#define _GNU_SOURCE
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GL/gl.h>
#include <GL/glext.h>
#include <errno.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <vulkan/vulkan.h>

#include "nvtfp-proto.h"

static uint8_t gpu_uuid[NVTFP_UUID_SIZE];   /* the GPU used by both EGL and Vulkan */

static void logm(const char *m) { fprintf(stderr, "[nvtfp-helper] %s\n", m); }

/* ---------- Vulkan allocator (after egl_init, which picks the GPU) ---------- */
static VkInstance vi; static VkPhysicalDevice vpd; static VkDevice vd;
static PFN_vkGetMemoryFdKHR p_vkGetMemoryFdKHR;

static int vk_init(void) {
    VkApplicationInfo app = { .sType = VK_STRUCTURE_TYPE_APPLICATION_INFO, .pApplicationName = "nvtfp-helper",
        .apiVersion = VK_API_VERSION_1_2 };
    VkInstanceCreateInfo ici = { .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &app };
    if (vkCreateInstance(&ici, NULL, &vi) != VK_SUCCESS) return 0;
    uint32_t n = 8; VkPhysicalDevice pds[8];
    if (vkEnumeratePhysicalDevices(vi, &n, pds) < 0) return 0;
    for (uint32_t i = 0; i < n && !vpd; i++) {
        VkPhysicalDeviceIDProperties id = { .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_ID_PROPERTIES };
        VkPhysicalDeviceProperties2 pr = { .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2, .pNext = &id };
        vkGetPhysicalDeviceProperties2(pds[i], &pr);
        if (memcmp(id.deviceUUID, gpu_uuid, NVTFP_UUID_SIZE) == 0) vpd = pds[i];
    }
    if (!vpd) { logm("no Vulkan device matches the EGL one"); return 0; }
    float prio = 1.0f;
    VkDeviceQueueCreateInfo qci = { .sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO,
        .queueFamilyIndex = 0, .queueCount = 1, .pQueuePriorities = &prio };
    const char *ext[] = { "VK_KHR_external_memory_fd" };
    VkDeviceCreateInfo dci = { .sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO, .queueCreateInfoCount = 1,
        .pQueueCreateInfos = &qci, .enabledExtensionCount = 1, .ppEnabledExtensionNames = ext };
    if (vkCreateDevice(vpd, &dci, NULL, &vd) != VK_SUCCESS) return 0;
    p_vkGetMemoryFdKHR = (PFN_vkGetMemoryFdKHR)vkGetDeviceProcAddr(vd, "vkGetMemoryFdKHR");
    return p_vkGetMemoryFdKHR != NULL;
}

/* ---------- EGL / GL ---------- */
static EGLDisplay ed; static EGLContext ec;
static PFNGLEGLIMAGETARGETTEXTURE2DOESPROC p_glEGLImageTargetTexture2DOES;
static PFNGLCREATEMEMORYOBJECTSEXTPROC p_glCreateMemoryObjectsEXT;
static PFNGLDELETEMEMORYOBJECTSEXTPROC p_glDeleteMemoryObjectsEXT;
static PFNGLMEMORYOBJECTPARAMETERIVEXTPROC p_glMemoryObjectParameterivEXT;
static PFNGLIMPORTMEMORYFDEXTPROC p_glImportMemoryFdEXT;
static PFNGLTEXSTORAGEMEM2DEXTPROC p_glTexStorageMem2DEXT;
static PFNGLGENFRAMEBUFFERSPROC p_glGenFramebuffers;
static PFNGLDELETEFRAMEBUFFERSPROC p_glDeleteFramebuffers;
static PFNGLBINDFRAMEBUFFERPROC p_glBindFramebuffer;
static PFNGLFRAMEBUFFERTEXTURE2DPROC p_glFramebufferTexture2D;
static PFNGLCHECKFRAMEBUFFERSTATUSPROC p_glCheckFramebufferStatus;
static PFNGLBLITFRAMEBUFFERPROC p_glBlitFramebuffer;

#define LGL(n) do { p_##n = (void*)eglGetProcAddress(#n); if (!p_##n) { logm("missing " #n); return 0; } } while (0)
/* Does the current context run on the GPU Steam uses? Stores its UUID. */
static int right_gpu(void) {
    PFNGLGETUNSIGNEDBYTEI_VEXTPROC get = (void *)eglGetProcAddress("glGetUnsignedBytei_vEXT");
    if (!get) return 0;
    get(GL_DEVICE_UUID_EXT, 0, gpu_uuid);
    const char *want = getenv(NVTFP_UUID_ENV);
    if (!want || strlen(want) != 2 * NVTFP_UUID_SIZE) return 1;
    char hex[2 * NVTFP_UUID_SIZE + 1];
    for (int i = 0; i < NVTFP_UUID_SIZE; i++) sprintf(hex + 2 * i, "%02x", gpu_uuid[i]);
    return strcmp(hex, want) == 0;
}

static int egl_init(void) {
    PFNEGLQUERYDEVICESEXTPROC qd = (void*)eglGetProcAddress("eglQueryDevicesEXT");
    if (!qd) return 0;
    EGLDeviceEXT devs[8]; EGLint nd = 0;
    if (!qd(8, devs, &nd) || nd < 1) return 0;
    for (int i = 0; i < nd; i++) {
        EGLDisplay d = eglGetPlatformDisplay(EGL_PLATFORM_DEVICE_EXT, devs[i], NULL);
        EGLint ma, mi;
        if (!d || !eglInitialize(d, &ma, &mi)) continue;
        const char *vendor = eglQueryString(d, EGL_VENDOR);
        if (!vendor || !strstr(vendor, "NVIDIA")) continue;
        eglBindAPI(EGL_OPENGL_API);
        EGLContext c = eglCreateContext(d, EGL_NO_CONFIG_KHR, EGL_NO_CONTEXT, (EGLint[]){ EGL_NONE });
        if (!c) continue;
        if (eglMakeCurrent(d, EGL_NO_SURFACE, EGL_NO_SURFACE, c) && right_gpu()) { ed = d; ec = c; break; }
        eglMakeCurrent(d, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT);
        eglDestroyContext(d, c);
    }
    if (!ec) return 0;
    LGL(glEGLImageTargetTexture2DOES); LGL(glCreateMemoryObjectsEXT); LGL(glDeleteMemoryObjectsEXT);
    LGL(glMemoryObjectParameterivEXT); LGL(glImportMemoryFdEXT); LGL(glTexStorageMem2DEXT);
    LGL(glGenFramebuffers); LGL(glDeleteFramebuffers); LGL(glBindFramebuffer);
    LGL(glFramebufferTexture2D); LGL(glCheckFramebufferStatus); LGL(glBlitFramebuffer);
    return 1;
}

/* ---------- per-pixmap objects ---------- */
typedef struct {
    int used; uint32_t id; unsigned w, h; int dmabuf_fd;
    EGLImage img; GLuint src_tex, dst_tex, mem, fbo[2];
    VkImage vimg; VkDeviceMemory vmem;
} Obj;
#define MAX_OBJ 256
static Obj objs[MAX_OBJ];

static Obj *find(uint32_t id) {
    for (int i = 0; i < MAX_OBJ; i++) if (objs[i].used && objs[i].id == id) return &objs[i];
    return NULL;
}

static void obj_free(Obj *o) {
    if (o->fbo[0] || o->fbo[1]) p_glDeleteFramebuffers(2, o->fbo);
    if (o->src_tex) glDeleteTextures(1, &o->src_tex);
    if (o->dst_tex) glDeleteTextures(1, &o->dst_tex);
    if (o->mem) p_glDeleteMemoryObjectsEXT(1, &o->mem);
    if (o->img) eglDestroyImage(ed, o->img);
    glFinish();
    if (o->vimg) vkDestroyImage(vd, o->vimg, NULL);
    if (o->vmem) vkFreeMemory(vd, o->vmem, NULL);
    if (o->dmabuf_fd >= 0) close(o->dmabuf_fd);
    memset(o, 0, sizeof(*o));
    o->dmabuf_fd = -1;
}

/* returns fd for the client (>=0) or -1 */
static int obj_setup(const NvtfpReq *q, int dmabuf_fd, uint64_t *size_out) {
    Obj *o = find(q->id);
    if (o) obj_free(o);
    for (int i = 0; i < MAX_OBJ && !o; i++) if (!objs[i].used) o = &objs[i];
    if (!o) { close(dmabuf_fd); return -1; }
    memset(o, 0, sizeof(*o));
    o->used = 1; o->id = q->id; o->w = q->w; o->h = q->h; o->dmabuf_fd = dmabuf_fd;

    uint32_t fourcc = q->depth == 32 ? 0x34325241 /* AR24 */ : q->depth == 30 ? 0x30335258 /* XR30 */ : 0x34325258 /* XR24 */;
    EGLAttrib at[] = {
        EGL_WIDTH, q->w, EGL_HEIGHT, q->h,
        EGL_LINUX_DRM_FOURCC_EXT, fourcc,
        EGL_DMA_BUF_PLANE0_FD_EXT, dmabuf_fd, EGL_DMA_BUF_PLANE0_OFFSET_EXT, q->offset,
        EGL_DMA_BUF_PLANE0_PITCH_EXT, q->stride,
        EGL_DMA_BUF_PLANE0_MODIFIER_LO_EXT, (EGLAttrib)(q->modifier & 0xffffffffu),
        EGL_DMA_BUF_PLANE0_MODIFIER_HI_EXT, (EGLAttrib)(q->modifier >> 32),
        EGL_NONE };
    o->img = eglCreateImage(ed, EGL_NO_CONTEXT, EGL_LINUX_DMA_BUF_EXT, NULL, at);
    if (!o->img) { logm("dma-buf import failed"); goto fail; }

    VkExternalMemoryImageCreateInfo ext = { .sType = VK_STRUCTURE_TYPE_EXTERNAL_MEMORY_IMAGE_CREATE_INFO,
        .handleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_OPAQUE_FD_BIT };
    VkImageCreateInfo ic = { .sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO, .pNext = &ext,
        .imageType = VK_IMAGE_TYPE_2D, .format = VK_FORMAT_R8G8B8A8_UNORM, .extent = { q->w, q->h, 1 },
        .mipLevels = 1, .arrayLayers = 1, .samples = VK_SAMPLE_COUNT_1_BIT, .tiling = VK_IMAGE_TILING_OPTIMAL,
        .usage = VK_IMAGE_USAGE_TRANSFER_DST_BIT | VK_IMAGE_USAGE_TRANSFER_SRC_BIT |
                 VK_IMAGE_USAGE_SAMPLED_BIT | VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT,
        .sharingMode = VK_SHARING_MODE_EXCLUSIVE, .initialLayout = VK_IMAGE_LAYOUT_UNDEFINED };
    if (vkCreateImage(vd, &ic, NULL, &o->vimg) != VK_SUCCESS) goto fail;
    VkMemoryRequirements req; vkGetImageMemoryRequirements(vd, o->vimg, &req);
    VkPhysicalDeviceMemoryProperties mp; vkGetPhysicalDeviceMemoryProperties(vpd, &mp);
    int mt = -1;
    for (uint32_t i = 0; i < mp.memoryTypeCount && mt < 0; i++)
        if ((req.memoryTypeBits & (1u << i)) && (mp.memoryTypes[i].propertyFlags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT))
            mt = (int)i;
    if (mt < 0) goto fail;
    VkMemoryDedicatedAllocateInfo ded = { .sType = VK_STRUCTURE_TYPE_MEMORY_DEDICATED_ALLOCATE_INFO, .image = o->vimg };
    VkExportMemoryAllocateInfo ex = { .sType = VK_STRUCTURE_TYPE_EXPORT_MEMORY_ALLOCATE_INFO, .pNext = &ded,
        .handleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_OPAQUE_FD_BIT };
    VkMemoryAllocateInfo ai = { .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO, .pNext = &ex,
        .allocationSize = req.size, .memoryTypeIndex = (uint32_t)mt };
    if (vkAllocateMemory(vd, &ai, NULL, &o->vmem) != VK_SUCCESS) goto fail;
    if (vkBindImageMemory(vd, o->vimg, o->vmem, 0) != VK_SUCCESS) goto fail;
    VkMemoryGetFdInfoKHR gfi = { .sType = VK_STRUCTURE_TYPE_MEMORY_GET_FD_INFO_KHR, .memory = o->vmem,
        .handleType = VK_EXTERNAL_MEMORY_HANDLE_TYPE_OPAQUE_FD_BIT };
    int fd_own = -1, fd_client = -1;
    if (p_vkGetMemoryFdKHR(vd, &gfi, &fd_own) != VK_SUCCESS) goto fail;
    if (p_vkGetMemoryFdKHR(vd, &gfi, &fd_client) != VK_SUCCESS) { close(fd_own); goto fail; }

    while (glGetError() != GL_NO_ERROR) { }
    glGenTextures(1, &o->src_tex);
    glBindTexture(GL_TEXTURE_2D, o->src_tex);
    p_glEGLImageTargetTexture2DOES(GL_TEXTURE_2D, o->img);
    p_glCreateMemoryObjectsEXT(1, &o->mem);
    GLint dedicated = GL_TRUE;
    p_glMemoryObjectParameterivEXT(o->mem, GL_DEDICATED_MEMORY_OBJECT_EXT, &dedicated);
    p_glImportMemoryFdEXT(o->mem, req.size, GL_HANDLE_TYPE_OPAQUE_FD_EXT, fd_own);
    if (glGetError() != GL_NO_ERROR) { logm("memory import failed"); close(fd_own); close(fd_client); goto fail; }
    glGenTextures(1, &o->dst_tex);
    glBindTexture(GL_TEXTURE_2D, o->dst_tex);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_TILING_EXT, GL_OPTIMAL_TILING_EXT);
    p_glTexStorageMem2DEXT(GL_TEXTURE_2D, 1, GL_RGBA8, q->w, q->h, o->mem, 0);
    glBindTexture(GL_TEXTURE_2D, 0);
    p_glGenFramebuffers(2, o->fbo);
    p_glBindFramebuffer(GL_READ_FRAMEBUFFER, o->fbo[0]);
    p_glFramebufferTexture2D(GL_READ_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, o->src_tex, 0);
    p_glBindFramebuffer(GL_DRAW_FRAMEBUFFER, o->fbo[1]);
    p_glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, o->dst_tex, 0);
    int ok = p_glCheckFramebufferStatus(GL_READ_FRAMEBUFFER) == GL_FRAMEBUFFER_COMPLETE &&
             p_glCheckFramebufferStatus(GL_DRAW_FRAMEBUFFER) == GL_FRAMEBUFFER_COMPLETE;
    p_glBindFramebuffer(GL_FRAMEBUFFER, 0);
    if (!ok || glGetError() != GL_NO_ERROR) { logm("GL setup failed"); close(fd_client); goto fail; }
    *size_out = req.size;
    return fd_client;
fail:
    obj_free(o);
    return -1;
}

static int obj_copy(uint32_t id, int32_t *late) {
    static int debug = -1;
    if (debug < 0) { const char *v = getenv("NVTFP_DEBUG"); debug = v && *v && strcmp(v, "0") != 0; }
    Obj *o = find(id);
    if (!o) return 0;
    struct pollfd pfd = { .fd = o->dmabuf_fd, .events = POLLIN };
    *late = poll(&pfd, 1, 50) == 0;   /* wait (bounded) for Xwayland's pending GPU writes */
    p_glBindFramebuffer(GL_READ_FRAMEBUFFER, o->fbo[0]);
    p_glBindFramebuffer(GL_DRAW_FRAMEBUFFER, o->fbo[1]);
    p_glBlitFramebuffer(0, 0, o->w, o->h, 0, 0, o->w, o->h, GL_COLOR_BUFFER_BIT, GL_NEAREST);
    if (debug) {
        unsigned char a[4] = {0}, b[4] = {0};
        p_glBindFramebuffer(GL_READ_FRAMEBUFFER, o->fbo[0]);
        glReadPixels(0, 0, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, a);
        p_glBindFramebuffer(GL_READ_FRAMEBUFFER, o->fbo[1]);
        glReadPixels(0, 0, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, b);
        fprintf(stderr, "[nvtfp-helper] copy id=%x src(0,0)=%02x%02x%02x%02x dst(0,0)=%02x%02x%02x%02x err=0x%x\n",
                o->id, a[0], a[1], a[2], a[3], b[0], b[1], b[2], b[3], glGetError());
    }
    p_glBindFramebuffer(GL_FRAMEBUFFER, 0);
    glFinish();
    return glGetError() == GL_NO_ERROR;
}

/* ---------- main loop ---------- */
static void reply(const NvtfpRep *r, int fd) {
    nvtfp_send(NVTFP_SOCK_FD, r, sizeof(*r), fd);
    if (fd >= 0) close(fd);
}

int main(void) {
    /* Drop whatever else the web helper left open across exec. */
    syscall(SYS_close_range, NVTFP_SOCK_FD + 1, ~0U, 0);
    for (int i = 0; i < MAX_OBJ; i++) objs[i].dmabuf_fd = -1;
    NvtfpRep hello = { .ok = egl_init() && vk_init(), .size = NVTFP_PROTO_VERSION };
    if (!hello.ok) logm("init failed (EGL or Vulkan)");
    reply(&hello, -1);
    if (!hello.ok) return 1;
    NvtfpReq q;
    int fd;
    while (nvtfp_recv(NVTFP_SOCK_FD, &q, sizeof(q), &fd)) {
        NvtfpRep r = { 0 };
        int out = -1;
        if (q.op == NVTFP_OP_SETUP && fd >= 0) {
            out = obj_setup(&q, fd, &r.size);   /* takes the fd */
            fd = -1;
            r.ok = out >= 0;
        } else if (q.op == NVTFP_OP_COPY) {
            r.ok = obj_copy(q.id, &r.late);
        } else if (q.op == NVTFP_OP_FREE) {
            Obj *o = find(q.id);
            if (o) obj_free(o);
            r.ok = 1;
        }
        if (fd >= 0) close(fd);
        reply(&r, out);
    }
    return 0;
}

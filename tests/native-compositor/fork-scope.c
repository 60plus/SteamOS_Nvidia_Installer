#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

typedef const char *(*Query)(void *, int);
static int advertised(void) {
    Query query = (Query)dlsym(RTLD_DEFAULT, "glXQueryExtensionsString");
    return query && strstr(query(NULL, 0), "GLX_EXT_texture_from_pixmap") != NULL;
}
int main(void) {
    if (!advertised()) return 1;
    pid_t child = fork();
    if (child < 0) return 2;
    if (!child) _exit(advertised() ? 3 : 0);
    int status;
    if (waitpid(child, &status, 0) != child || !WIFEXITED(status) || WEXITSTATUS(status)) return 4;
    if (!advertised()) return 5;
    puts("PASS: main WebHelper interception does not activate in a forked child");
    return 0;
}

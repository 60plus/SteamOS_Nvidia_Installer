#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/wait.h>

int main(int argc, char **argv) {
    int loaded = 0;
    char line[4096];
    FILE *maps = fopen("/proc/self/maps", "r");
    if (!maps) return 10;
    while (fgets(line, sizeof(line), maps))
        if (strstr(line, "steamwebhelper-nv-tfp-vk.so")) loaded = 1;
    fclose(maps);
    if (getenv("NVTFP_SAVED_PRELOAD")) return 11;
    if (getenv("LD_PRELOAD") && strstr(getenv("LD_PRELOAD"), "steamwebhelper-nv-tfp-vk.so")) return 12;
    if (argc > 1 && !strcmp(argv[1], "--type=gpu-process")) {
        printf("Child exec: shim_loaded=%d\n", loaded);
        return loaded ? 13 : 0;
    }
    if (!loaded) return 14;
    pid_t child = fork();
    if (child < 0) return 15;
    if (!child) {
        execl(argv[0], argv[0], "--type=gpu-process", NULL);
        _exit(16);
    }
    int status;
    if (waitpid(child, &status, 0) < 0) return 17;
    if (!WIFEXITED(status) || WEXITSTATUS(status)) return 18;
    puts("PASS: preload restored and child exec did not inherit test library");
    return 0;
}

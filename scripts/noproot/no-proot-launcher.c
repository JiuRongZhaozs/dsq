// no-proot-launcher.c — 静态中转程序，替代 proot 启动链的入口
// 用法：launcher <runner> <ld> <hook> <glibc_dir> <rootfs> <runtime> [runtime_args...]
// 作用：ProcessBuilder 无法设 argv[0]，这里用 execve 把 argv[0] 设成 ld 再 exec runner，
//       完成 runner → 补丁后 ld → hook → runtime 的 no-PRoot 启动链。
#include <unistd.h>
#include <stdlib.h>
#include <string.h>

int main(int argc, char **argv, char **envp) {
    if (argc < 7) { write(2, "usage: launcher <runner> <ld> <hook> <glibc> <rootfs> <runtime> [args...]\n", 75); return 127; }
    const char *runner = argv[1];
    const char *ld     = argv[2];
    const char *hook   = argv[3];
    const char *glibc  = argv[4];
    const char *rootfs = argv[5];
    const char *rt     = argv[6];

    // 构造 new_argv = [ld, --preload hook, --library-path glibc, --argv0 rt, rt, args...]
    int nargs = argc - 6;  // runtime 及之后
    char **na = calloc((size_t)(6 + nargs + 1), sizeof(char *));
    int i = 0;
    na[i++] = (char *)ld;
    na[i++] = "--preload";  na[i++] = (char *)hook;
    na[i++] = "--library-path"; na[i++] = (char *)glibc;
    na[i++] = "--argv0";    na[i++] = (char *)rt;
    for (int k = 0; k < nargs; k++) na[i++] = argv[6 + k];
    na[i] = NULL;

    setenv("CORTEX_EXEC_BIN", ld, 1);
    setenv("CORTEX_ROOT", rootfs, 1);
    setenv("CORTEX_EXEC_RUNNER", runner, 1);
    setenv("LD_PRELOAD", hook, 1);
    setenv("GLIBC_TUNABLES", "glibc.pthread.rseq=0", 1);

    execve(runner, na, envp);
    write(2, "launcher: execve runner failed\n", 32);
    return 126;
}

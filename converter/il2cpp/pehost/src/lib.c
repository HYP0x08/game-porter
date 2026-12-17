// arm64 GameAssembly.dylib (Route 2A M3b): the Mac UnityPlayer loads this library in place of the Mac build's
// GameAssembly.dylib and calls its il2cpp_* exports (gen/api_exports.c, written by tools/gen_api.py). Each export runs
// the Windows GameAssembly.dll's export of the same name as lifted code; the DLL's machine code never runs.
//
// The DLL is GameAssembly.dll next to this library (PEHOST_DLL overrides). It is mapped, bound and started (DllMain)
// on the first il2cpp_* call, on the player's thread that makes it.
//
// Threads. Every player thread that calls in is adopted on its first call: a TEB, a cpu_t, a thread record the
// collector can suspend. Its guest stack is carved from its own native stack: at the outermost call the guest stack
// takes the next 2 MB (at most half of what is left) below the player's frames, and the lifted code's host frames run
// below that (ph_run_below). The thread's stack is one range again, as on Windows: the collector scanning a suspended
// thread from its host sp to the native stack top covers the lifted frames, the guest frames and the player's own
// frames, where the player may hold managed objects.
//
//   PEHOST_DLL=path       the Windows DLL (default: GameAssembly.dll beside this library)
//   PEHOST_SYMBOLS=file   symbol map from tools/pdb_symbols.py, for reports
//   PEHOST_TRACE=1        log every stand-in call
#include "pehost.h"

#if PH_LIB
#include <dlfcn.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "api_index.h"

#define DLL_PROCESS_ATTACH 1
#define DLL_THREAD_ATTACH 2
#define DLL_THREAD_DETACH 3

extern const int ph_api_count;
extern const char *const ph_api_names[];
extern uint64_t ph_api_addr[];

extern void ph_threads_install_signals(void);
extern void ph_files_init(void);
extern void ph_vm_register_image(const ph_image *img);
extern void lift_init(void);
extern ph_thread *ph_adopt_thread(void);
extern bool ph_thread_is_foreign(ph_thread *t);
extern void ph_thread_native_stack(ph_thread *t, uint64_t *lo, uint64_t *hi);
extern void ph_foreign_thread_exit(ph_thread *t);
extern ph_teb *ph_thread_teb(ph_thread *t);
extern void ph_icall_register(const char *name, uint64_t fn);

// ---- running guest code on a player thread -------------------------------------------------------------------------
// void ph_run_below(uint64_t gap, void (*fn)(void *arg, uint64_t guest_top), void *arg): calls fn with sp moved gap
// bytes down; the gap (below a 256-byte red zone) is fn's guest stack, guest_top its top.
__asm__(".text\n.globl _ph_run_below\n.p2align 2\n_ph_run_below:\n"
        "  stp x29, x30, [sp, #-16]!\n"
        "  mov x29, sp\n"
        "  sub x9, sp, #256\n"
        "  and x9, x9, #0xfffffffffffffff0\n"
        "  sub x10, sp, x0\n"
        "  and x10, x10, #0xfffffffffffffff0\n"
        "  mov x11, x1\n"
        "  mov sp, x10\n"
        "  mov x0, x2\n"
        "  mov x1, x9\n"
        "  blr x11\n"
        "  mov sp, x29\n"
        "  ldp x29, x30, [sp], #16\n"
        "  ret\n");
extern void ph_run_below(uint64_t gap, void (*fn)(void *, uint64_t), void *arg);

#define GUEST_STACK_MAX (2u << 20)
#define HOST_RESERVE (256u << 10)  // left for the lifted frames at least

static __thread int entries;  // host -> guest calls in progress on this thread
static pthread_key_t exit_key;

static uint64_t sp_now(void) {
    uint64_t sp;
    __asm__ volatile("mov %0, sp" : "=r"(sp));
    return sp;
}

static ph_thread *thread_self(void);

typedef struct {
    void (*fn)(void *);
    void *arg;
} job;

static void run_job(void *p, uint64_t guest_top) {
    job *j = p;
    ph_cpu_self()->r[4] = guest_top;
    j->fn(j->arg);
}

// Runs fn where it can call DLL code (GCALL): on the thread's guest stack, carving one at the outermost call.
static void with_guest_stack(void (*fn)(void *), void *arg) {
    ph_thread *t = thread_self();
    if (entries++ || !ph_thread_is_foreign(t)) {  // nested (an icall calling back), or a thread the DLL created
        fn(arg);
    } else {
        uint64_t lo, hi, sp = sp_now();
        ph_thread_native_stack(t, &lo, &hi);
        uint64_t room = sp - lo, gap = room / 2 < GUEST_STACK_MAX ? room / 2 : GUEST_STACK_MAX;
        if (room < gap + HOST_RESERVE)
            ph_fatal("player thread has %llu KB of stack left: too little to run DLL code",
                     (unsigned long long)(room >> 10));
        job j = {fn, arg};
        ph_run_below(gap, run_job, &j);
    }
    entries--;
}

typedef struct {
    uint64_t fn;
    int n;
    const uint64_t *args;
    uint64_t ret;
} entry;

static void call_body(void *p) {
    entry *e = p;
    e->ret = ph_guest_call(e->fn, e->n, e->args);
}

// Calls DLL code from the player.
static uint64_t enter(uint64_t fn, int n, const uint64_t *args) {
    entry e = {fn, n, args, 0};
    with_guest_stack(call_body, &e);
    return e.ret;
}

// ---- startup -------------------------------------------------------------------------------------------------------
static pthread_once_t once = PTHREAD_ONCE_INIT;
static bool attached;
static char dll_path[PATH_MAX], exe_path[PATH_MAX];

typedef BOOL WINAPI (*dll_entry)(void *, DWORD, void *);

void ph_dll_notify(DWORD reason) {
    if (!attached) return;
    enter((uint64_t)(ph_game.base + ph_game.entry_rva), 3, (const uint64_t[]){(uint64_t)ph_game.base, reason, 0});
}

// A player thread ends: DllMain(THREAD_DETACH), then the FLS callbacks, as Windows does. il2cpp learns of the exit
// from them (a thread it attached signals its exit event, which il2cpp_shutdown waits for). This library's
// thread-locals may already be freed (dyld's destructor can run first): the TEB comes from the key's value.
static void thread_exit_body(void *p) {
    ph_dll_notify(DLL_THREAD_DETACH);
    ph_foreign_thread_exit(p);  // FLS callbacks, then the TEB is gone
}

static void on_thread_exit(void *p) {
    ph_thread *t = p;
    extern void ph_set_current_teb(ph_teb *teb);
    ph_set_current_teb(ph_thread_teb(t));
    with_guest_stack(thread_exit_body, t);
}

static ph_thread *thread_self(void) {
    ph_teb *teb = ph_current_teb();
    if (teb) return teb->thread;
    ph_thread *t = ph_adopt_thread();
    pthread_setspecific(exit_key, t);
    ph_dll_notify(DLL_THREAD_ATTACH);  // after DllMain(PROCESS_ATTACH): not for the first thread
    return t;
}

static void lib_init(void) {
    setvbuf(stderr, NULL, _IOLBF, 0);
    ph_trace = getenv("PEHOST_TRACE") != NULL;
    uint32_t size = sizeof exe_path;
    char raw[PATH_MAX];
    if (!_NSGetExecutablePath(raw, &size) && realpath(raw, exe_path)) ph_exe_path = exe_path;
    const char *dll = getenv("PEHOST_DLL");
    if (!dll) {
        Dl_info info;
        if (!dladdr((void *)lib_init, &info)) ph_fatal("cannot find GameAssembly.dylib's own path");
        snprintf(dll_path, sizeof dll_path, "%s", info.dli_fname);
        char *slash = strrchr(dll_path, '/');
        snprintf(slash ? slash + 1 : dll_path, sizeof dll_path - (size_t)(slash ? slash + 1 - dll_path : 0),
                 "GameAssembly.dll");
        dll = dll_path;
    }
    pthread_key_create(&exit_key, on_thread_exit);
    double t0 = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e6;
    ph_crash_install();
    ph_threads_install_signals();
    ph_files_init();
    ph_teb_global_init();
    ph_symbols_load(getenv("PEHOST_SYMBOLS"));
    if (!ph_load_pe(dll, &ph_game)) ph_fatal("cannot load %s", dll);
    ph_vm_register_image(&ph_game);
    lift_init();
    int missing = 0;
    for (int i = 0; i < ph_api_count; i++)
        if (!(ph_api_addr[i] = (uint64_t)ph_pe_export(&ph_game, ph_api_names[i]))) missing++;
    ph_thread *t = ph_adopt_thread();
    pthread_setspecific(exit_key, t);
    ph_log("GameAssembly.dylib: %s, %d of %d il2cpp exports (%d missing); DllMain(PROCESS_ATTACH)", dll,
           ph_api_count - missing, ph_api_count, missing);
    BOOL ok = (BOOL)enter((uint64_t)(ph_game.base + ph_game.entry_rva), 3,
                          (const uint64_t[]){(uint64_t)ph_game.base, DLL_PROCESS_ATTACH, 0});
    if (!ok) ph_fatal("DllMain(PROCESS_ATTACH) returned 0");
    attached = true;
    extern void lift_report(void);
    if (getenv("PEHOST_LIFT_REPORT")) atexit(lift_report);  // how much of the DLL the game ran
    ph_log("DllMain returned %d (%.0f ms)", ok, clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e6 - t0);
}

uint64_t ph_api(int i, int n, const uint64_t *args) {
    pthread_once(&once, lib_init);
    if (!ph_api_addr[i]) ph_fatal("the player called %s: GameAssembly.dll does not export it", ph_api_names[i]);
    if (ph_trace) ph_log("api %s(0x%llx, 0x%llx)", ph_api_names[i], n > 0 ? (unsigned long long)args[0] : 0,
                         n > 1 ? (unsigned long long)args[1] : 0);
    return enter(ph_api_addr[i], n, args);
}

// ---- exports written by hand -----------------------------------------------------------------------------------------
// Paths: il2cpp's Windows code joins and splits them with '\', so hand it "Z:\a\b" (the file stand-ins map it back).
static char *win_path(const char *mac) {
    if (!mac) return NULL;
    WCHAR *w = ph_mac_to_win_path(mac);
    char *u = ph_utf16_to_utf8(w, -1);
    free(w);
    return u;
}

static void path_api(int i, const char *path) {
    char *w = win_path(path);
    ph_api(i, 1, (const uint64_t[]){(uint64_t)w});
    free(w);  // il2cpp copies it
}

PH_EXPORT void il2cpp_set_data_dir(const char *p) { path_api(API_il2cpp_set_data_dir, p); }
PH_EXPORT void il2cpp_set_config_dir(const char *p) { path_api(API_il2cpp_set_config_dir, p); }
PH_EXPORT void il2cpp_set_temp_dir(const char *p) { path_api(API_il2cpp_set_temp_dir, p); }
PH_EXPORT void il2cpp_set_config(const char *exe) { path_api(API_il2cpp_set_config, exe); }

// The arguments stay as given (the game parses them; the file stand-ins accept Mac paths); basedir is a path.
PH_EXPORT void il2cpp_set_commandline_arguments(int argc, const char *const argv[], const char *basedir) {
    char *w = win_path(basedir);
    ph_api(API_il2cpp_set_commandline_arguments, 3, (const uint64_t[]){(uint64_t)argc, (uint64_t)argv, (uint64_t)w});
    free(w);
}

// The player registers its icalls (Mac functions): remembered by address, so a call from DLL code can be translated
// from the Windows calling convention with the method's signature (foreign.c).
PH_EXPORT void il2cpp_add_internal_call(const char *name, void *fn) {
    pthread_once(&once, lib_init);
    ph_icall_register(name, (uint64_t)fn);
    ph_api(API_il2cpp_add_internal_call, 2, (const uint64_t[]){(uint64_t)name, (uint64_t)fn});
}

// Mac's Il2CppNativeChar is UTF-8 (char*), Windows's is UTF-16 (WCHAR*). Forwarding the player's callback directly
// truncates UTF-16 library names at byte 1 and returns UTF-8 bytes that GameAssembly.dll reads as UTF-16; passing
// NULL leaves the Windows library name intact for Baselib_DynamicLibrary_OpenUtf16.
PH_EXPORT void il2cpp_set_find_plugin_callback(void *method) {
    (void)method;
    ph_api(API_il2cpp_set_find_plugin_callback, 1, (const uint64_t[]){0});
}
#endif  // PH_LIB

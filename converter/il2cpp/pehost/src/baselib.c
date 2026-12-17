// baselib.dll: Unity's platform layer as the Windows IL2CPP runtime imports it (12 imports, 2 of them data). Built on
// the same macOS primitives Unity's Mac baselib uses (os_sync_wait_on_address, CLOCK_UPTIME_RAW, sched_yield).
#include "pehost.h"

#if defined(__x86_64__)
#include <cpuid.h>
#endif
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define DLL "baselib.dll"
#define NS "@il2cpp_baselib@@"

extern bool ph_futex_wait(volatile uint32_t *addr, uint32_t expected, uint32_t timeout_ms);
extern void ph_futex_wake(volatile uint32_t *addr, bool all);
extern HMODULE ph_module_lookup(const char *name);
extern void *ph_module_proc(HMODULE h, const char *name);

// Baselib_ErrorState: sourceLocation (24 bytes), nativeErrorCode +24, extraInformation +32, code +40 (int32),
// nativeErrorCodeType +44 (u8), extraInformationType +45 (u8).
static void set_error(uint8_t *state, uint32_t code) {
    if (!state) return;
    uint32_t cur;
    memcpy(&cur, state + 40, 4);
    if (cur) return;
    memset(state, 0, 48);
    memcpy(state + 40, &code, 4);
}
#define FailedToOpenDynamicLibrary 0x06000000u
#define FunctionNotFound 0x06000001u

static const double tick_to_ns = 1.0;
PH_REGISTER(DLL, "?Baselib_Timer_TickToNanosecondsConversionFactor" NS "3NB", 0, &tick_to_ns)

static int32_t cpuid_array[4][4];
PH_REGISTER(DLL, "?Detail_Baselib_Cpu_FeatureData_CpuIdArray" NS "3QBUDetail_Baselib_Cpu_FeatureData_CpuId@1@B", 0,
            cpuid_array)

__attribute__((constructor)) static void fill_cpuid(void) {
    unsigned leaves[4] = {0, 1, 7, 0x80000001};
    for (int i = 0; i < 4; i++) {
        unsigned a = 0, b = 0, c = 0, d = 0;
#if PH_X86
        __cpuid_count(leaves[i], 0, a, b, c, d);
#else
        extern void ph_cpuid(uint32_t leaf, uint32_t sub, uint32_t out[4]);  // native.c: what lifted code supports
        uint32_t r[4];
        ph_cpuid(leaves[i], 0, r);
        a = r[0], b = r[1], c = r[2], d = r[3];
#endif
        cpuid_array[i][0] = (int32_t)a, cpuid_array[i][1] = (int32_t)b;
        cpuid_array[i][2] = (int32_t)c, cpuid_array[i][3] = (int32_t)d;
    }
}

WIN_AS(DLL, "?Baselib_Timer_GetHighPrecisionTimerTicks" NS "YA_KXZ", uint64_t, Baselib_Timer_GetHighPrecisionTimerTicks,
       void) {
    return clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
}

WIN_AS(DLL, "?Baselib_Thread_YieldExecution" NS "YAXXZ", void, Baselib_Thread_YieldExecution, void) { sched_yield(); }

WIN_AS(DLL, "?Baselib_Thread_GetCurrentThreadId" NS "YA_JXZ", intptr_t, Baselib_Thread_GetCurrentThreadId, void) {
    return (intptr_t)ph_current_thread_id();
}

WIN_AS(DLL, "?Baselib_SystemFutex_Wait" NS "YAXPEAHHI@Z", void, Baselib_SystemFutex_Wait, int32_t *addr,
       int32_t expected, uint32_t timeout_ms) {
    ph_futex_wait((volatile uint32_t *)addr, (uint32_t)expected, timeout_ms);
}

WIN_AS(DLL, "?Baselib_SystemFutex_Notify" NS "YAXPEAHIW4Baselib_WakeupFallbackStrategy@1@@Z", void,
       Baselib_SystemFutex_Notify, int32_t *addr, uint32_t count, int strategy) {
    (void)strategy;
    ph_futex_wake((volatile uint32_t *)addr, count > 1);
}

WIN_AS(DLL, "?Baselib_ErrorState_Explain" NS "YAIPEBUBaselib_ErrorState@1@QEADIW4Baselib_ErrorState_ExplainVerbosity@1@@Z",
       uint32_t, Baselib_ErrorState_Explain, const uint8_t *state, char *buf, uint32_t len, int verbosity) {
    (void)verbosity;
    uint32_t code = 0;
    if (state) memcpy(&code, state + 40, 4);
    int n = snprintf(buf, buf ? len : 0, "baselib error 0x%08x (pehost)", code);
    return (uint32_t)n + 1;
}

// Dynamic libraries: GameAssembly itself, the stand-in system DLLs and Steam (steam_api64: the app's Mac
// libsteam_api.dylib, steam.c) can be opened; other Windows plugin DLLs can't.
WIN_AS(DLL, "?Baselib_DynamicLibrary_OpenUtf16" NS "YA?AUBaselib_DynamicLibrary_Handle@1@PEBGPEAUBaselib_ErrorState@1@@Z",
       intptr_t, Baselib_DynamicLibrary_OpenUtf16, const WCHAR *path, uint8_t *state) {
    char *u = ph_utf16_to_utf8(path, -1);
    HMODULE h = path ? ph_module_lookup(u) : ph_fake_exe_base();
    ph_log("baselib: open library %s -> %s", u ? u : "(main program)", h ? "ok" : "not available");
    free(u);
    if (!h) { set_error(state, FailedToOpenDynamicLibrary); return -100; }
    return (intptr_t)h;
}

WIN_AS(DLL, "?Baselib_DynamicLibrary_FromNativeHandle" NS "YA?AUBaselib_DynamicLibrary_Handle@1@_KIPEAUBaselib_ErrorState@1@@Z",
       intptr_t, Baselib_DynamicLibrary_FromNativeHandle, uint64_t handle, uint32_t type, uint8_t *state) {
    (void)type, (void)state;
    return (intptr_t)handle;
}

WIN_AS(DLL, "?Baselib_DynamicLibrary_GetFunction" NS "YAPEAXUBaselib_DynamicLibrary_Handle@1@PEBDPEAUBaselib_ErrorState@1@@Z",
       void *, Baselib_DynamicLibrary_GetFunction, intptr_t handle, const char *name, uint8_t *state) {
    void *f = ph_module_proc((HMODULE)handle, name);
    if (!f) set_error(state, FunctionNotFound);
    return f;
}

WIN_AS(DLL, "?Baselib_DynamicLibrary_Close" NS "YAXUBaselib_DynamicLibrary_Handle@1@@Z", void,
       Baselib_DynamicLibrary_Close, intptr_t handle) {
    (void)handle;
}

#if PH_NATIVE
#include "bridges/baselib.inc"  // generated by tools/gen_bridges.py
#endif

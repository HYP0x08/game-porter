// Process, modules, environment, command line, system information, time, errors and other small KERNEL32 calls.
#include "pehost.h"

#include <ctype.h>
#include <errno.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/sysctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

extern char **environ;
const char *ph_exe_path = "/LanternRun.exe";

// ---- modules -------------------------------------------------------------------------------------------------------
// System DLLs are "fake modules": a page holding a minimal PE header, so code that inspects a module header works.
// steam_api64.dll / steam_api.dll is one too, standing for the app's Mac libsteam_api.dylib (steam.c).
typedef struct { char name[64]; uint8_t *base; } fake_module;
static fake_module fakes[64];
static int nfakes;
static uint8_t *exe_base;
static uint8_t *steam_base;  // the Steam module, once loaded
static pthread_mutex_t module_lock = PTHREAD_MUTEX_INITIALIZER;

static uint8_t *fake_header(bool dll) {
    uint8_t *p = mmap(NULL, 0x1000, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    uint32_t lfanew = 0x40, sizeimg = 0x1000, sizehdr = 0x400, align = 0x1000, falign = 0x200;
    uint16_t machine = 0x8664, optsize = 0xf0, chars = dll ? 0x2022 : 0x22, magic = 0x20b, subsystem = 2, osver = 6;
    uint64_t base = (uint64_t)p;
    uint32_t ndirs = 16;
    p[0] = 'M', p[1] = 'Z';
    memcpy(p + 0x3c, &lfanew, 4);
    memcpy(p + 0x40, "PE\0\0", 4);
    memcpy(p + 0x44, &machine, 2);
    memcpy(p + 0x54, &optsize, 2);
    memcpy(p + 0x56, &chars, 2);
    uint8_t *opt = p + 0x58;
    memcpy(opt, &magic, 2);
    memcpy(opt + 24, &base, 8);
    memcpy(opt + 32, &align, 4);
    memcpy(opt + 36, &falign, 4);
    memcpy(opt + 40, &osver, 2);
    memcpy(opt + 48, &osver, 2);
    memcpy(opt + 56, &sizeimg, 4);
    memcpy(opt + 60, &sizehdr, 4);
    memcpy(opt + 68, &subsystem, 2);
    memcpy(opt + 108, &ndirs, 4);
    mprotect(p, 0x1000, PROT_READ);
    return p;
}

uint8_t *ph_fake_exe_base(void) {
    if (!exe_base) exe_base = fake_header(false);
    return exe_base;
}

static const char *known_dlls[] = {"kernel32.dll", "kernelbase.dll", "ntdll.dll", "advapi32.dll", "ole32.dll",
                                   "oleaut32.dll", "user32.dll", "shell32.dll", "ws2_32.dll", "bcrypt.dll",
                                   "dbghelp.dll", "iphlpapi.dll", "combase.dll", "baselib.dll", NULL};

static bool known_dll(const char *name) {
    if (!strncasecmp(name, "api-ms-win-", 11) || !strncasecmp(name, "ext-ms-win-", 11)) return true;
    for (int i = 0; known_dlls[i]; i++)
        if (!strcasecmp(name, known_dlls[i])) return true;
    return false;
}

static const char *base_name(const char *path) {
    const char *s = path;
    for (const char *p = path; *p; p++)
        if (*p == '\\' || *p == '/') s = p + 1;
    return s;
}

// Resolves a DLL name: GameAssembly itself, a fake system module, Steam (load: loads it if needed), or NULL.
static HMODULE module_by_name(const char *name_in, bool create, bool load) {
    char name[64];
    snprintf(name, sizeof name, "%s", base_name(name_in));
    if (!strchr(name, '.') && strlen(name) + 4 < sizeof name) strcat(name, ".dll");
    if (!strcasecmp(name, base_name(ph_game.path))) return ph_game.base;
    if (ph_steam_name(name)) {
        if (!steam_base && !(load && ph_steam_load())) return NULL;
        pthread_mutex_lock(&module_lock);
        if (!steam_base) steam_base = fake_header(true);
        pthread_mutex_unlock(&module_lock);
        return steam_base;
    }
    pthread_mutex_lock(&module_lock);
    HMODULE found = NULL;
    for (int i = 0; i < nfakes; i++)
        if (!strcasecmp(fakes[i].name, name)) found = fakes[i].base;
    if (!found && create && known_dll(name) && nfakes < 64) {
        snprintf(fakes[nfakes].name, sizeof fakes[nfakes].name, "%s", name);
        found = fakes[nfakes++].base = fake_header(true);
    }
    pthread_mutex_unlock(&module_lock);
    return found;
}

static const char *fake_name(HMODULE h) {
    if (h && h == steam_base) return "steam_api64.dll";
    for (int i = 0; i < nfakes; i++)
        if (fakes[i].base == h) return fakes[i].name;
    return NULL;
}

WIN("KERNEL32.dll", HMODULE, GetModuleHandleW, LPCWSTR name) {
    if (!name) return ph_fake_exe_base();
    char *u = ph_utf16_to_utf8(name, -1);
    HMODULE h = module_by_name(u, true, false);
    TRACE("GetModuleHandleW(%s) -> %p", u, h);
    free(u);
    if (!h) ph_set_last_error(ERROR_MOD_NOT_FOUND);
    return h;
}

WIN("KERNEL32.dll", BOOL, GetModuleHandleExW, DWORD flags, LPCWSTR name, HMODULE *out) {
    if (flags & 4) {  // GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS
        uint64_t a = (uint64_t)name;
        *out = ph_in_image(&ph_game, a) ? (HMODULE)ph_game.base : (HMODULE)ph_fake_exe_base();
        return TRUE;
    }
    if (!name) { *out = ph_fake_exe_base(); return TRUE; }
    char *u = ph_utf16_to_utf8(name, -1);
    *out = module_by_name(u, true, false);
    free(u);
    if (!*out) { ph_set_last_error(ERROR_MOD_NOT_FOUND); return FALSE; }
    return TRUE;
}

WIN("KERNEL32.dll", HMODULE, LoadLibraryExW, LPCWSTR name, HANDLE file, DWORD flags) {
    (void)file, (void)flags;
    char *u = ph_utf16_to_utf8(name, -1);
    HMODULE h = module_by_name(u, true, true);
    ph_log("LoadLibraryExW(%s) -> %s", u, h ? "ok" : "not found");
    free(u);
    if (!h) ph_set_last_error(ERROR_MOD_NOT_FOUND);
    return h;
}

WIN("KERNEL32.dll", HMODULE, LoadLibraryW, LPCWSTR name) {
    char *u = ph_utf16_to_utf8(name, -1);
    HMODULE h = module_by_name(u, true, true);
    ph_log("LoadLibraryW(%s) -> %s", u, h ? "ok" : "not found");
    free(u);
    if (!h) ph_set_last_error(ERROR_MOD_NOT_FOUND);
    return h;
}

WIN("KERNEL32.dll", BOOL, FreeLibrary, HMODULE h) { (void)h; return TRUE; }

WIN("KERNEL32.dll", void *, GetProcAddress, HMODULE h, const char *name) {
    bool by_ordinal = (uintptr_t)name < 0x10000;
    void *r = NULL;
    if (h == ph_game.base) r = ph_pe_export(&ph_game, name);
    else if (h && h == steam_base) {
        if (!(r = ph_steam_proc(name))) {
            ph_set_last_error(ERROR_PROC_NOT_FOUND);
            return NULL;
        }
    } else {
        const char *dll = fake_name(h);
        if (dll) {
            const ph_export *e = by_ordinal ? ph_find_export(dll, NULL, (int)(uintptr_t)name)
                                            : ph_find_export(dll, name, 0);
            if (!e && !by_ordinal) e = ph_find_export_any_dll(name);
            r = e ? e->addr : NULL;
        }
    }
    if (!r) {
        if (by_ordinal) ph_log("GetProcAddress(#%d): not found", (int)(uintptr_t)name);
        else ph_log("GetProcAddress(%s, %s): not found", h == ph_game.base ? "GameAssembly" : fake_name(h), name);
        ph_set_last_error(ERROR_PROC_NOT_FOUND);
    }
    return r;
}

static WCHAR *module_path(HMODULE h) {
    if (h == ph_game.base) return ph_mac_to_win_path(ph_game.path);
    if (h && h == steam_base) return ph_mac_to_win_path(ph_steam_path());
    const char *fake = h ? fake_name(h) : NULL;
    if (fake) {
        char tmp[128];
        snprintf(tmp, sizeof tmp, "/Windows/System32/%s", fake);
        return ph_mac_to_win_path(tmp);
    }
    return ph_mac_to_win_path(ph_exe_path);
}

WIN("KERNEL32.dll", DWORD, GetModuleFileNameW, HMODULE h, WCHAR *buf, DWORD n) {
    WCHAR *w = module_path(h);
    DWORD len = (DWORD)ph_wcslen(w);
    if (len >= n) {
        if (n) { memcpy(buf, w, (n - 1) * 2); buf[n - 1] = 0; }
        free(w);
        ph_set_last_error(ERROR_INSUFFICIENT_BUFFER);
        return n;
    }
    memcpy(buf, w, (len + 1) * 2);
    free(w);
    ph_set_last_error(ERROR_SUCCESS);
    return len;
}

WIN("KERNEL32.dll", DWORD, GetModuleFileNameA, HMODULE h, char *buf, DWORD n) {
    WCHAR *w = module_path(h);
    char *u = ph_utf16_to_utf8(w, -1);
    free(w);
    DWORD len = (DWORD)strlen(u);
    if (len >= n) {
        if (n) { memcpy(buf, u, n - 1); buf[n - 1] = 0; }
        free(u);
        ph_set_last_error(ERROR_INSUFFICIENT_BUFFER);
        return n;
    }
    memcpy(buf, u, len + 1);
    free(u);
    return len;
}

// ---- environment and command line ----------------------------------------------------------------------------------
WIN("KERNEL32.dll", WCHAR *, GetEnvironmentStringsW, void) {
    size_t total = 1;
    for (char **e = environ; *e; e++) total += ph_utf8_to_utf16_buf(*e, (int)strlen(*e), NULL, 0) + 1;
    WCHAR *block = calloc(total + 1, 2), *p = block;
    for (char **e = environ; *e; e++) {
        int n = ph_utf8_to_utf16_buf(*e, (int)strlen(*e), p, (int)(total - (p - block)));
        p += n;
        *p++ = 0;
    }
    *p = 0;
    return block;
}
WIN("KERNEL32.dll", BOOL, FreeEnvironmentStringsW, WCHAR *block) { free(block); return TRUE; }

WIN("KERNEL32.dll", DWORD, GetEnvironmentVariableW, LPCWSTR name, WCHAR *buf, DWORD n) {
    char *u = ph_utf16_to_utf8(name, -1);
    const char *v = getenv(u);
    free(u);
    if (!v) { ph_set_last_error(ERROR_ENVVAR_NOT_FOUND); return 0; }
    WCHAR *w = ph_utf8_to_utf16(v);
    int r = ph_copy_wstr_out(w, buf, n);
    free(w);
    return (DWORD)r;
}

WIN("KERNEL32.dll", BOOL, SetEnvironmentVariableW, LPCWSTR name, LPCWSTR value) {
    char *n = ph_utf16_to_utf8(name, -1);
    int r;
    if (value) {
        char *v = ph_utf16_to_utf8(value, -1);
        r = setenv(n, v, 1);
        free(v);
    } else r = unsetenv(n);
    free(n);
    return r ? (ph_set_last_error(ERROR_INVALID_PARAMETER), FALSE) : TRUE;
}

static WCHAR *cmdline_w;
static char *cmdline_a;
static void make_cmdline(void) {
    if (cmdline_w) return;
    WCHAR *exe = ph_mac_to_win_path(ph_exe_path);
    size_t n = ph_wcslen(exe);
    cmdline_w = calloc(n + 3, 2);
    cmdline_w[0] = '"';
    memcpy(cmdline_w + 1, exe, n * 2);
    cmdline_w[n + 1] = '"';
    free(exe);
    cmdline_a = ph_utf16_to_utf8(cmdline_w, -1);
}
WIN("KERNEL32.dll", WCHAR *, GetCommandLineW, void) { make_cmdline(); return cmdline_w; }
WIN("KERNEL32.dll", char *, GetCommandLineA, void) { make_cmdline(); return cmdline_a; }

WIN("KERNEL32.dll", void, GetStartupInfoW, uint8_t *info) {
    memset(info, 0, 104);
    DWORD cb = 104;
    memcpy(info, &cb, 4);
}

// ---- system information --------------------------------------------------------------------------------------------
static void system_info(uint8_t *si) {
    memset(si, 0, 48);
    WORD arch = 9;  // PROCESSOR_ARCHITECTURE_AMD64
    DWORD page = 4096, n = (DWORD)sysconf(_SC_NPROCESSORS_ONLN), type = 8664, gran = 65536;
    uint64_t lo = 0x10000, hi = 0x7ffffffeffffull, mask = n >= 64 ? ~0ull : (1ull << n) - 1;
    WORD level = 6, rev = 0;
    memcpy(si, &arch, 2);
    memcpy(si + 4, &page, 4);
    memcpy(si + 8, &lo, 8);
    memcpy(si + 16, &hi, 8);
    memcpy(si + 24, &mask, 8);
    memcpy(si + 32, &n, 4);
    memcpy(si + 36, &type, 4);
    memcpy(si + 40, &gran, 4);
    memcpy(si + 44, &level, 2);
    memcpy(si + 46, &rev, 2);
}
WIN("KERNEL32.dll", void, GetSystemInfo, uint8_t *si) { system_info(si); }
WIN("KERNEL32.dll", void, GetNativeSystemInfo, uint8_t *si) { system_info(si); }

WIN("KERNEL32.dll", BOOL, IsProcessorFeaturePresent, DWORD f) {
    switch (f) {
    case 3: case 6: case 8: case 9: case 10: case 12: case 13: case 14: case 23: case 36: case 37: case 38: return TRUE;
    default: return FALSE;
    }
}

// ---- time ----------------------------------------------------------------------------------------------------------
WIN("KERNEL32.dll", BOOL, QueryPerformanceFrequency, int64_t *f) { *f = 10000000; return TRUE; }
WIN("KERNEL32.dll", BOOL, QueryPerformanceCounter, int64_t *c) {
    *c = (int64_t)(clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 100);
    return TRUE;
}

uint64_t ph_filetime_now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    uint64_t ft;
    ph_filetime_from_timespec(&ft, ts.tv_sec, ts.tv_nsec);
    return ft;
}
WIN("KERNEL32.dll", void, GetSystemTimeAsFileTime, uint64_t *ft) { *ft = ph_filetime_now(); }
WIN("KERNEL32.dll", void, GetSystemTimePreciseAsFileTime, uint64_t *ft) { *ft = ph_filetime_now(); }
WIN("KERNEL32.dll", BOOL, GetSystemTimes, uint64_t *idle, uint64_t *kernel, uint64_t *user) {
    if (idle) *idle = 0;
    if (kernel) *kernel = 0;
    if (user) *user = 0;
    return TRUE;
}

// TIME_ZONE_INFORMATION (172 bytes): Bias, StandardName[32], StandardDate, StandardBias, DaylightName[32],
// DaylightDate, DaylightBias. Daylight saving rules are not reported (TIME_ZONE_ID_UNKNOWN).
static void fill_tzi(uint8_t *tzi) {
    memset(tzi, 0, 172);
    time_t now = time(NULL);
    struct tm tm;
    localtime_r(&now, &tm);
    LONG bias = (LONG)(-tm.tm_gmtoff / 60);
    memcpy(tzi, &bias, 4);
    WCHAR *name = ph_utf8_to_utf16(tm.tm_zone ? tm.tm_zone : "UTC");
    size_t n = ph_wcslen(name);
    if (n > 31) n = 31;
    memcpy(tzi + 4, name, n * 2);
    memcpy(tzi + 88, name, n * 2);
    free(name);
}
WIN("KERNEL32.dll", DWORD, GetTimeZoneInformation, uint8_t *tzi) { fill_tzi(tzi); return 0; }
WIN("KERNEL32.dll", DWORD, GetDynamicTimeZoneInformation, uint8_t *dtzi) {
    memset(dtzi, 0, 432);
    fill_tzi(dtzi);
    memcpy(dtzi + 172, dtzi + 4, 64);  // TimeZoneKeyName
    return 0;
}
WIN("KERNEL32.dll", BOOL, GetTimeZoneInformationForYear, WORD year, void *dtzi, uint8_t *tzi) {
    (void)year, (void)dtzi;
    fill_tzi(tzi);
    return TRUE;
}

// ---- errors --------------------------------------------------------------------------------------------------------
WIN("KERNEL32.dll", DWORD, GetLastError, void) { return ph_get_last_error(); }
WIN("KERNEL32.dll", void, SetLastError, DWORD e) { ph_set_last_error(e); }
WIN("KERNEL32.dll", BOOL, SetThreadErrorMode, DWORD mode, DWORD *old) {
    (void)mode;
    if (old) *old = 0;
    return TRUE;
}
WIN("KERNEL32.dll", UINT, SetErrorMode, UINT mode) { (void)mode; return 0; }

WIN("KERNEL32.dll", DWORD, FormatMessageW, DWORD flags, const void *src, DWORD id, DWORD lang, WCHAR *buf, DWORD n,
    va_list *args) {
    (void)src, (void)lang, (void)args;
    char tmp[64];
    snprintf(tmp, sizeof tmp, "Windows error %u.", id);
    WCHAR *w = ph_utf8_to_utf16(tmp);
    DWORD len = (DWORD)ph_wcslen(w);
    if (flags & 0x100) {  // FORMAT_MESSAGE_ALLOCATE_BUFFER
        *(WCHAR **)buf = w;
        return len;
    }
    if (n <= len) { free(w); ph_set_last_error(ERROR_INSUFFICIENT_BUFFER); return 0; }
    memcpy(buf, w, (len + 1) * 2);
    free(w);
    return len;
}

// ---- debugging, exceptions, exit -----------------------------------------------------------------------------------
WIN("KERNEL32.dll", BOOL, IsDebuggerPresent, void) { return FALSE; }
WIN("KERNEL32.dll", void, OutputDebugStringW, LPCWSTR s) {
    char *u = ph_utf16_to_utf8(s, -1);
    ph_log("debug: %s", u);
    free(u);
}
WIN("KERNEL32.dll", void, OutputDebugStringA, const char *s) { ph_log("debug: %s", s); }
WIN("KERNEL32.dll", WORD, RtlCaptureStackBackTrace, DWORD skip, DWORD n, void **frames, DWORD *hash) {
    (void)skip, (void)n, (void)frames;
    if (hash) *hash = 0;
    return 0;
}

static void *unhandled_filter;
WIN("KERNEL32.dll", void *, SetUnhandledExceptionFilter, void *f) {
    void *old = unhandled_filter;
    unhandled_filter = f;
    return old;
}
WIN("KERNEL32.dll", LONG, UnhandledExceptionFilter, void **pointers) {
    uint32_t code = pointers && pointers[0] ? *(uint32_t *)pointers[0] : 0;
    ph_log("UnhandledExceptionFilter: exception 0x%08x", code);
    return 0;  // EXCEPTION_CONTINUE_SEARCH
}

WIN("KERNEL32.dll", void, ExitProcess, UINT code) {
    ph_log("ExitProcess(%u)", code);
    fflush(NULL);
    _exit((int)code);
}
WIN("KERNEL32.dll", BOOL, TerminateProcess, HANDLE h, UINT code) {
    if (h != PSEUDO_PROCESS) { ph_set_last_error(ERROR_ACCESS_DENIED); return FALSE; }
    ph_log("TerminateProcess(%u)", code);
    fflush(NULL);
    _exit((int)code);
}

WIN("KERNEL32.dll", void *, EncodePointer, void *p) { return p; }
WIN("KERNEL32.dll", void *, DecodePointer, void *p) { return p; }

// ---- helpers for baselib's dynamic-library calls -------------------------------------------------------------------
HMODULE ph_module_lookup(const char *name) { return module_by_name(name, true, true); }

void *ph_module_proc(HMODULE h, const char *name) {
    if (h == ph_game.base) return ph_pe_export(&ph_game, name);
    if (h && h == steam_base) return ph_steam_proc(name);
    const char *dll = fake_name(h);
    const ph_export *e = dll ? ph_find_export(dll, name, 0) : NULL;
    return e ? e->addr : NULL;
}

#if PH_NATIVE
#include "bridges/k32_proc.inc"  // generated by tools/gen_bridges.py
#endif

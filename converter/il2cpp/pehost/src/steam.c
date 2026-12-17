// Steam for converted IL2CPP games (arm64): when the game's code loads steam_api64 (or steam_api), it gets the user's
// own Mac libsteam_api.dylib from the app (Contents/PlugIns/steam_api64.bundle, put there by the converter from the
// user's Steamworks.NET package), so the game signs in to the Steam client running on this Mac the way the game's Mac
// build would. Nothing is emulated or skipped: SteamAPI_Init fails, as it would anywhere, when Steam isn't running
// (or the test mode's sandbox keeps the game away from it), and the game handles that itself.
//
// Each call goes through steam_bridge.c with the converter's table (Contents/Resources/Data/gameport_steam.txt):
// calling conventions and Valve's Windows/Mac struct layouts differ. Without the table Steam isn't loaded at all, so
// the game never calls Steam with wrong arguments (that could change the player's real stats and achievements).
//
//   PEHOST_TRACE_STEAM=1      log every Steam call, its result and each converted callback
//   PEHOST_STEAM_DYLIB=path   use this libsteam_api.dylib (the pehost test program has no app around it)
//   PEHOST_STEAM_TABLE=path   use this table
#include "pehost.h"

#if PH_NATIVE
#include <dlfcn.h>
#include <limits.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <unistd.h>

#include "steam_bridge.h"

static pthread_once_t once = PTHREAD_ONCE_INIT;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static void *lib;
static sb_table *table;
static char lib_path[PATH_MAX];

static void steam_log(const char *fmt, ...) {
    char buf[2048];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    ph_log("%s", buf);
}

// The folder this code was loaded from: Contents/Frameworks for the GameAssembly.dylib in an app.
static bool own_dir(char *out, size_t n) {
    Dl_info info;
    if (!dladdr((void *)own_dir, &info) || !info.dli_fname || !realpath(info.dli_fname, out)) return false;
    char *slash = strrchr(out, '/');
    if (!slash) return false;
    *slash = 0;
    (void)n;
    return true;
}

static void load(void) {
    const char *t = getenv("PEHOST_TRACE_STEAM");
    sb_trace = t && *t && strcmp(t, "0");
    sb_log = steam_log;
    char dir[PATH_MAX] = ".", path[PATH_MAX];
    own_dir(dir, sizeof dir);
    const char *env = getenv("PEHOST_STEAM_DYLIB");
    if (env && *env) snprintf(lib_path, sizeof lib_path, "%s", env);
    else {
        static const char *bundles[] = {"steam_api64", "steam_api"};  // the converter names it after the game's DLL
        for (int i = 0; i < 2 && !lib_path[0]; i++) {
            snprintf(path, sizeof path, "%s/../PlugIns/%s.bundle/Contents/MacOS/libsteam_api.dylib", dir, bundles[i]);
            if (!access(path, R_OK) && !realpath(path, lib_path)) snprintf(lib_path, sizeof lib_path, "%s", path);
        }
    }
    if (!lib_path[0] || access(lib_path, R_OK)) {
        ph_log("steam: no Mac Steam library in the app (Contents/PlugIns/steam_api64.bundle): the game runs without "
               "Steam");
        lib_path[0] = 0;
        return;
    }
    env = getenv("PEHOST_STEAM_TABLE");
    if (env && *env) snprintf(path, sizeof path, "%s", env);
    else snprintf(path, sizeof path, "%s/../Resources/Data/gameport_steam.txt", dir);
    char err[256] = "";
    table = sb_load(path, err, sizeof err);
    if (!table) {
        ph_log("steam: %s: %s. Steam is left out: without this table the game's Steam calls would reach the Mac "
               "library with wrong arguments", path, err);
        return;
    }
    lib = dlopen(lib_path, RTLD_LAZY | RTLD_LOCAL);
    if (!lib) {
        ph_log("steam: can't load %s (%s): the game runs without Steam", lib_path, dlerror());
        return;
    }
    ph_log("steam: loaded %s (%d functions described by %s)", lib_path, sb_function_count(table), sb_source(table));
}

bool ph_steam_name(const char *name) {
    const char *base = name;
    for (const char *p = name; *p; p++)
        if (*p == '/' || *p == '\\') base = p + 1;
    return !strcasecmp(base, "steam_api64") || !strcasecmp(base, "steam_api64.dll") ||
           !strcasecmp(base, "steam_api") || !strcasecmp(base, "steam_api.dll");
}

bool ph_steam_load(void) {
    pthread_once(&once, load);
    return lib && table;
}

const char *ph_steam_path(void) { return lib_path; }

// The lifted code calls a Steam function: its Windows x64 arguments are in c.
static void steam_call(cpu_t *c, void *ctx) {
    sb_fn *f = ctx;
    uint64_t slots[SB_MAX_ARGS + 1], xmm[4], rax = c->r[0], xmm0 = c->x[0][0];
    for (int i = 0; i <= f->nargs; i++) slots[i] = ph_garg(c, i);  // one more: a hidden result pointer
    for (int i = 0; i < 4; i++) xmm[i] = c->x[i][0];
    c->bridge_depth++;
    sb_invoke(table, f, slots, xmm, &rax, &xmm0);
    c->bridge_depth--;
    c->r[0] = rax;
    c->x[0] = (xmm_t){xmm0, 0};
    ph_gret(c);
}

void *ph_steam_proc(const char *name) {
    if (!name || (uintptr_t)name < 0x10000 || !ph_steam_load()) return NULL;  // no ordinals in libsteam_api
    sb_fn *f = sb_find(table, name);
    if (!f) {
        const char *why = sb_refused(table, name);
        if (why) ph_log("steam: %s is left out: it %s", name, why);
        else if (sb_trace) ph_log("steam: %s: not in the table", name);  // e.g. libil2cpp trying "<name>A"
        return NULL;
    }
    pthread_mutex_lock(&lock);
    if (!f->prepared) {
        char err[256] = "";
        void *addr = dlsym(lib, name);
        if (!addr) ph_log("steam: %s is not in %s", name, lib_path);
        else if (!sb_prepare(table, f, addr, err, sizeof err)) ph_log("steam: %s is left out: %s", name, err);
        else ph_foreign_register((uint64_t)addr, steam_call, f);
    }
    pthread_mutex_unlock(&lock);
    if (sb_trace && f->prepared) ph_log("steam: %s -> %p", name, f->addr);
    return f->prepared ? f->addr : NULL;
}
#else
bool ph_steam_name(const char *name) { (void)name; return false; }
bool ph_steam_load(void) { return false; }
const char *ph_steam_path(void) { return ""; }
void *ph_steam_proc(const char *name) { (void)name; return NULL; }
#endif

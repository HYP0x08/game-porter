// pehost: run IL2CPP's Windows GameAssembly.dll under Rosetta and bring up its runtime (M0 test bench).
//
//   pehost [--symbols FILE] [--exe PATH] GameAssembly.dll GAME_Data
//
// Steps: map the DLL and bind its imports, run its startup (DllMain: C runtime and C++ static initializers), then call
// il2cpp_set_data_dir + il2cpp_init like Unity's Windows player and query the loaded metadata. Exit code 0 when
// il2cpp_init returns 1, Assembly-CSharp's classes can be looked up and the managed checks pass (RunProgress: methods,
// exceptions thrown and caught, a GC, System.IO).
#include "pehost.h"

#include <limits.h>
#include <signal.h>
#include <locale.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define DLL_PROCESS_ATTACH 1

extern void ph_run_main_thread(void *(*fn)(void *), size_t guest_stack);
extern void ph_threads_install_signals(void);
extern void ph_files_init(void);
extern void ph_vm_register_image(const ph_image *img);

typedef BOOL WINAPI (*dll_entry)(void *, DWORD, void *);
static bool attached;

void ph_dll_notify(DWORD reason) {
    if (!attached) return;
    GCALL((dll_entry)(ph_game.base + ph_game.entry_rva), ph_game.base, reason, NULL);
}

// The il2cpp API, called with the Windows calling convention.
#define API(ret, name, ...) static ret WINAPI (*name)(__VA_ARGS__)
API(int, il2cpp_init, const char *);
API(void, il2cpp_set_data_dir, const char *);
API(void, il2cpp_set_config_dir, const char *);
API(void *, il2cpp_domain_get, void);
API(void **, il2cpp_domain_get_assemblies, void *, size_t *);
API(void *, il2cpp_assembly_get_image, void *);
API(const char *, il2cpp_image_get_name, void *);
API(size_t, il2cpp_image_get_class_count, void *);
API(void *, il2cpp_class_from_name, void *, const char *, const char *);
API(void *, il2cpp_class_get_methods, void *, void **);
API(const char *, il2cpp_method_get_name, void *);
API(int64_t, il2cpp_gc_get_heap_size, void);
API(void, il2cpp_gc_collect, int);
API(void *, il2cpp_object_new, void *);
API(void, il2cpp_runtime_object_init, void *);
API(void *, il2cpp_class_get_method_from_name, void *, const char *, int);
API(void *, il2cpp_runtime_invoke, void *, void *, void **, void **);
API(void *, il2cpp_string_new, const char *);
API(void *, il2cpp_object_unbox, void *);
API(void *, il2cpp_object_get_class, void *);
API(const char *, il2cpp_class_get_name, void *);
API(void, il2cpp_format_exception, void *, char *, int);
API(void *, il2cpp_class_get_field_from_name, void *, const char *);
API(void, il2cpp_field_get_value, void *, void *, void *);
API(uint32_t, il2cpp_array_length, void *);
API(void, il2cpp_add_internal_call, const char *, void *);
API(void *, il2cpp_exception_from_name_msg, void *, const char *, const char *, const char *);
API(void, il2cpp_raise_exception, void *);
API(void *, il2cpp_get_corlib, void);

static void *need(const char *name) {
    void *f = ph_pe_export(&ph_game, name);
    if (!f) ph_fatal("GameAssembly.dll does not export %s", name);
    return f;
}
#define RESOLVE(name) name = need(#name)

static double now_ms(void) { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e6; }

// "Z:\a\b" form, UTF-8, for il2cpp's char* path APIs.
static char *win_path_utf8(const char *mac) {
    WCHAR *w = ph_mac_to_win_path(mac);
    char *u = ph_utf16_to_utf8(w, -1);
    free(w);
    return u;
}

// ---- managed-code checks -------------------------------------------------------------------------------------------
static int failures;
static void check(bool ok, const char *what) {
    ph_log("%s %s", ok ? "PASS" : "FAIL", what);
    if (!ok) failures++;
}

static char exc_text[1024];
static void *invoke(void *method, void *obj, void **args, void **exc) {
    *exc = NULL;
    void *r = GCALL(il2cpp_runtime_invoke, method, obj, args, exc);
    exc_text[0] = 0;
    if (*exc) GCALL(il2cpp_format_exception, *exc, exc_text, sizeof exc_text);
    return r;
}
static bool unbox_bool(void *boxed) { return boxed && *(bool *)GCALL(il2cpp_object_unbox, boxed); }
static int32_t int_field(void *obj, const char *name) {
    int32_t v = -1;
    void *f = GCALL(il2cpp_class_get_field_from_name, GCALL(il2cpp_object_get_class, obj), name);
    if (f) GCALL(il2cpp_field_get_value, obj, f, &v);
    return v;
}
static void *method(void *klass, const char *name, int argc) {
    void *m = GCALL(il2cpp_class_get_method_from_name, klass, name, argc);
    if (!m) ph_fatal("method %s/%d not found", name, argc);
    return m;
}

// Stands in for Unity's JsonUtility parser (an engine icall pehost has no engine for): raises a managed exception,
// like the real parser does on malformed JSON. Called by DLL code, raises through DLL code, so it goes in a thunk.
static int json_calls;
static const char *json_exception = "ArgumentException";
void *WINAPI fake_from_json(void *span, void *overwrite, void *type) {
    json_calls++;
    void *corlib = GCALL(il2cpp_get_corlib);
    GCALL(il2cpp_raise_exception, GCALL(il2cpp_exception_from_name_msg, corlib, "System", json_exception,
                                                                      "pehost has no JSON parser"));
    return NULL;
}
PH_DLL_CALLABLE(fake_from_json)

static void managed_checks(void *game, const char *home) {
    void *exc, *r;
    void *klass = GCALL(il2cpp_class_from_name, game, "LanternRun", "RunProgress");
    if (!klass) { check(false, "class LanternRun.RunProgress found"); return; }
    void *progress = GCALL(il2cpp_object_new, klass);
    GCALL(il2cpp_runtime_object_init, progress);  // field initializers: level = 1, crystals = Array.Empty<string>()
    check(int_field(progress, "level") == 1, "new RunProgress(): level == 1");

    void *collect = method(klass, "Collect", 1), *has = method(klass, "HasCrystal", 1);
    void *id[] = {GCALL(il2cpp_string_new, "1-a")}, *other[] = {GCALL(il2cpp_string_new, "2-b")};
    void *empty[] = {GCALL(il2cpp_string_new, "")};
    r = invoke(collect, progress, id, &exc);
    check(!exc && unbox_bool(r), "Collect(\"1-a\") == true");
    r = invoke(collect, progress, id, &exc);
    check(!exc && !unbox_bool(r), "Collect(\"1-a\") again == false");
    r = invoke(has, progress, id, &exc);
    check(!exc && unbox_bool(r), "HasCrystal(\"1-a\") == true");
    r = invoke(has, progress, other, &exc);
    check(!exc && !unbox_bool(r), "HasCrystal(\"2-b\") == false");

    // A managed throw: C++ throw -> RaiseException -> __CxxFrameHandler4 -> RtlUnwindEx -> catch in runtime_invoke.
    invoke(collect, progress, empty, &exc);
    check(exc && strstr(exc_text, "ArgumentException") && strstr(exc_text, "A crystal needs an identity"),
          "Collect(\"\") throws ArgumentException");
    if (exc) ph_log("  exception: %.200s", exc_text);

    // Collect garbage with the finalizer thread running (SuspendThread/GetThreadContext), then reuse the object.
    GCALL(il2cpp_gc_collect, -1);
    r = invoke(has, progress, id, &exc);
    check(!exc && unbox_bool(r), "after GC: HasCrystal(\"1-a\") == true");
    void *crystals_field = GCALL(il2cpp_class_get_field_from_name, klass, "crystals"), *crystals = NULL;
    GCALL(il2cpp_field_get_value, progress, crystals_field, &crystals);
    check(crystals && GCALL(il2cpp_array_length, crystals) == 1, "crystals.Length == 1");

    // RunProgress.Load: System.IO through the Win32 file stand-ins, and try/catch inside managed code.
    void *load = method(klass, "Load", 1);
    char path[PATH_MAX], *win;
    snprintf(path, sizeof path, "%s/no-such-save.json", home);
    win = win_path_utf8(path);
    void *missing[] = {GCALL(il2cpp_string_new, win)};
    free(win);
    r = invoke(load, NULL, missing, &exc);
    check(!exc && r && int_field(r, "level") == 1, "Load(missing file) == new RunProgress()");

    snprintf(path, sizeof path, "%s/bad-save.json", home);
    FILE *f = fopen(path, "w");
    if (f) fputs("{ \"level\": 2, not json", f), fclose(f);
    win = win_path_utf8(path);
    void *bad[] = {GCALL(il2cpp_string_new, win)};
    free(win);
    GCALL(il2cpp_add_internal_call, "UnityEngine.JsonUtility::FromJsonInternal_Injected("
                             "UnityEngine.Bindings.ManagedSpanWrapper&,System.Object,System.Type)",
                             fake_from_json_guarded);
    r = invoke(load, NULL, bad, &exc);  // FromJson throws ArgumentException; Load catches it
    check(json_calls == 1 && !exc && r && int_field(r, "level") == 1,
          "Load(bad JSON): ArgumentException caught inside Load");
    if (exc) ph_log("  exception: %.300s", exc_text);
    json_exception = "InvalidOperationException";  // not caught by Load: rethrown from its catch block
    r = invoke(load, NULL, bad, &exc);
    check(json_calls == 2 && exc && strstr(exc_text, "InvalidOperationException"),
          "Load(bad JSON): InvalidOperationException passes through Load's catch");
}

static void on_timeout(int sig) {
    (void)sig;
    static const char msg[] = "[pehost] TIMEOUT: still running after PEHOST_TIMEOUT seconds; stopping\n";
    write(2, msg, sizeof msg - 1);
    _exit(124);
}

static double start_ms;
static const char *data_dir;
static void *guest_main(void *arg);
static int run_dll(const char *data, double t0);

static void usage(void) {
    fprintf(stderr, "usage: pehost [--symbols FILE] [--exe PATH] GameAssembly.dll GAME_Data\n");
    exit(2);
}

int main(int argc, char **argv) {
    const char *symbols = NULL, *exe = NULL;
    int i = 1;
    for (; i < argc && !strncmp(argv[i], "--", 2); i++) {
        if (!strcmp(argv[i], "--symbols") && i + 1 < argc) symbols = argv[++i];
        else if (!strcmp(argv[i], "--exe") && i + 1 < argc) exe = argv[++i];
        else usage();
    }
    if (argc - i != 2) usage();
    char dll[PATH_MAX], data[PATH_MAX];
    if (!realpath(argv[i], dll) || !realpath(argv[i + 1], data)) { perror("pehost"); return 2; }
    setvbuf(stderr, NULL, _IOLBF, 0);
    setlocale(LC_CTYPE, "UTF-8");
    ph_trace = getenv("PEHOST_TRACE") != NULL;
    if (exe) ph_exe_path = exe;
    const char *limit = getenv("PEHOST_TIMEOUT");
    signal(SIGALRM, on_timeout);
    alarm(limit ? (unsigned)atoi(limit) : 120);

    double t0 = now_ms();
    ph_crash_install();
    ph_threads_install_signals();
    ph_files_init();
    ph_teb_global_init();
    ph_symbols_load(symbols);
    if (!ph_load_pe(dll, &ph_game)) return 1;
    ph_vm_register_image(&ph_game);
    extern void lift_init(void);
    lift_init();
    start_ms = t0;
    data_dir = data;
    ph_run_main_thread(guest_main, 8u << 20);  // arm64: 8 MB guest stack (x86_64: runs here, on this stack)
    return 0;
}

static void *guest_main(void *arg) {
    (void)arg;
    fflush(NULL);
    _exit(run_dll(data_dir, start_ms));
}

static int run_dll(const char *data, double t0) {
    ph_log("DllMain(PROCESS_ATTACH): C runtime startup and C++ static initializers");
    BOOL ok = GCALL((dll_entry)(ph_game.base + ph_game.entry_rva), ph_game.base, DLL_PROCESS_ATTACH, NULL);
    ph_log("DllMain returned %d (%.0f ms)", ok, now_ms() - t0);
    if (!ok) return 1;
    attached = true;

    RESOLVE(il2cpp_init);
    RESOLVE(il2cpp_set_data_dir);
    RESOLVE(il2cpp_set_config_dir);
    RESOLVE(il2cpp_domain_get);
    RESOLVE(il2cpp_domain_get_assemblies);
    RESOLVE(il2cpp_assembly_get_image);
    RESOLVE(il2cpp_image_get_name);
    RESOLVE(il2cpp_image_get_class_count);
    RESOLVE(il2cpp_class_from_name);
    RESOLVE(il2cpp_class_get_methods);
    RESOLVE(il2cpp_method_get_name);
    RESOLVE(il2cpp_gc_get_heap_size);
    RESOLVE(il2cpp_gc_collect);
    RESOLVE(il2cpp_object_new);
    RESOLVE(il2cpp_runtime_object_init);
    RESOLVE(il2cpp_class_get_method_from_name);
    RESOLVE(il2cpp_runtime_invoke);
    RESOLVE(il2cpp_string_new);
    RESOLVE(il2cpp_object_unbox);
    RESOLVE(il2cpp_object_get_class);
    RESOLVE(il2cpp_class_get_name);
    RESOLVE(il2cpp_format_exception);
    RESOLVE(il2cpp_class_get_field_from_name);
    RESOLVE(il2cpp_field_get_value);
    RESOLVE(il2cpp_array_length);
    RESOLVE(il2cpp_add_internal_call);
    RESOLVE(il2cpp_exception_from_name_msg);
    RESOLVE(il2cpp_raise_exception);
    RESOLVE(il2cpp_get_corlib);

    char path[PATH_MAX * 2];
    snprintf(path, sizeof path, "%s/il2cpp_data", data);
    char *win = win_path_utf8(path);
    GCALL(il2cpp_set_data_dir, win);
    free(win);
    snprintf(path, sizeof path, "%s/il2cpp_data/etc", data);
    win = win_path_utf8(path);
    GCALL(il2cpp_set_config_dir, win);
    free(win);

    double t1 = now_ms();
    ph_log("il2cpp_init(\"IL2CPP Root Domain\")");
    int init = GCALL(il2cpp_init, "IL2CPP Root Domain");
    ph_log("il2cpp_init returned %d (%.0f ms)", init, now_ms() - t1);
    if (init != 1) return 1;

    size_t n = 0;
    void **assemblies = GCALL(il2cpp_domain_get_assemblies, GCALL(il2cpp_domain_get), &n);
    void *game = NULL;
    for (size_t k = 0; k < n; k++) {
        void *image = GCALL(il2cpp_assembly_get_image, assemblies[k]);
        const char *name = GCALL(il2cpp_image_get_name, image);
        if (!strcmp(name, "Assembly-CSharp.dll")) game = image;
    }
    ph_log("domain: %zu assemblies; GC heap %lld bytes", n, (long long)GCALL(il2cpp_gc_get_heap_size));
    if (!game) { ph_log("Assembly-CSharp.dll not loaded"); return 1; }
    ph_log("Assembly-CSharp.dll: %zu classes", GCALL(il2cpp_image_get_class_count, game));
    void *klass = GCALL(il2cpp_class_from_name, game, "LanternRun", "GameSession");
    if (!klass) { ph_log("class LanternRun.GameSession not found"); return 1; }
    void *iter = NULL, *m;
    char list[2048] = "";
    while ((m = GCALL(il2cpp_class_get_methods, klass, &iter)))
        strncat(list, GCALL(il2cpp_method_get_name, m), sizeof list - strlen(list) - 3), strncat(list, " ", 2);
    ph_log("LanternRun.GameSession methods: %s", list);
    ph_log("il2cpp runtime is up (%.0f ms)", now_ms() - t0);

    const char *home = getenv("PEHOST_HOME");
    managed_checks(game, home ? home : "/tmp");
    ph_log("%s: %d managed check(s) failed (%.0f ms total)", failures ? "FAIL" : "OK", failures, now_ms() - t0);
    extern void lift_report(void);
    lift_report();
    return failures ? 1 : 0;  // guest_main exits: skips DLL_PROCESS_DETACH and C runtime teardown
}

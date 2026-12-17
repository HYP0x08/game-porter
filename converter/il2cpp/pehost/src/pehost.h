// pehost: loads IL2CPP's Windows x86-64 GameAssembly.dll into a Mac process, with Mac stand-ins for its Windows
// imports. Two builds from the same source:
//   x86_64 (PH_X86): the Rosetta test bench. The DLL's machine code runs directly (or its lifted C, PEHOST_LIFT=all),
//                    and DLL and stand-ins call each other with the Windows calling convention.
//   arm64 (PH_NATIVE): Route 2A M2. Only lifted C runs; the DLL's bytes are data. DLL code calls a stand-in through a
//                    bridge that takes the arguments from the guest registers (bridges/*.inc, generated from the WIN()
//                    declarations by tools/gen_bridges.py), and pehost calls DLL code with GCALL.
#pragma once

#include <stdarg.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#if defined(__x86_64__)
#define PH_X86 1
#define PH_NATIVE 0
#elif defined(__aarch64__)
#define PH_X86 0
#define PH_NATIVE 1
#include "lift_rt.h"
#else
#error "pehost builds for x86_64 (the Rosetta bench) or arm64 (lifted code)"
#endif
#ifndef PH_LIB
#define PH_LIB 0  // 1: arm64 GameAssembly.dylib for the Mac UnityPlayer (lib.c), not the pehost test program
#endif
#define PH_EXPORT __attribute__((visibility("default"), used))

// ---- Windows types -------------------------------------------------------------------------------------------------
#if PH_X86
#define WINAPI __attribute__((ms_abi))
#else
#define WINAPI  // function pointers the DLL hands over are guest addresses: call them with GCALL
#endif
typedef int32_t BOOL;
typedef uint8_t BYTE;
typedef uint16_t WORD;
typedef uint32_t DWORD;
typedef uint32_t UINT;
typedef int32_t LONG;
typedef uint32_t ULONG;
typedef int64_t LONGLONG;
typedef uint64_t ULONGLONG;
typedef uint64_t ULONG_PTR;
typedef uint64_t SIZE_T;
typedef uint64_t DWORD64;
typedef int32_t HRESULT;
typedef uint16_t WCHAR;
typedef void *HANDLE;
typedef void *HMODULE;
typedef void *PVOID;
typedef const WCHAR *LPCWSTR;
typedef WCHAR *LPWSTR;
typedef uint32_t LCID;

#define TRUE 1
#define FALSE 0
#define INVALID_HANDLE_VALUE ((HANDLE)(intptr_t)-1)
#define PSEUDO_PROCESS ((HANDLE)(intptr_t)-1)
#define PSEUDO_THREAD ((HANDLE)(intptr_t)-2)

#define ERROR_SUCCESS 0
#define ERROR_INVALID_FUNCTION 1
#define ERROR_FILE_NOT_FOUND 2
#define ERROR_PATH_NOT_FOUND 3
#define ERROR_ACCESS_DENIED 5
#define ERROR_INVALID_HANDLE 6
#define ERROR_NOT_ENOUGH_MEMORY 8
#define ERROR_NO_MORE_FILES 18
#define ERROR_NOT_SUPPORTED 50
#define ERROR_FILE_EXISTS 80
#define ERROR_INVALID_PARAMETER 87
#define ERROR_INSUFFICIENT_BUFFER 122
#define ERROR_MOD_NOT_FOUND 126
#define ERROR_PROC_NOT_FOUND 127
#define ERROR_DIR_NOT_EMPTY 145
#define ERROR_ALREADY_EXISTS 183
#define ERROR_ENVVAR_NOT_FOUND 203
#define ERROR_NO_UNICODE_TRANSLATION 1113
#define ERROR_INVALID_FLAGS 1004
#define ERROR_INVALID_ADDRESS 487
#define E_NOTIMPL ((HRESULT)0x80004001)
#define E_FAIL ((HRESULT)0x80004005)

// ---- logging -------------------------------------------------------------------------------------------------------
extern int ph_trace;  // PEHOST_TRACE=1: log every stand-in call
void ph_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
_Noreturn void ph_fatal(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
#define TRACE(...)                    \
    do {                              \
        if (ph_trace) ph_log(__VA_ARGS__); \
    } while (0)

// ---- the loaded image ----------------------------------------------------------------------------------------------
typedef struct {
    char name[16];
    uint32_t rva, vsize, characteristics;
} ph_section;

typedef struct {
    const char *path;      // Mac path of the DLL
    uint8_t *base;         // where it is mapped
    uint64_t preferred;    // ImageBase from the header
    uint32_t size;         // SizeOfImage
    uint32_t entry_rva;
    uint32_t pdata_rva, pdata_size;
    uint32_t export_rva, export_size;
    uint32_t tls_index_rva;           // where the loader writes the static TLS index
    uint8_t *tls_template;            // static TLS initial data
    uint32_t tls_template_size, tls_zero_fill;
    int nsections;
    ph_section sections[32];
} ph_image;

extern ph_image ph_game;  // GameAssembly.dll
bool ph_load_pe(const char *path, ph_image *img);
void *ph_pe_export(const ph_image *img, const char *name);
bool ph_in_image(const ph_image *img, uint64_t addr);

// ---- symbols (the map tools/pdb_symbols.py writes) -----------------------------------------------------------------
void ph_symbols_load(const char *path);
const char *ph_symbolize(uint64_t addr, char *buf, size_t len);  // "name+0x12 (rva 0x...)" or "0x..."

// ---- stand-in registry ---------------------------------------------------------------------------------------------
typedef struct {
    const char *dll;   // e.g. "KERNEL32.dll" (compared case-insensitively)
    const char *name;  // export name, or NULL for an ordinal
    int ordinal;
    void *addr;        // what the DLL gets: the function (arm64: its bridge), or the data itself for data imports
    void *host;        // the stand-in as a Mac function (pehost code calling a stand-in), or NULL for data
} ph_export;

const ph_export *ph_find_export(const char *dll, const char *name, int ordinal);
const ph_export *ph_find_export_any_dll(const char *name);

#define PH_CAT_(a, b) a##b
#define PH_CAT(a, b) PH_CAT_(a, b)
#define PH_REGISTER_(dll_, name_, ord_, addr_, host_)                                                           \
    static const ph_export PH_CAT(ph_export_, __COUNTER__) __attribute__((used, section("__DATA,ph_exports"))) = \
        {dll_, name_, ord_, (void *)(addr_), (void *)(host_)};
#define PH_REGISTER(dll_, name_, ord_, data_) PH_REGISTER_(dll_, name_, ord_, data_, NULL)  // data imports

// WIN("KERNEL32.dll", DWORD, GetCurrentThreadId, void) { ... } defines stand-in w_GetCurrentThreadId. Parameter lists
// are plain declarations, one per comma, so tools/gen_bridges.py can read them.
#if PH_X86
#define PH_STANDIN(dll, export_name, ord, ret, name, ...) \
    static ret WINAPI w_##name(__VA_ARGS__);               \
    PH_REGISTER_(dll, export_name, ord, w_##name, w_##name)
// A stand-in written in assembly (or taking the guest state): registered under its own symbol.
#define PH_REGISTER_RAW(dll, name_, sym) PH_REGISTER_(dll, name_, 0, sym, sym)
#else
// The DLL gets b_<name>, generated into bridges/<file>.inc, which each file includes at its end.
#define PH_STANDIN(dll, export_name, ord, ret, name, ...) \
    static ret w_##name(__VA_ARGS__);                      \
    static void b_##name(cpu_t *c);                        \
    PH_REGISTER_(dll, export_name, ord, b_##name, w_##name)
#define PH_REGISTER_RAW(dll, name_, sym) PH_REGISTER_(dll, name_, 0, sym, NULL)  // sym: void (cpu_t *)
#endif
#define WIN(dll, ret, name, ...)                         \
    PH_STANDIN(dll, #name, 0, ret, name, __VA_ARGS__)    \
    static ret WINAPI w_##name(__VA_ARGS__)
// Same, exported under a different (e.g. C++-decorated) name.
#define WIN_AS(dll, export_name, ret, name, ...)            \
    PH_STANDIN(dll, export_name, 0, ret, name, __VA_ARGS__) \
    static ret WINAPI w_##name(__VA_ARGS__)
#define WIN_ORD(dll, ord, ret, name, ...)            \
    PH_STANDIN(dll, NULL, ord, ret, name, __VA_ARGS__) \
    static ret WINAPI w_##name(__VA_ARGS__)

// ---- calls between pehost and DLL code -----------------------------------------------------------------------------
// GCALL(fp, args...) calls DLL code (fp: a function pointer the DLL handed over or an export) with up to 8 integer or
// pointer arguments. x86_64: a direct call. arm64: runs the lifted function on the calling thread's guest stack.
#define PH_NARGS_(_0, _1, _2, _3, _4, _5, _6, _7, _8, n, ...) n
#define PH_NARGS(...) PH_NARGS_(_, ##__VA_ARGS__, 8, 7, 6, 5, 4, 3, 2, 1, 0)
#define PH_U64(x) (uint64_t)(uintptr_t)(x)
#define PH_MAP0()
#define PH_MAP1(a) PH_U64(a),
#define PH_MAP2(a, ...) PH_U64(a), PH_MAP1(__VA_ARGS__)
#define PH_MAP3(a, ...) PH_U64(a), PH_MAP2(__VA_ARGS__)
#define PH_MAP4(a, ...) PH_U64(a), PH_MAP3(__VA_ARGS__)
#define PH_MAP5(a, ...) PH_U64(a), PH_MAP4(__VA_ARGS__)
#define PH_MAP6(a, ...) PH_U64(a), PH_MAP5(__VA_ARGS__)
#define PH_MAP7(a, ...) PH_U64(a), PH_MAP6(__VA_ARGS__)
#define PH_MAP8(a, ...) PH_U64(a), PH_MAP7(__VA_ARGS__)
#if PH_X86
#define GCALL(fp, ...) ((fp)(__VA_ARGS__))
#else
uint64_t ph_guest_call(uint64_t fn, int nargs, const uint64_t *args);
#define PH_GUEST_RETURN 0x7ffffffffff0ull  // the return address a guest call starts with: never DLL code
#define GCALL(fp, ...)                                                                                     \
    ((__typeof__((fp)(__VA_ARGS__)))ph_guest_call(PH_U64(fp), PH_NARGS(__VA_ARGS__),                        \
                                                  (const uint64_t[]){PH_CAT(PH_MAP, PH_NARGS(__VA_ARGS__))(__VA_ARGS__) 0}))
// Bridge helpers (generated bridges use these): argument i of a Windows x64 call, as an integer; the guest's rsp
// points at its return address, so stack arguments start at rsp + 0x28.
static inline uint64_t ph_garg(cpu_t *c, int i) {
    static const int regs[4] = {1, 2, 8, 9};  // rcx rdx r8 r9
    return i < 4 ? c->r[regs[i]] : R64(c->r[4] + 0x28 + 8 * (uint64_t)(i - 4));
}
static inline void ph_gret(cpu_t *c) {  // ret: pop the return address
    c->rip = R64(c->r[4]);
    c->r[4] += 8;
}
#endif

#if PH_NATIVE
cpu_t *ph_cpu_self(void);                              // this thread's guest registers (NULL: not adopted)
uint64_t ph_api(int i, int nargs, const uint64_t *args);  // lib.c: the player calling il2cpp export i
bool ph_foreign_call(cpu_t *c, uint64_t target);        // foreign.c: DLL code calling Mac code it was handed
// foreign.c: DLL code calling Mac function fn runs call(c, ctx) instead (which takes the arguments and returns).
typedef void (*ph_foreign_fn)(cpu_t *c, void *ctx);
void ph_foreign_register(uint64_t fn, ph_foreign_fn call, void *ctx);
#endif

// ---- Steam (steam.c; arm64 only, the x86_64 bench has none) --------------------------------------------------------
bool ph_steam_name(const char *name);   // steam_api64 / steam_api, with or without .dll or a folder
bool ph_steam_load(void);               // loads the app's Mac libsteam_api.dylib and its table once; false: no Steam
const char *ph_steam_path(void);        // the Mac library's path ("" when not loaded)
void *ph_steam_proc(const char *name);  // a Steam function the DLL may call, or NULL

// Unimplemented imports get a trap: logs the call and stops (PEHOST_TRAPS=continue: returns 0 and continues).
void *ph_make_trap(const char *dll, const char *name, int ordinal);

// ---- exceptions (except.c) -----------------------------------------------------------------------------------------
// Assembly that saves the caller's registers as a Windows CONTEXT at rsp+0x30 (leaves rsp 0x508 lower, rax intact).
#define PH_CAPTURE_CALLER_CONTEXT                                                                                   \
    "  sub rsp, 0x508\n"                                                                                         \
    "  mov [rsp+0xa8], rax\n  mov [rsp+0xb0], rcx\n  mov [rsp+0xb8], rdx\n  mov [rsp+0xc0], rbx\n"               \
    "  mov [rsp+0xd0], rbp\n  mov [rsp+0xd8], rsi\n  mov [rsp+0xe0], rdi\n  mov [rsp+0xe8], r8\n"                \
    "  mov [rsp+0xf0], r9\n  mov [rsp+0xf8], r10\n  mov [rsp+0x100], r11\n  mov [rsp+0x108], r12\n"              \
    "  mov [rsp+0x110], r13\n  mov [rsp+0x118], r14\n  mov [rsp+0x120], r15\n"                                  \
    "  lea rax, [rsp+0x510]\n  mov [rsp+0xc8], rax\n"                                                            \
    "  mov rax, [rsp+0x508]\n  mov [rsp+0x128], rax\n"                                                           \
    "  fxsave [rsp+0x130]\n  stmxcsr [rsp+0x64]\n"                                                               \
    "  mov dword ptr [rsp+0x60], 0x10000f\n"                                                                     \
    "  mov word ptr [rsp+0x68], 0x33\n  mov word ptr [rsp+0x72], 0x2b\n"                                         \
    "  mov rax, [rsp+0xa8]\n"
// CONTEXT at rsp+0x30 (16-aligned): register n at 0x30 + 0x78 + 8n, Rip at 0x30 + 0xf8, FltSave at 0x30 + 0x100.

// PH_DLL_CALLABLE(fn) defines fn_guarded: a pointer to hand the DLL (an icall, a callback) for a WINAPI Mac function
// fn taking at most 4 integer or pointer arguments. A Windows exception raised inside fn, or in DLL code it calls,
// unwinds past fn's Mac frames to the DLL code that called it (x86_64 only so far).
#if PH_NATIVE
#define PH_DLL_CALLABLE(fn)                                                                                      \
    void fn##_guarded(cpu_t *c) {                                                                                \
        c->r[0] = ((uint64_t (*)(uint64_t, uint64_t, uint64_t, uint64_t))(void *)fn)(c->r[1], c->r[2], c->r[8], \
                                                                                     c->r[9]);                 \
        ph_gret(c);                                                                                              \
    }                                                                                                            \
    PH_REGISTER_RAW("pehost", #fn, fn##_guarded)
#else
#define PH_DLL_CALLABLE(fn)                                                                                     \
    __asm__(".intel_syntax noprefix\n.globl _" #fn "_guarded\n_" #fn "_guarded:\n" PH_CAPTURE_CALLER_CONTEXT  \
            "  lea rcx, [rsp+0x30]\n  call _ph_enter_mac\n"                                                     \
            "  mov rcx, [rsp+0xb0]\n  mov rdx, [rsp+0xb8]\n  mov r8, [rsp+0xe8]\n  mov r9, [rsp+0xf0]\n"        \
            "  call _" #fn "\n  mov [rsp+0x28], rax\n  call _ph_leave_mac\n  mov rax, [rsp+0x28]\n"             \
            "  add rsp, 0x508\n  ret\n.att_syntax\n");                                                         \
    extern void fn##_guarded(void);
#endif

// ---- threads and the Windows thread block --------------------------------------------------------------------------
#define PH_TLS_SLOTS 1088
#define PH_FLS_SLOTS 256

typedef struct ph_thread ph_thread;
typedef struct {
    uint8_t raw[0x2000];  // real TEB layout for the fields the DLL reads (see teb.c); rest zero
    ph_thread *thread;
    void *static_tls[4];  // TEB.ThreadLocalStoragePointer -> here
    void *tls[PH_TLS_SLOTS];
    void *fls[PH_FLS_SLOTS];
    DWORD last_error;
} ph_teb;

ph_teb *ph_current_teb(void);
ph_teb *ph_thread_attach(ph_thread *t);  // sets up the TEB for the calling thread
void ph_thread_detach(void);              // runs FLS callbacks, frees the TEB
void ph_set_last_error(DWORD err);
DWORD ph_get_last_error(void);
DWORD ph_errno_to_win(int err);
DWORD ph_current_thread_id(void);

// ---- handles -------------------------------------------------------------------------------------------------------
typedef enum { H_FILE = 1, H_THREAD, H_MAPPING, H_FIND, H_PROCESS, H_EVENT, H_MODULE } ph_handle_kind;
typedef struct ph_handle {
    ph_handle_kind kind;
    int refs;
    void (*close)(struct ph_handle *);
} ph_handle;
HANDLE ph_handle_new(ph_handle *obj);
ph_handle *ph_handle_get(HANDLE h, ph_handle_kind kind);  // NULL (and ERROR_INVALID_HANDLE) if wrong
bool ph_handle_close(HANDLE h);
HANDLE ph_handle_dup(HANDLE h);

// ---- strings and paths ---------------------------------------------------------------------------------------------
size_t ph_wcslen(const WCHAR *s);
char *ph_utf16_to_utf8(const WCHAR *s, int len);  // malloc'd; len -1 = NUL-terminated
WCHAR *ph_utf8_to_utf16(const char *s);            // malloc'd, NUL-terminated
int ph_utf8_to_utf16_buf(const char *s, int slen, WCHAR *out, int outlen);    // returns units (or needed)
int ph_utf16_to_utf8_buf(const WCHAR *s, int slen, char *out, int outlen);    // returns bytes (or needed)
char *ph_win_to_mac_path(const WCHAR *path);   // malloc'd: "Z:\a\b" -> "/a/b"
WCHAR *ph_mac_to_win_path(const char *path);   // malloc'd: "/a/b" -> "Z:\a\b"
int ph_copy_wstr_out(const WCHAR *s, WCHAR *buf, DWORD bufsize);  // GetXxxW convention

// ---- misc ----------------------------------------------------------------------------------------------------------
void ph_crash_install(void);
void ph_print_backtrace(uint64_t rip, uint64_t rsp, uint64_t rbp);
uint64_t ph_filetime_now(void);
void ph_filetime_from_timespec(uint64_t *ft, long sec, long nsec);
void ph_teb_global_init(void);
void ph_modules_init(void);
uint8_t *ph_fake_exe_base(void);
extern const char *ph_exe_path;  // what GetModuleFileName(NULL) reports

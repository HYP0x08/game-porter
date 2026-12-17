// Calls from a Windows game's translated code into the Mac libsteam_api.dylib (arm64), described by the table the
// converter writes (converter/gameport/steam_interop.py: Contents/Resources/Data/gameport_steam.txt). Pure C and
// libffi, no pehost state: steam.c connects it to the guest registers, and converter/tests runs it on its own.
//
// A call arrives as the Windows x64 caller left it: argument slot i (rcx, rdx, r8, r9, then the stack) and the low 64
// bits of xmm0..3. sb_invoke reads each argument from where Windows put it, converts structs from the Windows layout
// (Pack 8) to the Mac one (Pack 4) and back, makes the arm64 call with libffi and returns rax and xmm0 the way the
// Windows caller reads them.
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define SB_MAX_ARGS 16

typedef struct {
    uint32_t o8, o4, n;  // n bytes at offset o8 in the Windows layout are at o4 in the Mac one
} sb_copy;

typedef struct sb_struct {
    int id;
    char *name;
    uint32_t size8, size4, align4;  // Windows size, Mac size, Mac alignment
    char hfa;                       // 'f' or 'd': the Mac layout is that many floats/doubles (arm64 v registers)
    uint8_t hfa_n;
    bool differs;  // the Mac layout is not the Windows one (offsets or size)
    bool warned;
    int ncopies;
    sb_copy *copies;
    void *ffi;  // ffi_type for passing it by value, built when first needed
} sb_struct;

enum { SB_VOID, SB_INT, SB_F32, SB_F64, SB_CB, SB_SVAL, SB_SREF };
typedef struct {
    uint8_t kind;
    uint8_t size;  // SB_INT: 1, 2, 4 or 8 bytes
    bool sgn;      // SB_INT: signed
    bool ptr;      // SB_INT: a pointer
    char dir;      // SB_SREF: 'i' the call reads the struct, 'o' writes it, 'b' both
    sb_struct *s;  // SB_SVAL, SB_SREF
} sb_arg;

typedef struct sb_fn {
    char *name;
    sb_arg ret;
    int nargs;
    sb_arg args[SB_MAX_ARGS];
    void *addr;            // set by sb_prepare
    int special;           // calls that need more than conversion (callbacks, see steam_bridge.c)
    void *cb_replacement;  // what a function pointer argument from the game becomes (it can't run as Mac code)
    bool prepared, warned;
    void *cif;  // ffi_cif
    struct sb_fn *next;
} sb_fn;

typedef struct sb_table sb_table;

extern int sb_trace;                                                        // log every call and conversion
extern void (*sb_log)(const char *fmt, ...) __attribute__((format(printf, 1, 2)));  // default: stderr

// NULL with the reason in err when the file is missing, not a table, or damaged.
sb_table *sb_load(const char *path, char *err, size_t errlen);
sb_table *sb_parse(char *text, char *err, size_t errlen);  // text is modified and kept
const char *sb_source(const sb_table *t);  // the Steamworks.NET package the table came from
int sb_function_count(const sb_table *t);
sb_fn *sb_find(sb_table *t, const char *name);
const char *sb_refused(sb_table *t, const char *name);  // why the table leaves this function out, or NULL
sb_struct *sb_struct_by_name(sb_table *t, const char *name);
sb_struct *sb_callback(sb_table *t, int32_t k_iCallback);  // the struct of a callback, or NULL

// Ready f for calls to addr (libffi description, special handling). false with the reason in err.
bool sb_prepare(sb_table *t, sb_fn *f, void *addr, char *err, size_t errlen);
void sb_invoke(sb_table *t, sb_fn *f, const uint64_t *slots, const uint64_t xmm[4], uint64_t *rax, uint64_t *xmm0);

void sb_repack_4to8(const sb_struct *s, const void *mac, void *win);  // writes s->size8 bytes
void sb_repack_8to4(const sb_struct *s, const void *win, void *mac);  // writes s->size4 bytes

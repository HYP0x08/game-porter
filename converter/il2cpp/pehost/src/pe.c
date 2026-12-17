// PE32+ loader: maps the DLL at its preferred base (or relocates it), binds its imports to stand-ins or traps, and
// records what the rest of pehost needs (entry point, exports, .pdata, static TLS).
#include "pehost.h"

#include <ctype.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

ph_image ph_game;

static uint16_t rd16(const uint8_t *p) { uint16_t v; memcpy(&v, p, 2); return v; }
static uint32_t rd32(const uint8_t *p) { uint32_t v; memcpy(&v, p, 4); return v; }
static uint64_t rd64(const uint8_t *p) { uint64_t v; memcpy(&v, p, 8); return v; }

bool ph_in_image(const ph_image *img, uint64_t addr) {
    return img->base && addr >= (uint64_t)img->base && addr < (uint64_t)img->base + img->size;
}

static bool apply_relocations(ph_image *img, uint32_t rva, uint32_t size, int64_t delta) {
    uint8_t *p = img->base + rva, *end = p + size;
    int count = 0;
    while (p + 8 <= end) {
        uint32_t page = rd32(p), block = rd32(p + 4);
        if (block < 8) break;
        for (uint32_t i = 8; i + 2 <= block; i += 2) {
            uint16_t e = rd16(p + i);
            uint8_t *at = img->base + page + (e & 0xfff);
            switch (e >> 12) {
            case 0: break;  // IMAGE_REL_BASED_ABSOLUTE (padding)
            case 3: { uint32_t v = rd32(at) + (uint32_t)delta; memcpy(at, &v, 4); count++; break; }
            case 10: { uint64_t v = rd64(at) + (uint64_t)delta; memcpy(at, &v, 8); count++; break; }
            default: ph_log("pe: unsupported relocation type %d at rva 0x%x", e >> 12, page + (e & 0xfff)); return false;
            }
        }
        p += block;
    }
    ph_log("pe: applied %d relocations (delta %+lld)", count, (long long)delta);
    return true;
}

static int bind_imports(ph_image *img, uint32_t rva) {
    int bound = 0, trapped = 0;
    for (uint8_t *d = img->base + rva; rd32(d + 12); d += 20) {
        const char *dll = (const char *)img->base + rd32(d + 12);
        uint32_t names = rd32(d) ? rd32(d) : rd32(d + 16);
        uint64_t *iat = (uint64_t *)(img->base + rd32(d + 16));
        for (int i = 0;; i++) {
            uint64_t thunk = rd64(img->base + names + 8 * i);
            if (!thunk) break;
            const char *name = NULL;
            int ordinal = 0;
            if (thunk >> 63) ordinal = (int)(thunk & 0xffff);
            else name = (const char *)img->base + (uint32_t)thunk + 2;
            const ph_export *e = ph_find_export(dll, name, ordinal);
            if (e) { iat[i] = (uint64_t)e->addr; bound++; }
            else { iat[i] = (uint64_t)ph_make_trap(dll, name, ordinal); trapped++; }
        }
    }
    ph_log("pe: imports: %d stand-ins, %d traps", bound, trapped);
    return trapped;
}

bool ph_load_pe(const char *path, ph_image *img) {
    memset(img, 0, sizeof *img);
    img->path = path;
    int fd = open(path, O_RDONLY);
    if (fd < 0) { ph_log("pe: cannot open %s: %s", path, strerror(errno)); return false; }
    struct stat st;
    fstat(fd, &st);
    uint8_t *file = mmap(NULL, st.st_size, PROT_READ, MAP_PRIVATE, fd, 0);
    close(fd);
    if (file == MAP_FAILED) return false;

    uint32_t pe = rd32(file + 0x3c);
    if (memcmp(file, "MZ", 2) || memcmp(file + pe, "PE\0\0", 4) || rd16(file + pe + 4) != 0x8664 ||
        rd16(file + pe + 24) != 0x20b) {
        ph_log("pe: %s is not a PE32+ x86-64 image", path);
        return false;
    }
    int nsec = rd16(file + pe + 6);
    uint16_t optsize = rd16(file + pe + 20);
    const uint8_t *opt = file + pe + 24;
    img->entry_rva = rd32(opt + 16);
    img->preferred = rd64(opt + 24);
    img->size = rd32(opt + 56);
    uint32_t headers = rd32(opt + 60);
    uint32_t ndd = rd32(opt + 108), dirs[16][2] = {{0}};
    for (uint32_t d = 0; d < ndd && d < 16; d++) dirs[d][0] = rd32(opt + 112 + 8 * d), dirs[d][1] = rd32(opt + 116 + 8 * d);
#define DIR(i) dirs[i][0]
#define DIRSZ(i) dirs[i][1]

    void *want = (void *)img->preferred;
    uint8_t *base = mmap(want, img->size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (base == MAP_FAILED) { ph_log("pe: mmap %u bytes failed", img->size); return false; }
    img->base = base;
    memcpy(base, file, headers);
    const uint8_t *sec = opt + optsize;
    img->nsections = nsec < 32 ? nsec : 32;
    for (int i = 0; i < nsec; i++, sec += 40) {
        uint32_t vsize = rd32(sec + 8), va = rd32(sec + 12), rawsize = rd32(sec + 16), rawptr = rd32(sec + 20);
        uint32_t n = rawsize < vsize ? rawsize : vsize;
        if (n) memcpy(base + va, file + rawptr, n);
        if (i < 32) {
            ph_section *s = &img->sections[i];
            memcpy(s->name, sec, 8);
            s->rva = va;
            s->vsize = vsize;
            s->characteristics = rd32(sec + 36);
        }
    }
    munmap(file, st.st_size);

    if (base != want) {
        if (!DIR(5) || !apply_relocations(img, DIR(5), DIRSZ(5), (int64_t)((uint64_t)base - img->preferred))) {
            ph_log("pe: cannot load at %p (wanted %p) and cannot relocate", base, want);
            return false;
        }
        uint64_t b = (uint64_t)base;
        memcpy(base + rd32(base + 0x3c) + 24 + 24, &b, 8);  // ImageBase in the mapped header
    }
    ph_log("pe: %s mapped at %p, %u bytes, %d sections", path, base, img->size, nsec);

    img->export_rva = DIR(0);
    img->export_size = DIRSZ(0);
    img->pdata_rva = DIR(3);
    img->pdata_size = DIRSZ(3);
    if (DIR(9)) {  // IMAGE_TLS_DIRECTORY64 (VAs, already relocated)
        uint8_t *t = base + DIR(9);
        uint64_t start = rd64(t), end = rd64(t + 8), index = rd64(t + 16), callbacks = rd64(t + 24);
        img->tls_template = (uint8_t *)start;
        img->tls_template_size = (uint32_t)(end - start);
        img->tls_zero_fill = rd32(t + 32);
        img->tls_index_rva = (uint32_t)(index - (uint64_t)base);
        *(uint32_t *)index = 0;
        if (callbacks && rd64((uint8_t *)callbacks)) ph_log("pe: warning: TLS callbacks are not run yet");
    }
    if (DIR(1)) bind_imports(img, DIR(1));

    // Section protections. Code stays readable; data sections stay writable (the IAT lives in .rdata, written above).
    // arm64: sections are not host-page aligned (4 KB vs 16 KB) and nothing executes from them: the image stays
    // read-write, and VirtualQuery reports the per-section protections (k32_mem.c).
    for (int i = 0; i < img->nsections && PH_X86; i++) {
        ph_section *s = &img->sections[i];
        int prot = PROT_READ;
        if (s->characteristics & 0x20000000) prot |= PROT_EXEC;
        if (s->characteristics & 0x80000000) prot |= PROT_WRITE;
        uint32_t len = (s->vsize + 0xfff) & ~0xfffu;
        if (mprotect(base + s->rva, len, prot)) ph_log("pe: mprotect %.8s failed: %s", s->name, strerror(errno));
    }
    return true;
#undef DIR
#undef DIRSZ
}

void *ph_pe_export(const ph_image *img, const char *name) {
    if (!img->export_rva) return NULL;
    const uint8_t *e = img->base + img->export_rva;
    uint32_t nfuncs = rd32(e + 20), nnames = rd32(e + 24);
    const uint8_t *funcs = img->base + rd32(e + 28), *names = img->base + rd32(e + 32),
                  *ords = img->base + rd32(e + 36);
    if ((uintptr_t)name < 0x10000) {  // by ordinal
        uint32_t idx = (uint32_t)(uintptr_t)name - rd32(e + 16);
        return idx < nfuncs ? img->base + rd32(funcs + 4 * idx) : NULL;
    }
    int lo = 0, hi = (int)nnames - 1;
    while (lo <= hi) {
        int mid = (lo + hi) / 2;
        int c = strcmp(name, (const char *)img->base + rd32(names + 4 * mid));
        if (!c) {
            uint32_t rva = rd32(funcs + 4 * rd16(ords + 2 * mid));
            if (rva >= img->export_rva && rva < img->export_rva + img->export_size) {
                ph_log("pe: export %s is a forwarder (%s), not supported", name, (const char *)img->base + rva);
                return NULL;
            }
            return img->base + rva;
        }
        if (c < 0) hi = mid - 1;
        else lo = mid + 1;
    }
    return NULL;
}

// ---- stand-in registry ---------------------------------------------------------------------------------------------
#include <mach-o/getsect.h>
#include <mach-o/ldsyms.h>

static const ph_export *exports_begin, *exports_end;

static void registry_init(void) {
    if (exports_begin) return;
    unsigned long size = 0;
    extern const char __dso_handle;  // this program's or library's own Mach-O header
    exports_begin = (const ph_export *)getsectiondata((const struct mach_header_64 *)&__dso_handle, "__DATA",
                                                      "ph_exports", &size);
    exports_end = exports_begin + size / sizeof(ph_export);
}

// "api-ms-win-core-synch-l1-2-0.dll" and "kernelbase.dll" resolve to KERNEL32 stand-ins.
static bool dll_matches(const char *want, const char *have) {
    if (!strcasecmp(want, have)) return true;
    if (!strcasecmp(have, "KERNEL32.dll") &&
        (!strncasecmp(want, "api-ms-win-core-", 16) || !strcasecmp(want, "kernelbase.dll") ||
         !strcasecmp(want, "kernel32") || !strcasecmp(want, "ntdll.dll")))
        return true;
    return false;
}

const ph_export *ph_find_export(const char *dll, const char *name, int ordinal) {
    registry_init();
    for (const ph_export *e = exports_begin; e < exports_end; e++) {
        if (!dll_matches(dll, e->dll)) continue;
        if (name ? (e->name && !strcmp(name, e->name)) : (!e->name && e->ordinal == ordinal)) return e;
    }
    return NULL;
}

const ph_export *ph_find_export_any_dll(const char *name) {
    registry_init();
    for (const ph_export *e = exports_begin; e < exports_end; e++)
        if (e->name && !strcmp(name, e->name)) return e;
    return NULL;
}

// ---- symbols -------------------------------------------------------------------------------------------------------
typedef struct { uint32_t rva, size; char *name; } sym;
static sym *syms;
static size_t nsyms;

void ph_symbols_load(const char *path) {
    FILE *f = path ? fopen(path, "r") : NULL;
    if (!f) { ph_log("symbols: %s not found (run tools/pdb_symbols.py); addresses stay numeric", path ? path : "-"); return; }
    size_t cap = 65536;
    syms = malloc(cap * sizeof *syms);
    char line[4096];
    while (fgets(line, sizeof line, f)) {
        unsigned rva, size;
        int n = 0;
        if (sscanf(line, "%x %x %n", &rva, &size, &n) < 2) continue;
        line[strcspn(line, "\n")] = 0;
        if (nsyms == cap) syms = realloc(syms, (cap *= 2) * sizeof *syms);
        syms[nsyms++] = (sym){rva, size, strdup(line + n)};
    }
    fclose(f);
    ph_log("symbols: %zu loaded", nsyms);
}

const char *ph_symbolize(uint64_t addr, char *buf, size_t len) {
    if (ph_in_image(&ph_game, addr)) {
        uint32_t rva = (uint32_t)(addr - (uint64_t)ph_game.base);
        size_t lo = 0, hi = nsyms;
        while (lo < hi) {
            size_t mid = (lo + hi) / 2;
            if (syms[mid].rva <= rva) lo = mid + 1;
            else hi = mid;
        }
        if (lo) {
            sym *s = &syms[lo - 1];
            snprintf(buf, len, "%s+0x%x (rva 0x%x)", s->name, rva - s->rva, rva);
        } else snprintf(buf, len, "GameAssembly.dll rva 0x%x", rva);
        return buf;
    }
    Dl_info info;
    if (dladdr((void *)addr, &info) && info.dli_sname)
        snprintf(buf, len, "%s+0x%llx [host]", info.dli_sname, (unsigned long long)(addr - (uint64_t)info.dli_saddr));
    else snprintf(buf, len, "0x%llx", (unsigned long long)addr);
    return buf;
}

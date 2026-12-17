// Memory: process heap, Local/Global, VirtualAlloc family, file mappings.
#include "pehost.h"

#include <errno.h>
#include <mach/mach.h>
#include <mach/mach_vm.h>
#include <malloc/malloc.h>
#include <pthread.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#define PROCESS_HEAP ((HANDLE)0x10000)
#define HEAP_ZERO_MEMORY 0x8
#define HEAP_REALLOC_IN_PLACE_ONLY 0x10

// ---- heap ----------------------------------------------------------------------------------------------------------
WIN("KERNEL32.dll", HANDLE, GetProcessHeap, void) { return PROCESS_HEAP; }

WIN("KERNEL32.dll", void *, HeapAlloc, HANDLE heap, DWORD flags, SIZE_T size) {
    (void)heap;
    void *p = (flags & HEAP_ZERO_MEMORY) ? calloc(1, size ? size : 1) : malloc(size ? size : 1);
    if (!p) ph_set_last_error(ERROR_NOT_ENOUGH_MEMORY);
    return p;
}

WIN("KERNEL32.dll", BOOL, HeapFree, HANDLE heap, DWORD flags, void *p) {
    (void)heap, (void)flags;
    free(p);
    return TRUE;
}

WIN("KERNEL32.dll", void *, HeapReAlloc, HANDLE heap, DWORD flags, void *p, SIZE_T size) {
    (void)heap;
    size_t old = p ? malloc_size(p) : 0;
    if (flags & HEAP_REALLOC_IN_PLACE_ONLY) {
        if (size <= old) return p;
        ph_set_last_error(ERROR_NOT_ENOUGH_MEMORY);
        return NULL;
    }
    void *q = realloc(p, size ? size : 1);
    if (!q) { ph_set_last_error(ERROR_NOT_ENOUGH_MEMORY); return NULL; }
    size_t now = malloc_size(q);
    if ((flags & HEAP_ZERO_MEMORY) && now > old) memset((char *)q + old, 0, now - old);
    return q;
}

WIN("KERNEL32.dll", SIZE_T, HeapSize, HANDLE heap, DWORD flags, const void *p) {
    (void)heap, (void)flags;
    return malloc_size(p);
}

WIN("KERNEL32.dll", BOOL, HeapQueryInformation, HANDLE heap, int cls, void *info, SIZE_T len, SIZE_T *ret) {
    (void)heap;
    if (cls == 0 && len >= 4) {  // HeapCompatibilityInformation: 2 = low-fragmentation heap
        *(ULONG *)info = 2;
        if (ret) *ret = 4;
        return TRUE;
    }
    ph_set_last_error(ERROR_NOT_SUPPORTED);
    return FALSE;
}

#define LMEM_ZEROINIT 0x40
WIN("KERNEL32.dll", void *, LocalAlloc, UINT flags, SIZE_T size) {
    return (flags & LMEM_ZEROINIT) ? calloc(1, size ? size : 1) : malloc(size ? size : 1);
}
WIN("KERNEL32.dll", void *, LocalReAlloc, void *p, SIZE_T size, UINT flags) {
    size_t old = p ? malloc_size(p) : 0;
    void *q = realloc(p, size ? size : 1);
    size_t now = q ? malloc_size(q) : 0;
    if (q && (flags & LMEM_ZEROINIT) && now > old) memset((char *)q + old, 0, now - old);
    return q;
}
WIN("KERNEL32.dll", void *, LocalFree, void *p) { free(p); return NULL; }
WIN("KERNEL32.dll", void *, GlobalAlloc, UINT flags, SIZE_T size) {
    if (flags & 0x2) ph_log("GlobalAlloc: GMEM_MOVEABLE treated as fixed");
    return (flags & LMEM_ZEROINIT) ? calloc(1, size ? size : 1) : malloc(size ? size : 1);
}
WIN("KERNEL32.dll", void *, GlobalFree, void *p) { free(p); return NULL; }

// ---- virtual memory ------------------------------------------------------------------------------------------------
#define MEM_COMMIT 0x1000
#define MEM_RESERVE 0x2000
#define MEM_DECOMMIT 0x4000
#define MEM_RELEASE 0x8000
#define MEM_FREE 0x10000
#define MEM_PRIVATE 0x20000
#define MEM_MAPPED 0x40000
#define MEM_RESET 0x80000
#define MEM_IMAGE 0x1000000
#define PAGE_NOACCESS 0x01
#define PAGE_READONLY 0x02
#define PAGE_READWRITE 0x04
#define PAGE_WRITECOPY 0x08
#define PAGE_EXECUTE 0x10
#define PAGE_EXECUTE_READ 0x20
#define PAGE_EXECUTE_READWRITE 0x40
#define PAGE_EXECUTE_WRITECOPY 0x80
#define PAGE_GUARD 0x100
#define PG 4096ull
#define GRANULARITY 65536ull

typedef struct region {
    uint64_t base, size;
    DWORD alloc_protect, type;
    uint16_t *prot;  // per page: 0 = reserved (not committed), else PAGE_* value
    struct region *next;
} region;

static region *regions;
static pthread_mutex_t vm_lock = PTHREAD_MUTEX_INITIALIZER;

static int to_posix(DWORD p) {
    int prot;
    switch (p & 0xff) {
    case PAGE_NOACCESS: prot = PROT_NONE; break;
    case PAGE_READONLY: prot = PROT_READ; break;
    case PAGE_READWRITE: case PAGE_WRITECOPY: prot = PROT_READ | PROT_WRITE; break;
    case PAGE_EXECUTE: case PAGE_EXECUTE_READ: prot = PROT_READ | PROT_EXEC; break;
    case PAGE_EXECUTE_READWRITE: prot = PROT_READ | PROT_WRITE | PROT_EXEC; break;
    default: prot = PROT_READ | PROT_WRITE; break;
    }
#if PH_NATIVE
    prot &= ~PROT_EXEC;  // nothing executes from DLL memory: never map it executable
#endif
    return prot;
}

static region *find_region(uint64_t a) {
    for (region *r = regions; r; r = r->next)
        if (a >= r->base && a < r->base + r->size) return r;
    return NULL;
}

// Host protections for the host pages overlapping [start, end) of r, from r's per-page (4 KB) protections. On arm64 a
// host page is 16 KB, four Windows pages: it gets the most permissive of them, so no access the DLL expects to work
// faults (an access the DLL expects to fault then works: guard pages are not exact there).
static void apply_prot(region *r, uint64_t start, uint64_t end) {
    uint64_t hp = (uint64_t)getpagesize();
    uint64_t a = start & ~(hp - 1), run = a;
    int run_prot = -1;
    end = (end + hp - 1) & ~(hp - 1);
    for (; a <= end; a += hp) {
        int prot = 0;
        if (a < end)
            for (uint64_t w = a; w < a + hp; w += PG) {
                if (w < r->base || w >= r->base + r->size) prot |= PROT_READ | PROT_WRITE;  // not ours: keep usable
                else if (r->prot[(w - r->base) / PG]) prot |= to_posix(r->prot[(w - r->base) / PG]);
            }
        if (a == end || prot != run_prot) {
            if (run_prot >= 0 && a > run) mprotect((void *)run, a - run, run_prot);
            run = a, run_prot = prot;
        }
    }
}

static region *add_region(uint64_t base, uint64_t size, DWORD protect, DWORD type) {
    region *r = calloc(1, sizeof *r);
    r->base = base, r->size = size, r->alloc_protect = protect, r->type = type;
    r->prot = calloc(size / PG, sizeof *r->prot);
    r->next = regions;
    regions = r;
    return r;
}

// The DLL image is a MEM_IMAGE region with per-section protections.
void ph_vm_register_image(const ph_image *img) {
    pthread_mutex_lock(&vm_lock);
    uint64_t size = (img->size + PG - 1) & ~(PG - 1);
    region *r = add_region((uint64_t)img->base, size, PAGE_EXECUTE_WRITECOPY, MEM_IMAGE);
    for (uint64_t i = 0; i < size / PG; i++) r->prot[i] = PAGE_READONLY;
    for (int s = 0; s < img->nsections; s++) {
        DWORD c = img->sections[s].characteristics, p = PAGE_READONLY;
        if ((c & 0x20000000) && (c & 0x80000000)) p = PAGE_EXECUTE_READWRITE;
        else if (c & 0x20000000) p = PAGE_EXECUTE_READ;
        else if (c & 0x80000000) p = PAGE_READWRITE;
        uint64_t first = img->sections[s].rva / PG, n = (img->sections[s].vsize + PG - 1) / PG;
        for (uint64_t i = first; i < first + n && i < size / PG; i++) r->prot[i] = (uint16_t)p;
    }
    pthread_mutex_unlock(&vm_lock);
}

WIN("KERNEL32.dll", void *, VirtualAlloc, void *addr, SIZE_T size, DWORD type, DWORD protect) {
    TRACE("VirtualAlloc(%p, 0x%llx, 0x%x, 0x%x)", addr, (unsigned long long)size, type, protect);
    if (!size) { ph_set_last_error(ERROR_INVALID_PARAMETER); return NULL; }
    pthread_mutex_lock(&vm_lock);
    void *result = NULL;
    if (type & MEM_RESET) {  // contents no longer needed; keep the pages
        result = addr;
        madvise(addr, size, MADV_FREE);
        goto out;
    }
    region *r = addr ? find_region((uint64_t)addr) : NULL;
    if (r && !(type & MEM_RESERVE)) {  // commit inside an existing reservation
        uint64_t start = (uint64_t)addr & ~(PG - 1), end = ((uint64_t)addr + size + PG - 1) & ~(PG - 1);
        if (end > r->base + r->size) { ph_set_last_error(ERROR_INVALID_ADDRESS); goto out; }
        for (uint64_t a = start; a < end; a += PG) r->prot[(a - r->base) / PG] = (uint16_t)protect;
        apply_prot(r, start, end);
        result = (void *)start;
        goto out;
    }
    if (!(type & (MEM_RESERVE | MEM_COMMIT))) { ph_set_last_error(ERROR_INVALID_PARAMETER); goto out; }
    uint64_t len = (size + PG - 1) & ~(PG - 1);
    int prot = (type & MEM_COMMIT) ? to_posix(protect) : PROT_NONE;
    uint8_t *p;
    if (addr) {
        uint64_t want = (uint64_t)addr & ~(GRANULARITY - 1);
        len = (((uint64_t)addr + size + PG - 1) & ~(PG - 1)) - want;
        p = mmap((void *)want, len, prot, MAP_PRIVATE | MAP_ANON, -1, 0);
        if (p != MAP_FAILED && (uint64_t)p != want) { munmap(p, len); p = MAP_FAILED; }
    } else {
        uint8_t *raw = mmap(NULL, len + GRANULARITY, prot, MAP_PRIVATE | MAP_ANON, -1, 0);
        p = raw;
        if (raw != MAP_FAILED) {
            p = (uint8_t *)(((uint64_t)raw + GRANULARITY - 1) & ~(GRANULARITY - 1));
            if (p > raw) munmap(raw, p - raw);
            uint8_t *end = raw + len + GRANULARITY;
            if (end > p + len) munmap(p + len, end - (p + len));
        }
    }
    if (p == MAP_FAILED) { ph_set_last_error(ERROR_NOT_ENOUGH_MEMORY); goto out; }
    r = add_region((uint64_t)p, len, protect, MEM_PRIVATE);
    if (type & MEM_COMMIT)
        for (uint64_t i = 0; i < len / PG; i++) r->prot[i] = (uint16_t)protect;
    result = p;
out:
    pthread_mutex_unlock(&vm_lock);
    return result;
}

WIN("KERNEL32.dll", BOOL, VirtualFree, void *addr, SIZE_T size, DWORD type) {
    TRACE("VirtualFree(%p, 0x%llx, 0x%x)", addr, (unsigned long long)size, type);
    pthread_mutex_lock(&vm_lock);
    BOOL ok = FALSE;
    region *r = find_region((uint64_t)addr);
    if (!r || r->type == MEM_IMAGE) { ph_set_last_error(ERROR_INVALID_ADDRESS); goto out; }
    if (type & MEM_RELEASE) {
        if ((uint64_t)addr != r->base || size) { ph_set_last_error(ERROR_INVALID_PARAMETER); goto out; }
        munmap((void *)r->base, r->size);
        for (region **pp = &regions; *pp; pp = &(*pp)->next)
            if (*pp == r) { *pp = r->next; break; }
        free(r->prot);
        free(r);
        ok = TRUE;
    } else if (type & MEM_DECOMMIT) {
        uint64_t start = (uint64_t)addr & ~(PG - 1);
        uint64_t end = size ? (((uint64_t)addr + size + PG - 1) & ~(PG - 1)) : r->base + r->size;
        uint64_t hp = (uint64_t)getpagesize(), hstart = (start + hp - 1) & ~(hp - 1), hend = end & ~(hp - 1);
        if (hend > hstart)  // whole host pages: fresh zero pages
            mmap((void *)hstart, hend - hstart, PROT_NONE, MAP_PRIVATE | MAP_ANON | MAP_FIXED, -1, 0);
        for (uint64_t a = start; a < end; a += PG) {
            if ((a < hstart || a >= hend) && r->prot[(a - r->base) / PG] && (to_posix(r->prot[(a - r->base) / PG]) & PROT_WRITE))
                memset((void *)a, 0, PG);  // part of a host page that stays mapped (arm64): clear it
            r->prot[(a - r->base) / PG] = 0;
        }
        apply_prot(r, start, end);
        ok = TRUE;
    } else ph_set_last_error(ERROR_INVALID_PARAMETER);
out:
    pthread_mutex_unlock(&vm_lock);
    return ok;
}

WIN("KERNEL32.dll", BOOL, VirtualProtect, void *addr, SIZE_T size, DWORD protect, DWORD *old) {
    TRACE("VirtualProtect(%p, 0x%llx, 0x%x)", addr, (unsigned long long)size, protect);
    uint64_t start = (uint64_t)addr & ~(PG - 1), end = ((uint64_t)addr + size + PG - 1) & ~(PG - 1);
    pthread_mutex_lock(&vm_lock);
    region *r = find_region(start);
    DWORD prev = r ? r->prot[(start - r->base) / PG] : PAGE_READWRITE;
    if (r) {
        for (uint64_t a = start; a < end && a < r->base + r->size; a += PG) r->prot[(a - r->base) / PG] = (uint16_t)protect;
        apply_prot(r, start, end);
    } else {  // memory pehost did not allocate through VirtualAlloc: whole host pages only
        uint64_t hp = (uint64_t)getpagesize(), hstart = (start + hp - 1) & ~(hp - 1), hend = end & ~(hp - 1);
        if (hend > hstart && mprotect((void *)hstart, hend - hstart, to_posix(protect))) {
            pthread_mutex_unlock(&vm_lock);
            ph_set_last_error(ph_errno_to_win(errno));
            return FALSE;
        }
    }
    pthread_mutex_unlock(&vm_lock);
    if (old) *old = prev ? prev : PAGE_NOACCESS;
    return TRUE;
}

typedef struct {
    uint64_t BaseAddress, AllocationBase;
    DWORD AllocationProtect;
    WORD PartitionId;
    uint64_t RegionSize;
    DWORD State, Protect, Type;
} MBI;

extern bool ph_stack_of(uint64_t addr, uint64_t *low, uint64_t *high);  // k32_thread.c

static DWORD from_mach(vm_prot_t p) {
    if ((p & VM_PROT_EXECUTE) && (p & VM_PROT_WRITE)) return PAGE_EXECUTE_READWRITE;
    if (p & VM_PROT_EXECUTE) return PAGE_EXECUTE_READ;
    if (p & VM_PROT_WRITE) return PAGE_READWRITE;
    if (p & VM_PROT_READ) return PAGE_READONLY;
    return PAGE_NOACCESS;
}

WIN("KERNEL32.dll", SIZE_T, VirtualQuery, const void *addr, MBI *mbi, SIZE_T len) {
    if (len < sizeof *mbi) { ph_set_last_error(ERROR_INSUFFICIENT_BUFFER); return 0; }
    uint64_t page = (uint64_t)addr & ~(PG - 1);
    memset(mbi, 0, sizeof *mbi);
    mbi->BaseAddress = page;
    pthread_mutex_lock(&vm_lock);
    region *r = find_region(page);
    if (r) {
        uint64_t i = (page - r->base) / PG, n = r->size / PG, j = i;
        while (j < n && r->prot[j] == r->prot[i]) j++;
        mbi->AllocationBase = r->base;
        mbi->AllocationProtect = r->alloc_protect;
        mbi->RegionSize = (j - i) * PG;
        mbi->State = r->prot[i] ? MEM_COMMIT : MEM_RESERVE;
        mbi->Protect = r->prot[i];
        mbi->Type = r->type;
        pthread_mutex_unlock(&vm_lock);
        return sizeof *mbi;
    }
    pthread_mutex_unlock(&vm_lock);
    uint64_t lo, hi;
    if (ph_stack_of(page, &lo, &hi)) {  // a thread stack: committed and writable up to its top
        mbi->AllocationBase = lo;
        mbi->AllocationProtect = PAGE_READWRITE;
        mbi->RegionSize = hi - page;
        mbi->State = MEM_COMMIT;
        mbi->Protect = PAGE_READWRITE;
        mbi->Type = MEM_PRIVATE;
        return sizeof *mbi;
    }
    mach_vm_address_t a = page;
    mach_vm_size_t sz = 0;
    vm_region_basic_info_data_64_t info;
    mach_msg_type_number_t count = VM_REGION_BASIC_INFO_COUNT_64;
    mach_port_t obj;
    kern_return_t kr = mach_vm_region(mach_task_self(), &a, &sz, VM_REGION_BASIC_INFO_64, (vm_region_info_t)&info,
                                      &count, &obj);
    if (kr != KERN_SUCCESS || a > page) {  // free up to the next region
        mbi->RegionSize = kr == KERN_SUCCESS ? a - page : 0x10000;
        mbi->State = MEM_FREE;
        mbi->Protect = PAGE_NOACCESS;
        return sizeof *mbi;
    }
    mbi->AllocationBase = a;
    mbi->AllocationProtect = from_mach(info.protection);
    mbi->RegionSize = a + sz - page;
    mbi->State = MEM_COMMIT;
    mbi->Protect = from_mach(info.protection);
    mbi->Type = info.shared ? MEM_MAPPED : MEM_PRIVATE;
    return sizeof *mbi;
}

// ---- file mappings -------------------------------------------------------------------------------------------------
extern int ph_file_fd(HANDLE h);  // k32_file.c

typedef struct {
    ph_handle h;
    int fd;  // dup'd, or -1 for pagefile-backed
    DWORD protect;
    uint64_t size;
} mapping;

static void mapping_close(ph_handle *h) {
    mapping *m = (mapping *)h;
    if (m->fd >= 0) close(m->fd);
    free(m);
}

WIN("KERNEL32.dll", HANDLE, CreateFileMappingW, HANDLE file, void *sa, DWORD protect, DWORD size_hi, DWORD size_lo,
    LPCWSTR name) {
    (void)sa;
    if (name) ph_log("CreateFileMappingW: named mappings are not shared");
    mapping *m = calloc(1, sizeof *m);
    m->h.kind = H_MAPPING;
    m->h.close = mapping_close;
    m->protect = protect;
    m->size = ((uint64_t)size_hi << 32) | size_lo;
    m->fd = -1;
    if (file != INVALID_HANDLE_VALUE) {
        int fd = ph_file_fd(file);
        if (fd < 0) { free(m); return NULL; }
        m->fd = dup(fd);
    }
    return ph_handle_new(&m->h);
}

WIN("KERNEL32.dll", HANDLE, OpenFileMappingW, DWORD access, BOOL inherit, LPCWSTR name) {
    (void)access, (void)inherit, (void)name;
    ph_set_last_error(ERROR_FILE_NOT_FOUND);
    return NULL;
}

typedef struct view { uint64_t base, len; struct view *next; } view;
static view *views;

WIN("KERNEL32.dll", void *, MapViewOfFile, HANDLE hmap, DWORD access, DWORD off_hi, DWORD off_lo, SIZE_T len) {
    mapping *m = (mapping *)ph_handle_get(hmap, H_MAPPING);
    if (!m) return NULL;
    uint64_t off = ((uint64_t)off_hi << 32) | off_lo;
    if (!len) {
        if (m->fd >= 0) {
            off_t end = lseek(m->fd, 0, SEEK_END);
            len = (m->size ? m->size : (uint64_t)end) - off;
        } else len = m->size - off;
    }
    int prot = PROT_READ;
    bool copy = (access & 0x1);                       // FILE_MAP_COPY
    if (access & 0x2) prot |= PROT_WRITE;              // FILE_MAP_WRITE
    if (access & 0x20) prot |= PROT_EXEC;              // FILE_MAP_EXECUTE
    if (copy) prot |= PROT_WRITE;
    void *p = m->fd >= 0 ? mmap(NULL, len, prot, copy ? MAP_PRIVATE : MAP_SHARED, m->fd, (off_t)off)
                         : mmap(NULL, len, prot, MAP_SHARED | MAP_ANON, -1, 0);
    if (p == MAP_FAILED) { ph_set_last_error(ph_errno_to_win(errno)); return NULL; }
    view *v = malloc(sizeof *v);
    pthread_mutex_lock(&vm_lock);
    *v = (view){(uint64_t)p, len, views};
    views = v;
    pthread_mutex_unlock(&vm_lock);
    return p;
}

WIN("KERNEL32.dll", BOOL, UnmapViewOfFile, const void *p) {
    pthread_mutex_lock(&vm_lock);
    for (view **pp = &views; *pp; pp = &(*pp)->next)
        if ((*pp)->base == (uint64_t)p) {
            view *v = *pp;
            *pp = v->next;
            pthread_mutex_unlock(&vm_lock);
            munmap((void *)v->base, v->len);
            free(v);
            return TRUE;
        }
    pthread_mutex_unlock(&vm_lock);
    ph_set_last_error(ERROR_INVALID_ADDRESS);
    return FALSE;
}

#if PH_NATIVE
#include "bridges/k32_mem.inc"  // generated by tools/gen_bridges.py
#endif

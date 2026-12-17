// Code pages, string conversion and a fixed en-US locale. The ANSI and OEM code pages are UTF-8 (65001).
#include "pehost.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wctype.h>

#define CP_ACP 0
#define CP_OEMCP 1
#define CP_THREAD_ACP 3
#define CP_UTF8 65001

static bool is_utf8(UINT cp) { return cp == CP_ACP || cp == CP_OEMCP || cp == CP_THREAD_ACP || cp == CP_UTF8 || cp == 2; }
static bool is_single_byte(UINT cp) { return cp == 1252 || cp == 28591 || cp == 20127 || cp == 437 || cp == 850; }

WIN("KERNEL32.dll", UINT, GetACP, void) { return CP_UTF8; }
WIN("KERNEL32.dll", UINT, GetOEMCP, void) { return CP_UTF8; }
WIN("KERNEL32.dll", BOOL, IsValidCodePage, UINT cp) { return is_utf8(cp) || is_single_byte(cp); }

WIN("KERNEL32.dll", BOOL, GetCPInfo, UINT cp, uint8_t *info) {
    if (!is_utf8(cp) && !is_single_byte(cp)) { ph_set_last_error(ERROR_INVALID_PARAMETER); return FALSE; }
    memset(info, 0, 20);
    UINT max = is_utf8(cp) ? 4 : 1;
    memcpy(info, &max, 4);
    info[4] = '?';
    return TRUE;
}

WIN("KERNEL32.dll", int, MultiByteToWideChar, UINT cp, DWORD flags, const char *src, int srclen, WCHAR *dst,
    int dstlen) {
    (void)flags;
    if (!src || srclen == 0) { ph_set_last_error(ERROR_INVALID_PARAMETER); return 0; }
    if (srclen < 0) srclen = (int)strlen(src) + 1;
    int need;
    if (is_utf8(cp)) {
        need = ph_utf8_to_utf16_buf(src, srclen, NULL, 0);
        if (dstlen && need > dstlen) { ph_set_last_error(ERROR_INSUFFICIENT_BUFFER); return 0; }
        if (dstlen) ph_utf8_to_utf16_buf(src, srclen, dst, dstlen);
    } else if (is_single_byte(cp)) {
        need = srclen;
        if (dstlen && need > dstlen) { ph_set_last_error(ERROR_INSUFFICIENT_BUFFER); return 0; }
        if (dstlen) for (int i = 0; i < srclen; i++) dst[i] = (unsigned char)src[i];
    } else {
        ph_log("MultiByteToWideChar: code page %u not supported", cp);
        ph_set_last_error(ERROR_INVALID_PARAMETER);
        return 0;
    }
    return need;
}

WIN("KERNEL32.dll", int, WideCharToMultiByte, UINT cp, DWORD flags, const WCHAR *src, int srclen, char *dst,
    int dstlen, const char *defchar, BOOL *used_default) {
    (void)flags;
    if (used_default) *used_default = FALSE;
    if (!src || srclen == 0) { ph_set_last_error(ERROR_INVALID_PARAMETER); return 0; }
    if (srclen < 0) srclen = (int)ph_wcslen(src) + 1;
    int need;
    if (is_utf8(cp)) {
        need = ph_utf16_to_utf8_buf(src, srclen, NULL, 0);
        if (dstlen && need > dstlen) { ph_set_last_error(ERROR_INSUFFICIENT_BUFFER); return 0; }
        if (dstlen) ph_utf16_to_utf8_buf(src, srclen, dst, dstlen);
    } else if (is_single_byte(cp)) {
        need = srclen;
        if (dstlen && need > dstlen) { ph_set_last_error(ERROR_INSUFFICIENT_BUFFER); return 0; }
        if (dstlen)
            for (int i = 0; i < srclen; i++) {
                bool fits = src[i] < (cp == 20127 ? 0x80 : 0x100);
                dst[i] = fits ? (char)src[i] : (defchar ? *defchar : '?');
                if (!fits && used_default) *used_default = TRUE;
            }
    } else {
        ph_log("WideCharToMultiByte: code page %u not supported", cp);
        ph_set_last_error(ERROR_INVALID_PARAMETER);
        return 0;
    }
    return need;
}

// ---- locale --------------------------------------------------------------------------------------------------------
WIN("KERNEL32.dll", LCID, GetUserDefaultLCID, void) { return 0x409; }
WIN("KERNEL32.dll", LCID, GetThreadLocale, void) { return 0x409; }
WIN("KERNEL32.dll", BOOL, IsValidLocale, LCID lcid, DWORD flags) { (void)lcid, (void)flags; return TRUE; }

WIN("KERNEL32.dll", BOOL, EnumSystemLocalesW, BOOL WINAPI (*cb)(WCHAR *), DWORD flags) {
    (void)flags;
    WCHAR name[] = {'0', '0', '0', '0', '0', '4', '0', '9', 0};
    GCALL(cb, name);
    return TRUE;
}

static const char *const day_names[] = {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"};
static const char *const month_names[] = {"January", "February", "March",     "April",   "May",      "June",
                                          "July",    "August",   "September", "October", "November", "December"};

static const char *locale_value(DWORD type) {
    static char abbrev[8];
    DWORD t = type & 0xffff;
    if (t >= 0x2a && t <= 0x30) return day_names[t - 0x2a];      // LOCALE_SDAYNAME1..7
    if (t >= 0x31 && t <= 0x37) {                                 // LOCALE_SABBREVDAYNAME1..7
        snprintf(abbrev, sizeof abbrev, "%.3s", day_names[t - 0x31]);
        return abbrev;
    }
    if (t >= 0x38 && t <= 0x43) return month_names[t - 0x38];    // LOCALE_SMONTHNAME1..12
    if (t >= 0x44 && t <= 0x4f) {                                 // LOCALE_SABBREVMONTHNAME1..12
        snprintf(abbrev, sizeof abbrev, "%.3s", month_names[t - 0x44]);
        return abbrev;
    }
    switch (t) {
    case 0x15: return "USD";            // LOCALE_SINTLSYMBOL
    case 0x16: return ".";              // LOCALE_SMONDECIMALSEP
    case 0x17: return ",";              // LOCALE_SMONTHOUSANDSEP
    case 0x18: return "3;0";            // LOCALE_SMONGROUPING
    case 0x19: case 0x1a: return "2";   // LOCALE_ICURRDIGITS, LOCALE_IINTLCURRDIGITS
    case 0x1f: return "M/d/yyyy";       // LOCALE_SSHORTDATE
    case 0x20: return "dddd, MMMM d, yyyy";  // LOCALE_SLONGDATE
    case 0x28: return "AM";             // LOCALE_S1159
    case 0x29: return "PM";             // LOCALE_S2359
    case 0x50: return "";               // LOCALE_SPOSITIVESIGN
    case 0x51: return "-";              // LOCALE_SNEGATIVESIGN
    case 0x52: return "3";              // LOCALE_IPOSSIGNPOSN
    case 0x53: return "0";              // LOCALE_INEGSIGNPOSN
    case 0x54: case 0x56: return "1";   // LOCALE_IPOSSYMPRECEDES, LOCALE_INEGSYMPRECEDES
    case 0x55: case 0x57: return "0";   // LOCALE_IPOSSEPBYSPACE, LOCALE_INEGSEPBYSPACE
    case 0x1003: return "h:mm:ss tt";   // LOCALE_STIMEFORMAT
    }
    switch (t) {
    case 0x01: return "0409";           // LOCALE_ILANGUAGE
    case 0x02: return "English (United States)";
    case 0x03: return "ENU";            // LOCALE_SABBREVLANGNAME
    case 0x05: return "1";              // LOCALE_ICOUNTRY
    case 0x07: return "USA";            // LOCALE_SABBREVCTRYNAME
    case 0x0b: return "65001";          // LOCALE_IDEFAULTCODEPAGE
    case 0x0c: return ",";              // LOCALE_SLIST
    case 0x0e: return ".";              // LOCALE_SDECIMAL
    case 0x0f: return ",";              // LOCALE_STHOUSAND
    case 0x10: return "3;0";            // LOCALE_SGROUPING
    case 0x14: return "$";              // LOCALE_SCURRENCY
    case 0x59: return "en";             // LOCALE_SISO639LANGNAME
    case 0x5a: return "US";             // LOCALE_SISO3166CTRYNAME
    case 0x5c: return "en-US";          // LOCALE_SNAME
    case 0x1001: return "English";      // LOCALE_SENGLANGUAGE
    case 0x1002: return "United States";  // LOCALE_SENGCOUNTRY
    case 0x1004: return "65001";        // LOCALE_IDEFAULTANSICODEPAGE
    case 0x1009: return "1";            // LOCALE_IDEFAULTCALENDAR
    case 0x100c: return "0";            // LOCALE_IFIRSTDAYOFWEEK
    default: return NULL;
    }
}

static int locale_info(DWORD type, WCHAR *buf, int n) {
    const char *v = locale_value(type);
    if (!v) {
        ph_log("GetLocaleInfo: type 0x%x not supported", type);
        ph_set_last_error(ERROR_INVALID_FLAGS);
        return 0;
    }
    if (type & 0x20000000) {  // LOCALE_RETURN_NUMBER
        if (n < 2) { ph_set_last_error(ERROR_INSUFFICIENT_BUFFER); return n ? 0 : 2; }
        DWORD num = (DWORD)strtoul(v, NULL, 10);
        memcpy(buf, &num, 4);
        return 2;
    }
    WCHAR *w = ph_utf8_to_utf16(v);
    int need = (int)ph_wcslen(w) + 1;
    if (n && need > n) { free(w); ph_set_last_error(ERROR_INSUFFICIENT_BUFFER); return 0; }
    if (n) memcpy(buf, w, need * 2);
    free(w);
    return need;
}

WIN("KERNEL32.dll", int, GetLocaleInfoW, LCID lcid, DWORD type, WCHAR *buf, int n) {
    (void)lcid;
    return locale_info(type, buf, n);
}
WIN("KERNEL32.dll", int, GetLocaleInfoEx, LPCWSTR name, DWORD type, WCHAR *buf, int n) {
    (void)name;
    return locale_info(type, buf, n);
}

// ---- character classes, case mapping and comparison ---------------------------------------------------------------
WIN("KERNEL32.dll", BOOL, GetStringTypeW, DWORD type, const WCHAR *src, int n, WORD *out) {
    if (n < 0) n = (int)ph_wcslen(src) + 1;
    for (int i = 0; i < n; i++) {
        wint_t c = src[i];
        WORD v = 0;
        if (type == 1) {  // CT_CTYPE1
            if (iswupper(c)) v |= 0x1;
            if (iswlower(c)) v |= 0x2;
            if (iswdigit(c)) v |= 0x4;
            if (iswspace(c)) v |= 0x8;
            if (iswpunct(c)) v |= 0x10;
            if (iswcntrl(c)) v |= 0x20;
            if (c == ' ' || c == '\t') v |= 0x40;
            if (iswxdigit(c)) v |= 0x80;
            if (iswalpha(c)) v |= 0x100;
            if (c) v |= 0x200;
        }
        out[i] = v;
    }
    return TRUE;
}

#define LCMAP_LOWERCASE 0x100
#define LCMAP_UPPERCASE 0x200
#define LCMAP_SORTKEY 0x400

static int lcmap(DWORD flags, const WCHAR *src, int n, WCHAR *dst, int dstlen) {
    if (n < 0) n = (int)ph_wcslen(src) + 1;
    if (flags & LCMAP_SORTKEY) {  // bytes: uppercase UTF-16BE, then a terminator
        int need = 2 * n + 1;
        uint8_t *out = (uint8_t *)dst;
        if (dstlen && need > dstlen) { ph_set_last_error(ERROR_INSUFFICIENT_BUFFER); return 0; }
        if (dstlen) {
            for (int i = 0; i < n; i++) {
                WCHAR c = (WCHAR)towupper(src[i]);
                out[2 * i] = c >> 8, out[2 * i + 1] = c & 0xff;
            }
            out[2 * n] = 0;
        }
        return need;
    }
    if (dstlen && n > dstlen) { ph_set_last_error(ERROR_INSUFFICIENT_BUFFER); return 0; }
    if (dstlen)
        for (int i = 0; i < n; i++)
            dst[i] = (flags & LCMAP_UPPERCASE) ? (WCHAR)towupper(src[i])
                   : (flags & LCMAP_LOWERCASE) ? (WCHAR)towlower(src[i]) : src[i];
    return n;
}

WIN("KERNEL32.dll", int, LCMapStringW, LCID lcid, DWORD flags, const WCHAR *src, int n, WCHAR *dst, int dstlen) {
    (void)lcid;
    return lcmap(flags, src, n, dst, dstlen);
}
WIN("KERNEL32.dll", int, LCMapStringEx, LPCWSTR name, DWORD flags, const WCHAR *src, int n, WCHAR *dst, int dstlen,
    void *ver, void *res, uint64_t sort) {
    (void)name, (void)ver, (void)res, (void)sort;
    return lcmap(flags, src, n, dst, dstlen);
}

static int compare(DWORD flags, const WCHAR *a, int na, const WCHAR *b, int nb) {
    if (na < 0) na = (int)ph_wcslen(a);
    if (nb < 0) nb = (int)ph_wcslen(b);
    for (int i = 0; i < na && i < nb; i++) {
        wint_t x = a[i], y = b[i];
        if (flags & 1) x = towlower(x), y = towlower(y);  // NORM_IGNORECASE
        if (x != y) return x < y ? 1 : 3;
    }
    return na == nb ? 2 : na < nb ? 1 : 3;  // CSTR_LESS_THAN, CSTR_EQUAL, CSTR_GREATER_THAN
}

WIN("KERNEL32.dll", int, CompareStringW, LCID lcid, DWORD flags, const WCHAR *a, int na, const WCHAR *b, int nb) {
    (void)lcid;
    return compare(flags, a, na, b, nb);
}
WIN("KERNEL32.dll", int, CompareStringEx, LPCWSTR name, DWORD flags, const WCHAR *a, int na, const WCHAR *b, int nb,
    void *ver, void *res, uint64_t sort) {
    (void)name, (void)ver, (void)res, (void)sort;
    return compare(flags, a, na, b, nb);
}
WIN("KERNEL32.dll", int, CompareStringOrdinal, const WCHAR *a, int na, const WCHAR *b, int nb, BOOL ignore_case) {
    return compare(ignore_case ? 1 : 0, a, na, b, nb);
}

#if PH_NATIVE
#include "bridges/k32_nls.inc"  // generated by tools/gen_bridges.py
#endif

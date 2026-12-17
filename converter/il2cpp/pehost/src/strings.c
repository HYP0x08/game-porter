// UTF-8 <-> UTF-16 and Windows <-> Mac paths. Windows paths use drive Z: for the Mac root, like Wine:
// "Z:\Users\me\game" <-> "/Users/me/game". Any other drive letter also maps to the root.
#include "pehost.h"

#include <stdlib.h>
#include <string.h>

size_t ph_wcslen(const WCHAR *s) {
    size_t n = 0;
    if (s) while (s[n]) n++;
    return n;
}

// Decodes one code point; invalid input yields U+FFFD and consumes one byte.
static uint32_t utf8_next(const unsigned char *s, int len, int *used) {
    unsigned c = s[0];
    if (c < 0x80) { *used = 1; return c; }
    int n = c >= 0xf0 ? 4 : c >= 0xe0 ? 3 : c >= 0xc0 ? 2 : 0;
    if (!n || n > len) { *used = 1; return 0xfffd; }
    uint32_t cp = c & (0x7f >> n);
    for (int i = 1; i < n; i++) {
        if ((s[i] & 0xc0) != 0x80) { *used = 1; return 0xfffd; }
        cp = cp << 6 | (s[i] & 0x3f);
    }
    *used = n;
    if ((n == 2 && cp < 0x80) || (n == 3 && cp < 0x800) || (n == 4 && (cp < 0x10000 || cp > 0x10ffff)) ||
        (cp >= 0xd800 && cp <= 0xdfff))
        return 0xfffd;
    return cp;
}

int ph_utf8_to_utf16_buf(const char *src, int slen, WCHAR *out, int outlen) {
    const unsigned char *s = (const unsigned char *)src;
    if (slen < 0) slen = (int)strlen(src) + 1;
    int n = 0;
    for (int i = 0; i < slen;) {
        int used;
        uint32_t cp = utf8_next(s + i, slen - i, &used);
        i += used;
        if (cp >= 0x10000) {
            if (out && n + 2 <= outlen) {
                out[n] = (WCHAR)(0xd800 + ((cp - 0x10000) >> 10));
                out[n + 1] = (WCHAR)(0xdc00 + ((cp - 0x10000) & 0x3ff));
            }
            n += 2;
        } else {
            if (out && n < outlen) out[n] = (WCHAR)cp;
            n++;
        }
    }
    return n;
}

int ph_utf16_to_utf8_buf(const WCHAR *s, int slen, char *out, int outlen) {
    if (slen < 0) slen = (int)ph_wcslen(s) + 1;
    int n = 0;
    for (int i = 0; i < slen; i++) {
        uint32_t cp = s[i];
        if (cp >= 0xd800 && cp < 0xdc00 && i + 1 < slen && s[i + 1] >= 0xdc00 && s[i + 1] < 0xe000) {
            cp = 0x10000 + ((cp - 0xd800) << 10) + (s[i + 1] - 0xdc00);
            i++;
        } else if (cp >= 0xd800 && cp < 0xe000) cp = 0xfffd;
        unsigned char b[4];
        int k;
        if (cp < 0x80) b[0] = (unsigned char)cp, k = 1;
        else if (cp < 0x800) b[0] = 0xc0 | cp >> 6, b[1] = 0x80 | (cp & 0x3f), k = 2;
        else if (cp < 0x10000) b[0] = 0xe0 | cp >> 12, b[1] = 0x80 | ((cp >> 6) & 0x3f), b[2] = 0x80 | (cp & 0x3f), k = 3;
        else b[0] = 0xf0 | cp >> 18, b[1] = 0x80 | ((cp >> 12) & 0x3f), b[2] = 0x80 | ((cp >> 6) & 0x3f), b[3] = 0x80 | (cp & 0x3f), k = 4;
        if (out && n + k <= outlen) memcpy(out + n, b, k);
        n += k;
    }
    return n;
}

char *ph_utf16_to_utf8(const WCHAR *s, int len) {
    if (!s) return NULL;
    if (len < 0) len = (int)ph_wcslen(s);
    int n = ph_utf16_to_utf8_buf(s, len, NULL, 0);
    char *out = malloc(n + 1);
    ph_utf16_to_utf8_buf(s, len, out, n);
    out[n] = 0;
    return out;
}

WCHAR *ph_utf8_to_utf16(const char *s) {
    if (!s) return NULL;
    int len = (int)strlen(s);
    int n = ph_utf8_to_utf16_buf(s, len, NULL, 0);
    WCHAR *out = malloc((n + 1) * sizeof *out);
    ph_utf8_to_utf16_buf(s, len, out, n);
    out[n] = 0;
    return out;
}

char *ph_win_to_mac_path(const WCHAR *path) {
    char *u = ph_utf16_to_utf8(path, -1);
    if (!u) return NULL;
    char *p = u;
    if (!strncmp(p, "\\\\?\\", 4) || !strncmp(p, "\\??\\", 4)) p += 4;
    bool drive = ((p[0] | 0x20) >= 'a' && (p[0] | 0x20) <= 'z' && p[1] == ':');
    if (drive) p += 2;
    char *out = malloc(strlen(p) + 2), *o = out;
    if (drive && p[0] != '\\' && p[0] != '/') *o++ = '/';  // "Z:foo" -> "/foo"
    for (; *p; p++) *o++ = *p == '\\' ? '/' : *p;
    *o = 0;
    if (!out[0]) strcpy(out, drive ? "/" : ".");
    free(u);
    return out;
}

WCHAR *ph_mac_to_win_path(const char *path) {
    size_t n = strlen(path);
    char *tmp = malloc(n + 3), *o = tmp;
    if (path[0] == '/') *o++ = 'Z', *o++ = ':';
    for (const char *p = path; *p; p++) *o++ = *p == '/' ? '\\' : *p;
    *o = 0;
    WCHAR *w = ph_utf8_to_utf16(tmp);
    free(tmp);
    return w;
}

int ph_copy_wstr_out(const WCHAR *s, WCHAR *buf, DWORD bufsize) {
    size_t n = ph_wcslen(s);
    if (!buf || bufsize <= n) return (int)n + 1;
    memcpy(buf, s, (n + 1) * sizeof *s);
    return (int)n;
}

/* yeptris_native.c — fused RFC 8259 -> PyObject (TODO.restructure/41).
 *
 * The port of the Ruby native materializer (yeptris-ruby's
 * json_ruby.c): a hand-driven descent over the exported scan kernels
 * (scan/json.h), NOT the visit vtable — the perf ledger measured the
 * vtable 2.2x slower in Ruby; the kernel descent is the proven
 * shape. One 8-byte-prefix key cache (item 38) holds INTERNED keys:
 * Python caches str hashes on the object and dict probes compare
 * repeated keys — identical objects make dict probes pointer-equal.
 *
 * Python 3.9+ ABI: the GIL builds compile with Py_LIMITED_API (abi3,
 * one wheel per platform); the free-threaded cpXYt build (PEP 703)
 * compiles against the interpreter's full 3.13+ C API instead — the
 * stable ABI has no free-threaded support. That build is multi-phase
 * initialized and declares Py_MOD_GIL_NOT_USED (yeptris-py#268), so
 * importing it never re-enables the GIL; the abi3 build keeps the
 * single-phase init the stable ABI allows.
 *
 * Thread safety: the process-wide caches (the key cache, the wire
 * cache, and the registered json module / wire-probe state) are the
 * only mutable shared state; each takes a PyMutex under the GIL-free
 * build (the macros compile to nothing under Py_LIMITED_API: abi3
 * wheels only load on GIL builds, where the GIL is the lock). Every
 * other binding is per-call stack state. No GC games: refcounting
 * replaces Ruby's page-growth mechanism. */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <float.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <windows.h>
#else
#include <dlfcn.h>
#ifndef RTLD_DEFAULT
#define RTLD_DEFAULT ((void*)0)
#endif
#endif

#include "scan/json.h"
#include "parse/scalars.h"

#if defined(_MSC_VER)
#define YEP_INLINE __forceinline
#elif defined(__GNUC__)
#define YEP_INLINE inline __attribute__((always_inline))
#else
#define YEP_INLINE inline
#endif

#define YEP_JP_MAX 1000
#define YEP_KC 1024

/* Free-threaded builds (PEP 703): the process-wide caches are shared
 * by every thread, so each access is a critical section. PyMutex is
 * the public 3.13+ lock (it coordinates with the GIL: a thread
 * holding the GIL releases it while parked). It is hidden under
 * Py_LIMITED_API 3.9, which is correct — abi3 wheels are GIL-build
 * only, so the GIL is the lock there and the macros compile to
 * nothing. */
#if !defined(Py_LIMITED_API) && PY_VERSION_HEX >= 0x030D0000
static PyMutex yep_kc_mu = {0};
static PyMutex yep_wc_mu = {0};
static PyMutex yep_state_mu = {0};
#define YEP_LOCK(mu) PyMutex_Lock(&(mu))
#define YEP_UNLOCK(mu) PyMutex_Unlock(&(mu))
#else
#define YEP_LOCK(mu) ((void)0)
#define YEP_UNLOCK(mu) ((void)0)
#endif

/* Does any of these 8 bytes need attention in a JSON string (< 0x20,
 * '"', '\\')? The byte-wise SWAR probes (the hasless form is exact
 * for n = 0x20). Shared by the string scanners: the wire encoder's
 * escape hunt and the parser's closing-quote hunt. */
static YEP_INLINE uint64_t yep_scan8(const char* q) {
    uint64_t w;
    memcpy(&w, q, 8);
    uint64_t ctl = (w - 0x2020202020202020ull) & ~w & 0x8080808080808080ull;
    uint64_t qq = w ^ 0x2222222222222222ull;
    uint64_t quo = (qq - 0x0101010101010101ull) & ~qq & 0x8080808080808080ull;
    uint64_t bs = w ^ 0x5c5c5c5c5c5c5c5cull;
    uint64_t bsl = (bs - 0x0101010101010101ull) & ~bs & 0x8080808080808080ull;
    return ctl | quo | bsl;
}

/* ---- the UTF-8 view of an exact str ---------------------------------
 *
 * PyUnicode_AsUTF8AndSize returns the object's own UTF-8 buffer with no
 * copy (ASCII: the compact object's data; anything else: the cached
 * UTF-8 form). It joined the stable ABI in 3.10, so with the 3.9 abi3
 * floor the headers do not declare it; the symbol exists in every
 * CPython runtime the wheels load on, so it is resolved once through
 * dlsym (a NULL probe keeps the copying PyUnicode_AsUTF8String
 * fallback: correct everywhere, just slower). */
typedef const char* (*yep_utf8_fn)(PyObject*, Py_ssize_t*);
static yep_utf8_fn yep_utf8_sym = NULL;
static int yep_utf8_tried = 0;

static void yep_resolve_utf8(void) {
    if (yep_utf8_tried) return;
    YEP_LOCK(yep_state_mu);
    if (!yep_utf8_tried) {
#if defined(_WIN32)
        {
            HMODULE hm = GetModuleHandleW(L"python3.dll");
            if (hm == NULL) hm = GetModuleHandleW(NULL);
            if (hm != NULL) {
                FARPROC proc = GetProcAddress(hm, "PyUnicode_AsUTF8AndSize");
                memcpy(&yep_utf8_sym, &proc, sizeof(yep_utf8_sym));
            }
        }
#else
        yep_utf8_sym = (yep_utf8_fn)dlsym(RTLD_DEFAULT, "PyUnicode_AsUTF8AndSize");
#endif
        yep_utf8_tried = 1;
    }
    YEP_UNLOCK(yep_state_mu);
}

/* Borrowed UTF-8 view of an exact str; *keep receives a new reference
 * when the fallback copied the bytes, NULL otherwise. */
static const char* yep_str_utf8(PyObject* s, Py_ssize_t* n, PyObject** keep) {
    *keep = NULL;
    yep_resolve_utf8();
    if (yep_utf8_sym != NULL) {
        const char* p = yep_utf8_sym(s, n);
        if (p == NULL) return NULL;
        return p;
    }
    PyObject* b = PyUnicode_AsUTF8String(s);
    if (b == NULL) return NULL;
    const char* p = PyBytes_AsString(b);
    if (p == NULL) {
        Py_DECREF(b);
        return NULL;
    }
    *n = PyBytes_Size(b);
    *keep = b;
    return p;
}

/* ---- the key cache --------------------------------------------------
 *
 * A process-wide direct-mapped table of INTERNED map keys keyed by
 * their UTF-8 bytes: a repeated key hands back the identical str
 * object, so dict probes take the pointer-equality fast path and the
 * key is decoded once. #249 sized a per-call table to the document
 * because zeroing and releasing a 72 KiB stack table cost ~1.3 us on
 * every parse -- but a process-wide table is never zeroed per call at
 * all: a slot replaces its occupant (dropping the old reference), so
 * at most YEP_KC keys are held and a warm interpreter answers repeated
 * keys without allocating a single str.
 *
 * Values decode directly: a value table was measured a net loss (the
 * unique strings of a large document evict the repeated ones, so every
 * insert paid the eviction's dealloc and the hit rate collapsed).
 * GIL-protected on the abi3 build; under free-threading the table is
 * a critical section (yep_kc_mu) and the decode runs outside it, so
 * the lock only guards the slot access. Keys longer than the copy
 * bound are not cache-eligible (they decode directly). */
#define YEP_KEY_MAX 48

typedef struct {
    uint64_t h;
    uint32_t len;
    char cp[YEP_KEY_MAX];
    PyObject* key; /* the table owns this reference; NULL = empty */
} kcent;

static kcent yep_kc[YEP_KC];

typedef struct {
    const char* p;
    size_t len;
    size_t i;
    char* scratch;
    size_t scratch_cap;
    int depth;
    int err;    /* 0 ok, -1 memory (Python error set), -2 syntax */
    size_t errpos;
} jp;

static PyObject* JSONDecodeError;
static int yep_cache_mode = 0; /* 0 on, 1 off (YEPTRIS_NATIVE_CACHE) */

static void jp_ws(jp* j) {
    while (j->i < j->len) {
        unsigned char c = (unsigned char)j->p[j->i];
        if (c == ' ' || c == '\t' || c == '\n' || c == '\r') j->i++;
        else break;
    }
}

static YEP_INLINE uint64_t yep_key_hash(const char* sp, size_t sl) {
    /* 8-byte-prefix mix (the leptris nametab trick, item 38): one
     * safe load of min(8, len) + multiply. */
    uint64_t k = 0;
    uint64_t take = (uint64_t)sl < 8 ? (uint64_t)sl : 8;
    memcpy(&k, sp, (size_t)take);
    k ^= (uint64_t)sl * 0x9E3779B97F4A7C15ull;
    k *= 0xC2B2AE3D27D4EB4Full;
    k ^= k >> 29;
    return k;
}

/* Lookup-or-intern one UTF-8 span in `tab` (mask = slots - 1). Answers
 * a NEW reference; on invalid UTF-8 sets *bad and returns NULL. */
static YEP_INLINE PyObject* yep_str_intern(kcent* tab, unsigned mask, const char* sp, size_t sl,
                                           int* bad) {
    uint64_t h = yep_key_hash(sp, sl);
    unsigned idx = (unsigned)(h & mask);
    YEP_LOCK(yep_kc_mu);
    kcent* e = &tab[idx];
    if (e->key != NULL && e->h == h && e->len == (uint32_t)sl && memcmp(e->cp, sp, sl) == 0) {
        PyObject* hit = e->key;
        Py_INCREF(hit);
        YEP_UNLOCK(yep_kc_mu);
        return hit;
    }
    YEP_UNLOCK(yep_kc_mu);
    PyObject* s = PyUnicode_DecodeUTF8(sp, (Py_ssize_t)sl, NULL);
    if (s == NULL) {
        PyErr_Clear();
        *bad = 1;
        return NULL;
    }
    /* NO interning: the cache itself returns the identical object for
     * repeated keys, so dict probes already take the pointer-equality
     * fast path — registering in the interned dict is pure overhead
     * on unique-key documents (measured 2x on a flat str:str corpus) */
    YEP_LOCK(yep_kc_mu);
    e = &tab[idx];
    PyObject* old = e->key;
    e->h = h;
    e->len = (uint32_t)sl;
    memcpy(e->cp, sp, sl);
    e->key = s; /* the table owns this reference */
    Py_INCREF(s);
    YEP_UNLOCK(yep_kc_mu);
    Py_XDECREF(old); /* a str: the dealloc runs outside the critical section */
    return s;
}

/* The closing quote of a string whose opening quote sits at p[i], or
 * (size_t)-1 (unterminated, a raw control byte, or an escape: the
 * caller hands the escape grammar to the engine kernel). */
static size_t jp_str_scan(const char* p, size_t len, size_t i) {
    size_t k = i + 1;
    while (k < len) {
        if (k + 8 <= len) {
            if (yep_scan8(p + k) == 0) {
                k += 8;
                continue;
            }
        }
        unsigned char c = (unsigned char)p[k];
        if (c == '"') return k;
        if (c == '\\' || c < 0x20) return (size_t)-1;
        k++;
    }
    return (size_t)-1;
}

static PyObject* jp_str(jp* j, int as_key) {
    size_t start = j->i, close = 0;
    int has_esc = 0;
    const char* sp;
    size_t sl;
    close = jp_str_scan(j->p, j->len, start);
    if (close != (size_t)-1) {
        sp = j->p + start + 1;
        sl = close - start - 1;
        j->i = close + 1;
        goto make;
    }
    /* escapes or a rejection: the engine kernel's grammar */
    if (!yep_json_string(j->p, j->len, &j->i, &close, &has_esc)) {
        j->err = -2;
        j->errpos = start;
        return NULL;
    }
    if (has_esc) {
        uint32_t span = (uint32_t)(close - start - 1);
        if ((size_t)span + 1 > j->scratch_cap) {
            size_t cap = j->scratch_cap ? j->scratch_cap : 64;
            while (cap < (size_t)span + 1) cap *= 2;
            char* ns = realloc(j->scratch, cap);
            if (ns == NULL) { j->err = -1; return NULL; }
            j->scratch = ns;
            j->scratch_cap = cap;
        }
        sl = yep_finish_double_into(j->p, (uint32_t)(start + 1), (uint32_t)close, j->scratch, span);
        sp = j->scratch;
    } else {
        sp = j->p + start + 1;
        sl = close - start - 1;
    }
make:;
    int bad = 0;
    PyObject* s = NULL;
    if (yep_cache_mode == 0 && as_key && sl <= YEP_KEY_MAX) {
        s = yep_str_intern(yep_kc, YEP_KC - 1, sp, sl, &bad);
    }
    if (s != NULL || bad) {
        if (bad) {
            j->err = -2;
            j->errpos = start;
        }
        return s;
    }
    s = PyUnicode_DecodeUTF8(sp, (Py_ssize_t)sl, NULL);
    if (s == NULL) {
        PyErr_Clear();
        j->err = -2;
        j->errpos = start;
        return NULL;
    }
    return s;
}

static PyObject* jp_num(jp* j) {
    size_t start = j->i;
    /* the compact integer fast path: -? (0 | [1-9][0-9]*) fitting int64
     * settles without the kernel call; anything else (fraction,
     * exponent, overflow, malformed) takes the engine kernel from the
     * original position so the grammar and error position are its own */
    {
        const char* p = j->p;
        size_t len = j->len;
        size_t k = start;
        int neg = 0;
        if (k < len && p[k] == '-') {
            neg = 1;
            k++;
        }
        if (k < len && (unsigned char)(p[k] - '0') < 10) {
            uint64_t u = 0;
            int overflow = 0;
            if (p[k] == '0') {
                u = 0;
                k++;
                if (k < len && ((unsigned char)(p[k] - '0') < 10)) overflow = 2; /* leading zero */
            } else {
                while (k < len && (unsigned char)(p[k] - '0') < 10) {
                    unsigned d = (unsigned)(p[k] - '0');
                    if (u > (UINT64_MAX - 9ull) / 10ull) {
                        overflow = 1;
                        break;
                    }
                    u = u * 10ull + d;
                    k++;
                }
            }
            if (overflow == 0 && k < len) {
                char c = p[k];
                if (c == '.' || c == 'e' || c == 'E') {
                    overflow = 1;
                } else if (c != ' ' && c != '\t' && c != '\n' && c != '\r' && c != ',' &&
                           c != ']' && c != '}' && c != ':') {
                    overflow = 1; /* "1x" is YAML, not JSON: the kernel rejects it */
                }
            }
            if (overflow == 0) {
                if (!neg && u <= (uint64_t)INT64_MAX) {
                    j->i = k;
                    return PyLong_FromLongLong((long long)u);
                }
                if (neg && u <= (uint64_t)INT64_MAX + 1ull) {
                    j->i = k;
                    if (u == (uint64_t)INT64_MAX + 1ull) return PyLong_FromLongLong(INT64_MIN);
                    return PyLong_FromLongLong(-(long long)u);
                }
            }
        }
    }
    int shape = 0;
    int64_t iv = 0;
    double dv = 0.0;
    /* the fused kernel: ONE grammar walk, values out */
    if (!yep_json_number_scan(j->p, j->len, &j->i, &shape, &iv, &dv)) {
        j->err = -2;
        j->errpos = start;
        return NULL;
    }
    if (shape == 0) return PyLong_FromLongLong(iv);
    if (shape == 1) return PyFloat_FromDouble(dv);
    /* integer text beyond int64: exact int from the validated span
     * (json.loads' behavior); absurd lengths degrade to double. */
    size_t n = j->i - start;
    if (n < 512) {
        char buf[512];
        memcpy(buf, j->p + start, n);
        buf[n] = '\0';
        return PyLong_FromString(buf, NULL, 10);
    }
    return PyFloat_FromDouble(dv);
}

static PyObject* jp_value_slow(jp* j);
/* A value at the cursor: the compact scalar cases (a string, a
 * non-negative number) settle without the dispatch call; everything
 * else -- containers, whitespace, literals, signs, errors -- takes
 * jp_value_slow. */
static YEP_INLINE PyObject* jp_value(jp* j) {
    if (j->depth >= YEP_JP_MAX) { j->err = -2; j->errpos = j->i; return NULL; }
    if (j->i < j->len) {
        char c = j->p[j->i];
        if (c == '"') return jp_str(j, 0);
        if (c >= '0' && c <= '9') return jp_num(j);
    }
    return jp_value_slow(j);
}

static PyObject* jp_object(jp* j);
static PyObject* jp_array(jp* j);

static YEP_INLINE int jp_is_ws(char c) {
    return c == ' ' || c == '\t' || c == '\n' || c == '\r';
}

static PyObject* jp_object(jp* j) {
    j->i++;
    j->depth++;
    PyObject* d = PyDict_New();
    if (d == NULL) { j->err = -1; j->depth--; return NULL; }
    if (j->i < j->len) {
        char c = j->p[j->i];
        if (c == '}') { j->i++; j->depth--; return d; }
        if (jp_is_ws(c)) {
            jp_ws(j);
            if (j->i < j->len && j->p[j->i] == '}') { j->i++; j->depth--; return d; }
        }
    }
    for (;;) {
        if (j->i < j->len && j->p[j->i] != '"') jp_ws(j);
        if (j->i >= j->len || j->p[j->i] != '"') { j->err = -2; j->errpos = j->i; goto fail; }
        PyObject* key = jp_str(j, 1);
        if (key == NULL) goto fail;
        if (j->i >= j->len || j->p[j->i] != ':') {
            jp_ws(j);
            if (j->i >= j->len || j->p[j->i] != ':') {
                Py_DECREF(key);
                j->err = -2;
                j->errpos = j->i;
                goto fail;
            }
        }
        j->i++;
        PyObject* val = jp_value(j);
        if (val == NULL) { Py_DECREF(key); goto fail; }
        int rc = PyDict_SetItem(d, key, val);
        Py_DECREF(key);
        Py_DECREF(val);
        if (rc < 0) { j->err = -1; goto fail; }
        if (j->i >= j->len) { j->err = -2; j->errpos = j->i; goto fail; }
        char sep = j->p[j->i];
        if (sep == ',') { j->i++; continue; }
        if (sep == '}') { j->i++; break; }
        jp_ws(j);
        if (j->i >= j->len) { j->err = -2; j->errpos = j->i; goto fail; }
        sep = j->p[j->i];
        if (sep == ',') { j->i++; continue; }
        if (sep == '}') { j->i++; break; }
        j->err = -2;
        j->errpos = j->i;
        goto fail;
    }
    j->depth--;
    return d;
fail:
    Py_DECREF(d);
    j->depth--;
    return NULL;
}

static PyObject* jp_array(jp* j) {
    j->i++;
    j->depth++;
    PyObject* a = PyList_New(0);
    if (a == NULL) { j->err = -1; j->depth--; return NULL; }
    if (j->i < j->len) {
        char c = j->p[j->i];
        if (c == ']') { j->i++; j->depth--; return a; }
        if (jp_is_ws(c)) {
            jp_ws(j);
            if (j->i < j->len && j->p[j->i] == ']') { j->i++; j->depth--; return a; }
        }
    }
    for (;;) {
        PyObject* v = jp_value(j);
        if (v == NULL) goto fail;
        int rc = PyList_Append(a, v);
        Py_DECREF(v);
        if (rc < 0) { j->err = -1; goto fail; }
        if (j->i >= j->len) { j->err = -2; j->errpos = j->i; goto fail; }
        char sep = j->p[j->i];
        if (sep == ',') { j->i++; continue; }
        if (sep == ']') { j->i++; break; }
        jp_ws(j);
        if (j->i >= j->len) { j->err = -2; j->errpos = j->i; goto fail; }
        sep = j->p[j->i];
        if (sep == ',') { j->i++; continue; }
        if (sep == ']') { j->i++; break; }
        j->err = -2;
        j->errpos = j->i;
        goto fail;
    }
    j->depth--;
    return a;
fail:
    Py_DECREF(a);
    j->depth--;
    return NULL;
}

static PyObject* jp_value_slow(jp* j) {
    if (j->depth >= YEP_JP_MAX) { j->err = -2; j->errpos = j->i; return NULL; }
    jp_ws(j);
    if (j->i >= j->len) { j->err = -2; j->errpos = j->i; return NULL; }
    char c = j->p[j->i];
    if (c == '{') return jp_object(j);
    if (c == '[') return jp_array(j);
    if (c == '"') return jp_str(j, 0);
    if (c == 't' || c == 'f' || c == 'n') {
        /* the literal words plus the kernel's delimiter set, inline */
        const char* p = j->p;
        size_t i = (size_t)j->i, len = j->len;
        size_t w = c == 't' ? 4 : (c == 'f' ? 5 : 4);
        const char* word = c == 't' ? "true" : (c == 'f' ? "false" : "null");
        if (len - i >= w && memcmp(p + i, word, w) == 0) {
            char d = i + w < len ? p[i + w] : 0;
            if (i + w >= len || d == ' ' || d == '\t' || d == '\n' || d == '\r' || d == ',' ||
                d == ']' || d == '}' || d == ':') {
                j->i = i + w;
                if (c == 't') Py_RETURN_TRUE;
                if (c == 'f') Py_RETURN_FALSE;
                Py_RETURN_NONE;
            }
        }
        if (!yep_json_literal(p, len, &j->i, word)) {
            j->err = -2;
            j->errpos = j->i;
            return NULL;
        }
        if (c == 't') Py_RETURN_TRUE;
        if (c == 'f') Py_RETURN_FALSE;
        Py_RETURN_NONE;
    }
    if (c == 'N' || c == 'I') {
        /* json.loads' non-standard constants (accepted by default):
         * NaN, Infinity — RFC 8259 rejects them, parity keeps them */
        const char* word = c == 'N' ? "NaN" : "Infinity";
        if (!yep_json_literal(j->p, j->len, &j->i, word)) {
            j->err = -2;
            j->errpos = j->i;
            return NULL;
        }
        return PyFloat_FromDouble(c == 'N' ? NAN : INFINITY);
    }
    if (c == '-' && j->i + 1 < j->len && j->p[j->i + 1] == 'I') {
        if (!yep_json_literal(j->p, j->len, &j->i, "-Infinity")) {
            j->err = -2;
            j->errpos = j->i;
            return NULL;
        }
        return PyFloat_FromDouble(-INFINITY);
    }
    if (c == '-' || (c >= '0' && c <= '9')) return jp_num(j);
    j->err = -2;
    j->errpos = j->i;
    return NULL;
}

static PyObject* loads_error(jp* j, const char* data, Py_ssize_t dlen) {
    if (j->err == -1 && PyErr_Occurred()) return NULL; /* memory: keep it */
    PyErr_Clear();
    PyObject* doc = PyUnicode_DecodeUTF8(data, dlen, "replace");
    if (doc == NULL) return NULL;
    PyObject* exc = PyObject_CallFunction(JSONDecodeError, "sOn", "invalid JSON",
                                          doc, (Py_ssize_t)j->errpos);
    Py_DECREF(doc);
    return exc; /* NULL propagates the call failure */
}

static PyObject* yep_loads_impl(PyObject* obj) {
    const char* data;
    Py_ssize_t dlen;
    PyObject* keepalive = NULL;
    if (PyUnicode_CheckExact(obj)) {
        /* the zero-copy UTF-8 view when the runtime exports it; the
         * copying AsUTF8String door is the fallback */
        Py_ssize_t n = 0;
        const char* p = NULL;
        yep_resolve_utf8();
        if (yep_utf8_sym != NULL) {
            p = yep_utf8_sym(obj, &n);
            if (p == NULL) return NULL; /* a lone surrogate: UnicodeEncodeError */
        }
        if (p != NULL) {
            data = p;
            dlen = n;
        } else {
            keepalive = PyUnicode_AsUTF8String(obj);
            if (keepalive == NULL) return NULL;
            data = PyBytes_AsString(keepalive);
            dlen = PyBytes_Size(keepalive);
        }
    } else if (PyUnicode_Check(obj)) {
        keepalive = PyUnicode_AsUTF8String(obj);
        if (keepalive == NULL) return NULL;
        data = PyBytes_AsString(keepalive);
        dlen = PyBytes_Size(keepalive);
    } else if (PyBytes_Check(obj)) {
        data = PyBytes_AsString(obj); /* limited-API safe (abi3 wheels) */
        dlen = PyBytes_Size(obj);
        if (data == NULL) return NULL;
    } else {
        PyErr_SetString(PyExc_TypeError, "loads() expects str or bytes");
        return NULL;
    }
    jp j;
    j.scratch = NULL;
    j.scratch_cap = 0;
    j.depth = 0;
    j.err = 0;
    j.errpos = 0;
    j.p = data;
    j.len = (size_t)dlen;
    j.i = 0;
    PyObject* v = jp_value(&j);
    if (v != NULL) {
        jp_ws(&j);
        if (j.i != (size_t)dlen) {
            j.err = -2;
            j.errpos = j.i;
            Py_DECREF(v);
            v = NULL;
        }
    }
    if (v == NULL) {
        /* `data` still points into `keepalive` (the str door's UTF-8
         * bytes when the fallback copied them): loads_error copies the
         * document text out of it, so the buffer must outlive that read
         * — releasing it before was a use-after-free on every str-input
         * error path, and on the trailing-content check above (the freed
         * block's bytes are whatever the allocator left there). */
        PyObject* exc = loads_error(&j, data, dlen);
        free(j.scratch);
        Py_XDECREF(keepalive); /* the parse never retains the input buffer */
        if (exc == NULL) return NULL;
        PyErr_SetObject(JSONDecodeError, exc);
        Py_DECREF(exc);
        return NULL;
    }
    free(j.scratch);
    Py_XDECREF(keepalive); /* the parse never retains the input buffer */
    return v;
}

static PyObject* py_loads(PyObject* self, PyObject* obj) {
    (void)self;
    return yep_loads_impl(obj);
}

/* The bound entry points: yeptris.json.loads / dumps are these C
 * functions when the extension is present (no Python frame on the hot
 * path). The keyword/hook forms and every declined case delegate to
 * the helpers json.py registers on the module through _set_json_module:
 *   _hooks_loads(s, parse_float, parse_int, parse_constant,
 *                object_hook, object_pairs_hook) -- stdlib delegation
 *   _dumps_slow(obj, compact) -- the stdlib wire route + entry walk
 *   _dumps_engine(obj, wire, compact) -- the canonical engine round trip
 *   _probe_canonical() / _canonical -- the once-per-process probe */
static PyObject* wire_encode_body(PyObject* obj, int compact, unsigned* flags_out);
static PyObject* yep_json_mod = NULL;
static int yep_wire_state = 0; /* 0 unprobed, 1 native trusted, 2 stdlib route */

static PyObject* py_set_json_module(PyObject* self, PyObject* mod) {
    (void)self;
    YEP_LOCK(yep_state_mu);
    PyObject* old = yep_json_mod;
    Py_INCREF(mod);
    yep_json_mod = mod;
    yep_wire_state = 0;
    YEP_UNLOCK(yep_state_mu);
    Py_XDECREF(old); /* outside the lock: a module dealloc runs Python code */
    Py_RETURN_NONE;
}

/* New reference to the registered yeptris.json module (NULL with the
 * RuntimeError set when _set_json_module has not run). The lock
 * guards only the pointer swap: the caller owns the reference, so a
 * concurrent re-registration cannot free the module underneath it. */
static PyObject* yep_json_mod_get(void) {
    YEP_LOCK(yep_state_mu);
    PyObject* mod = yep_json_mod;
    Py_XINCREF(mod);
    YEP_UNLOCK(yep_state_mu);
    if (mod == NULL) PyErr_SetString(PyExc_RuntimeError, "json module not registered");
    return mod;
}

static int yep_wire_state_get(void) {
    YEP_LOCK(yep_state_mu);
    int state = yep_wire_state;
    YEP_UNLOCK(yep_state_mu);
    return state;
}

/* Calls a json.py helper by attribute name; c == NULL stops the
 * argument list (PyObject_CallFunctionObjArgs' NUL terminator). */
static PyObject* yep_call_helper_mod(PyObject* mod, const char* name, PyObject* a, PyObject* b,
                                     PyObject* c) {
    PyObject* fn = PyObject_GetAttrString(mod, name);
    if (fn == NULL) return NULL;
    PyObject* res = PyObject_CallFunctionObjArgs(fn, a, b, c, NULL);
    Py_DECREF(fn);
    return res;
}

static PyObject* py_json_loads(PyObject* self, PyObject* args, PyObject* kwargs) {
    (void)self;
    PyObject* s;
    if (kwargs == NULL) {
        if (PyTuple_Size(args) != 1) {
            if (PyTuple_Size(args) == 0)
                PyErr_SetString(PyExc_TypeError, "loads() missing 1 required positional argument: 's'");
            else
                PyErr_SetString(PyExc_TypeError, "loads() takes 1 positional argument");
            return NULL;
        }
        s = PyTuple_GetItem(args, 0);
        return yep_loads_impl(s);
    }
    static char* kwlist[] = {"s",       "parse_float",    "parse_int",
                             "parse_constant", "object_hook", "object_pairs_hook", NULL};
    PyObject *pf = Py_None, *pi = Py_None, *pc = Py_None, *oh = Py_None, *oph = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|OOOOO:loads", kwlist, &s, &pf, &pi, &pc, &oh,
                                     &oph))
        return NULL;
    PyObject* hooks[5] = {pf, pi, pc, oh, oph};
    int any = 0;
    for (int k = 0; k < 5 && !any; k++) {
        if (hooks[k] != Py_None) {
            int t = PyObject_IsTrue(hooks[k]);
            if (t < 0) return NULL;
            if (t) any = 1;
        }
    }
    if (!any) return yep_loads_impl(s);
    PyObject* mod = yep_json_mod_get();
    if (mod == NULL) return NULL;
    PyObject* fn = PyObject_GetAttrString(mod, "_hooks_loads");
    Py_DECREF(mod);
    if (fn == NULL) return NULL;
    PyObject* res = PyObject_CallFunctionObjArgs(fn, s, pf, pi, pc, oh, oph, NULL);
    Py_DECREF(fn);
    return res;
}

static PyObject* py_json_dumps(PyObject* self, PyObject* args, PyObject* kwargs) {
    (void)self;
    PyObject* obj;
    int compact = 1;
    if (kwargs == NULL) {
        if (PyTuple_Size(args) != 1) {
            if (PyTuple_Size(args) == 0)
                PyErr_SetString(PyExc_TypeError, "dumps() missing 1 required positional argument: 'obj'");
            else
                PyErr_SetString(PyExc_TypeError, "dumps() takes 1 positional argument");
            return NULL;
        }
        obj = PyTuple_GetItem(args, 0);
    } else {
        static char* kwlist[] = {"obj", "compact", NULL};
        if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|p:dumps", kwlist, &obj, &compact)) return NULL;
    }
    PyObject* mod = yep_json_mod_get();
    if (mod == NULL) return NULL;
    int state = yep_wire_state_get();
    if (state == 0) {
        /* the trust-then-verify probe runs once (json._probe_native_wire);
         * a racing pair both probe -- the probe is pure -- and the first
         * stored verdict wins */
        PyObject* probe = PyObject_GetAttrString(mod, "_probe_native_wire");
        if (probe == NULL) {
            Py_DECREF(mod);
            return NULL;
        }
        PyObject* res = PyObject_CallObject(probe, NULL);
        Py_DECREF(probe);
        if (res == NULL) {
            Py_DECREF(mod);
            return NULL;
        }
        int ns = (res == Py_None) ? 2 : 1;
        Py_DECREF(res);
        YEP_LOCK(yep_state_mu);
        if (yep_wire_state == 0) yep_wire_state = ns;
        state = yep_wire_state;
        YEP_UNLOCK(yep_state_mu);
    }
    PyObject* cobj = compact ? Py_True : Py_False;
    PyObject* out;
    if (state == 2) {
        out = yep_call_helper_mod(mod, "_dumps_slow", obj, cobj, NULL);
        Py_DECREF(mod);
        return out;
    }
    unsigned flags = 0;
    PyObject* wire = wire_encode_body(obj, compact != 0, &flags);
    if (wire == NULL) {
        out = yep_call_helper_mod(mod, "_dumps_slow", obj, cobj, NULL);
        Py_DECREF(mod);
        return out;
    }
    if (flags == 0) {
        PyObject* can = PyObject_GetAttrString(mod, "_canonical");
        if (can == NULL) {
            Py_DECREF(wire);
            Py_DECREF(mod);
            return NULL;
        }
        if (can == Py_None) {
            Py_DECREF(can);
            PyObject* probe = PyObject_GetAttrString(mod, "_probe_canonical");
            if (probe == NULL) {
                Py_DECREF(wire);
                Py_DECREF(mod);
                return NULL;
            }
            PyObject* res = PyObject_CallObject(probe, NULL);
            Py_DECREF(probe);
            if (res == NULL) {
                Py_DECREF(wire);
                Py_DECREF(mod);
                return NULL;
            }
            if (PyObject_SetAttrString(mod, "_canonical", res) < 0) {
                Py_DECREF(res);
                Py_DECREF(wire);
                Py_DECREF(mod);
                return NULL;
            }
            can = res;
        }
        int ok = PyObject_IsTrue(can);
        Py_DECREF(can);
        if (ok < 0) {
            Py_DECREF(wire);
            Py_DECREF(mod);
            return NULL;
        }
        if (ok) {
            Py_DECREF(mod);
            return wire;
        }
    }
    out = yep_call_helper_mod(mod, "_dumps_engine", obj, wire, cobj);
    Py_DECREF(wire);
    Py_DECREF(mod);
    return out;
}

/* ---- the wire encoder (native dumps; yeptris-py#249) ------------------
 *
 * json.py's dump floor was CPython's _json C encoder -- which hands the
 * wire back as a CHUNK ITERATOR: every key, colon, comma and value is a
 * separate str object, collected and joined ("".join(enc(obj, 0))).
 * On the serialbench documents that is ~8x msgspec's direct-buffer
 * encoder (the "CPython host-encode floor" the issue names).
 *
 * This is the same tree walk writing ONE growable byte buffer: the
 * bytes are CPython's wire exactly (ensure_ascii=False: '"', '\\' and
 * the C0 controls escaped, \b \f \n \r \t spelled, lowercase \u00xx
 * otherwise, every byte >= 0x20 raw UTF-8; float reprs from repr() of
 * the exact float VALUE; ints decimal; the separators the padding
 * picks). json.py proves the equivalence on the LOADED interpreter
 * before trusting it (the wire probe; a drift keeps the stdlib route).
 *
 * The walk also reports the dumps gate's facts in FLAGS, so the gate
 * no longer rescans the wire (the tape parse that classified every
 * number token cost a second full parse of a large wire):
 *   bit 0  HAS_FLOAT  a float value reached the wire (the engine's
 *                     canonical float spelling may differ: engine route)
 *   bit 1  DEEP       nesting past 256 (the engine's walk bound: the
 *                     engine route and its fallback decide)
 *   bit 2  LONG_KEY   a map key's wire content spans >= 1023 bytes (the
 *                     1024-char simple-key bound: the engine route)
 * Flags 0 means: float-free, within the engine's bounds, and (once the
 * canonical probe passed) the engine would hand back exactly these
 * bytes -- the caller returns the wire without touching the engine.
 *
 * Answers None when anything is outside this table -- a class the json
 * data model does not carry, a dict key needing CPython's coercion
 * (int/float/bool/None keys), a non-finite float, a lone surrogate
 * (PyUnicode_AsUTF8AndSize refuses it), nesting past the walk's cap --
 * and the stdlib route owns the verdict byte for byte (its TypeError /
 * ValueError / RecursionError / UnicodeEncodeError unchanged).
 * Stable ABI only (3.9+ abi3). */

#define YEP_WIRE_MAX_DEPTH 500 /* the entry walk's depth cap (EmitterError beyond) */
#define YEP_WIRE_WALK_DEPTH 256 /* the engine JSON walker's nesting bound */
#define YEP_WIRE_KEY_SPAN 1023 /* wire content bytes at the 1024-char key bound */
#define YEP_WF_HAS_FLOAT 1u
#define YEP_WF_DEEP 2u
#define YEP_WF_LONG_KEY 4u

/* The escaped-wire cache: a Python str's wire bytes (quotes included)
 * keyed by OBJECT IDENTITY. The tree the encoder walks is the one
 * loads() built: the key cache hands back the same key objects for
 * repeated keys (and callers reusing a tree hand back the same value
 * objects), so the wire of a repeated string is spelled once. A
 * process-wide table (GIL-protected on the abi3 build, a critical
 * section under free-threading); a slot replaces its occupant, so at
 * most YEP_WC strings are held. */
#define YEP_WC 256
#define YEP_WC_MAX 48

typedef struct {
    PyObject* key; /* strong ref; NULL = empty */
    uint32_t wlen; /* wire bytes incl. the quotes */
    uint32_t clen; /* content bytes between the quotes */
    char wire[YEP_WC_MAX];
} wcent;

static wcent yep_wc[YEP_WC];

static YEP_INLINE unsigned wc_slot(PyObject* s) {
    uint64_t h = (uint64_t)(uintptr_t)s;
    h ^= h >> 16;
    h *= 0x9E3779B97F4A7C15ull;
    return (unsigned)(h >> 56);
}

typedef struct {
    char* heap;
    char* p;
    size_t len;
    size_t cap;
    unsigned flags;
    char stack[512]; /* small documents never allocate */
} wbuf;

static int wb_grow(wbuf* b, size_t need) {
    if (need <= b->cap - b->len) return 1;
    size_t cap = b->cap;
    while (cap < b->len + need) {
        if (cap > ((size_t)-1) / 2) return 0;
        cap *= 2;
    }
    char* np;
    if (b->heap == NULL) {
        np = (char*)malloc(cap);
        if (np == NULL) return 0;
        memcpy(np, b->p, b->len);
    } else {
        np = (char*)realloc(b->heap, cap);
        if (np == NULL) return 0;
    }
    b->heap = np;
    b->p = np;
    b->cap = cap;
    return 1;
}

static YEP_INLINE char* wb_reserve(wbuf* b, size_t k) {
    if (k > b->cap - b->len && !wb_grow(b, k)) return NULL;
    return b->p + b->len;
}

/* Copies of up to 32 bytes expand to overlapping 16/8/4/2-byte moves;
 * the runtime-length memcpy call is ~3-4x the cost at wire piece sizes. */
static YEP_INLINE void wb_copy(char* d, const char* s, size_t k) {
    if (k >= 32) {
        memcpy(d, s, k);
        return;
    }
    if (k >= 16) {
        memcpy(d, s, 16);
        memcpy(d + k - 16, s + k - 16, 16);
        return;
    }
    if (k >= 8) {
        memcpy(d, s, 8);
        memcpy(d + k - 8, s + k - 8, 8);
        return;
    }
    if (k >= 4) {
        memcpy(d, s, 4);
        memcpy(d + k - 4, s + k - 4, 4);
        return;
    }
    if (k >= 2) {
        memcpy(d, s, 2);
        memcpy(d + k - 2, s + k - 2, 2);
        return;
    }
    if (k == 1) d[0] = s[0];
}

static YEP_INLINE int wb_put(wbuf* b, const char* s, size_t k) {
    char* out = wb_reserve(b, k);
    if (out == NULL) return 0;
    wb_copy(out, s, k);
    b->len += k;
    return 1;
}

static YEP_INLINE int wb_putc(wbuf* b, char c) {
    if (b->cap - b->len < 1 && !wb_grow(b, 1)) return 0;
    b->p[b->len++] = c;
    return 1;
}

static const char WB_HEX[16] = "0123456789abcdef";

/* The first byte index needing an escape, or n when there is none. */
static YEP_INLINE size_t wb_find_escape(const char* p, size_t n) {
    size_t i = 0;
    while (i + 8 <= n) {
        if (yep_scan8(p + i)) break;
        i += 8;
    }
    for (; i < n; i++) {
        unsigned char c = (unsigned char)p[i];
        if (c < 0x20 || c == '"' || c == '\\') return i;
    }
    return n;
}

/* A Python str as CPython's ensure_ascii=False wire string (the uncached
 * spelling). A lone surrogate fails the UTF-8 view: the stdlib route
 * raises the UnicodeEncodeError the face always raised. */
static int wb_json_str_raw(wbuf* b, PyObject* s) {
    Py_ssize_t n = 0;
    PyObject* keep = NULL;
    const char* p = yep_str_utf8(s, &n, &keep);
    if (p == NULL) {
        PyErr_Clear();
        return 0;
    }
    size_t un = (size_t)n;
    size_t esc = wb_find_escape(p, un);
    if (esc == un) { /* the common case: quote, copy, quote */
        char* out = wb_reserve(b, un + 2);
        if (out == NULL) {
            if (keep != NULL) Py_DECREF(keep);
            return 0;
        }
        out[0] = '"';
        if (un > 0) wb_copy(out + 1, p, un);
        out[un + 1] = '"';
        b->len += un + 2;
        if (keep != NULL) Py_DECREF(keep);
        return 1;
    }
    int ok = wb_putc(b, '"');
    size_t start = 0;
    while (ok) {
        size_t at = (start == 0) ? esc : start + wb_find_escape(p + start, un - start);
        if (at > start && !wb_put(b, p + start, at - start)) {
            ok = 0;
            break;
        }
        if (at >= un) break;
        char escbuf[6];
        size_t el = 2;
        switch ((unsigned char)p[at]) {
        case '"': escbuf[0] = '\\'; escbuf[1] = '"'; break;
        case '\\': escbuf[0] = '\\'; escbuf[1] = '\\'; break;
        case '\b': escbuf[0] = '\\'; escbuf[1] = 'b'; break;
        case '\f': escbuf[0] = '\\'; escbuf[1] = 'f'; break;
        case '\n': escbuf[0] = '\\'; escbuf[1] = 'n'; break;
        case '\r': escbuf[0] = '\\'; escbuf[1] = 'r'; break;
        case '\t': escbuf[0] = '\\'; escbuf[1] = 't'; break;
        default: /* another C0 control: lowercase \u00xx */
            escbuf[0] = '\\'; escbuf[1] = 'u'; escbuf[2] = '0'; escbuf[3] = '0';
            escbuf[4] = WB_HEX[(unsigned char)p[at] >> 4];
            escbuf[5] = WB_HEX[(unsigned char)p[at] & 15];
            el = 6;
            break;
        }
        ok = wb_put(b, escbuf, el);
        if (!ok) break;
        start = at + 1;
    }
    if (ok) ok = wb_putc(b, '"');
    if (keep != NULL) Py_DECREF(keep);
    return ok;
}

/* The wire string through the identity cache. *content receives the
 * wire byte count between the quotes (escapes spelled). */
static YEP_INLINE int wb_json_str(wbuf* b, PyObject* s, size_t* content) {
    unsigned slot = wc_slot(s);
    YEP_LOCK(yep_wc_mu);
    wcent* e = &yep_wc[slot];
    if (e->key == s) {
        char wire[YEP_WC_MAX];
        uint32_t wlen = e->wlen, clen = e->clen;
        memcpy(wire, e->wire, wlen);
        YEP_UNLOCK(yep_wc_mu);
        if (!wb_put(b, wire, wlen)) return 0;
        if (content != NULL) *content = clen;
        return 1;
    }
    YEP_UNLOCK(yep_wc_mu);
    size_t start = b->len;
    if (!wb_json_str_raw(b, s)) return 0;
    size_t wlen = b->len - start;
    if (content != NULL) *content = wlen - 2;
    if (wlen <= YEP_WC_MAX) {
        YEP_LOCK(yep_wc_mu);
        e = &yep_wc[slot];
        PyObject* old = e->key;
        Py_INCREF(s);
        e->key = s;
        wb_copy(e->wire, b->p + start, wlen);
        e->wlen = (uint32_t)wlen;
        e->clen = (uint32_t)(wlen - 2);
        YEP_UNLOCK(yep_wc_mu);
        Py_XDECREF(old); /* a str: the dealloc runs outside the critical section */
    }
    return 1;
}

static const char WB_DIGITS[201] =
    "0001020304050607080910111213141516171819"
    "2021222324252627282930313233343536373839"
    "4041424344454647484950515253545556575859"
    "6061626364656667686970717273747576777879"
    "8081828384858687888990919293949596979899";

static YEP_INLINE int wb_int64(wbuf* b, long long v) {
    char tmp[24];
    size_t i = sizeof(tmp);
    unsigned long long u = v < 0 ? (unsigned long long)(-(v + 1)) + 1ull
                                 : (unsigned long long)v;
    while (u >= 100ull) {
        unsigned long long q = u / 100ull;
        unsigned d = (unsigned)(u - q * 100ull) * 2u;
        tmp[--i] = WB_DIGITS[d + 1];
        tmp[--i] = WB_DIGITS[d];
        u = q;
    }
    if (u >= 10ull) {
        unsigned d = (unsigned)u * 2u;
        tmp[--i] = WB_DIGITS[d + 1];
        tmp[--i] = WB_DIGITS[d];
    } else {
        tmp[--i] = (char)('0' + (unsigned)u);
    }
    if (v < 0) tmp[--i] = '-';
    return wb_put(b, tmp + i, sizeof(tmp) - i);
}

/* repr() of the float VALUE: json's floatstr formats the value, never
 * a subclass's __repr__ (the probe corpus pins it). Non-finite answers
 * 0 -- json refuses it (ValueError) and the stdlib route raises. */
static int wb_float(wbuf* b, PyObject* v) {
    double d = PyFloat_AsDouble(v);
    if (!(d >= -DBL_MAX && d <= DBL_MAX)) return 0; /* NaN / +-Infinity */
    PyObject* r = PyObject_Repr(v);
    if (r == NULL) {
        PyErr_Clear();
        return 0;
    }
    Py_ssize_t n = 0;
    PyObject* keep = NULL;
    const char* p = yep_str_utf8(r, &n, &keep);
    if (p == NULL) {
        PyErr_Clear();
        Py_DECREF(r);
        return 0;
    }
    int ok = wb_put(b, p, (size_t)n);
    if (keep != NULL) Py_DECREF(keep);
    Py_DECREF(r);
    if (ok) b->flags |= YEP_WF_HAS_FLOAT;
    return ok;
}

/* An int beyond int64: its own exact decimal digits (the int's __str__
 * for the exact type is the base conversion). */
static int wb_bigint(wbuf* b, PyObject* v) {
    PyObject* s = PyObject_Str(v);
    if (s == NULL) {
        PyErr_Clear();
        return 0;
    }
    Py_ssize_t n = 0;
    PyObject* keep = NULL;
    const char* p = yep_str_utf8(s, &n, &keep);
    if (p == NULL) {
        PyErr_Clear();
        Py_DECREF(s);
        return 0;
    }
    int ok = wb_put(b, p, (size_t)n);
    if (keep != NULL) Py_DECREF(keep);
    Py_DECREF(s);
    return ok;
}

/* One scalar value: 1 = emitted, 0 = not a scalar (the caller handles
 * containers), -1 = refused / failed. Inlined into the container
 * loops so a list of strings or ints pays no dispatch call per item. */
static YEP_INLINE int wb_scalar(wbuf* b, PyObject* v) {
    if (v == Py_None) return wb_put(b, "null", 4) ? 1 : -1;
    if (v == Py_True) return wb_put(b, "true", 4) ? 1 : -1;
    if (v == Py_False) return wb_put(b, "false", 5) ? 1 : -1;
    PyTypeObject* t = Py_TYPE(v);
    if (t == &PyUnicode_Type) return wb_json_str(b, v, NULL) ? 1 : -1;
    if (t == &PyLong_Type) {
        int ov = 0;
        long long ll = PyLong_AsLongLongAndOverflow(v, &ov);
        if (ov == 0) {
            if (ll == -1 && PyErr_Occurred()) {
                PyErr_Clear();
                return -1;
            }
            return wb_int64(b, ll) ? 1 : -1;
        }
        return wb_bigint(b, v) ? 1 : -1;
    }
    if (t == &PyFloat_Type) return wb_float(b, v) ? 1 : -1;
    return 0;
}

static int wb_container(wbuf* b, PyObject* v, int depth, int compact);

static YEP_INLINE int wb_emit(wbuf* b, PyObject* v, int depth, int compact) {
    int s = wb_scalar(b, v);
    if (s > 0) return 1;
    if (s < 0) return 0;
    return wb_container(b, v, depth, compact);
}

static int wb_container(wbuf* b, PyObject* v, int depth, int compact) {
    PyTypeObject* t = Py_TYPE(v);
    int is_dict = t == &PyDict_Type;
    int is_seq = t == &PyList_Type || t == &PyTuple_Type;
    if (!is_dict && !is_seq) return 0; /* outside the JSON data model: stdlib raises */
    int nd = depth + 1;
    if (nd > YEP_WIRE_MAX_DEPTH) return 0; /* a cycle / deep tree: the walk's cap owns it */
    if (nd > YEP_WIRE_WALK_DEPTH) b->flags |= YEP_WF_DEEP;
    char colon = compact ? ':' : 0;
    if (is_dict) {
        Py_ssize_t pos = 0;
        PyObject *k, *val;
        int first = 1;
        if (!wb_putc(b, '{')) return 0;
        while (PyDict_Next(v, &pos, &k, &val)) {
            if (Py_TYPE(k) != &PyUnicode_Type) return 0; /* coercing keys: stdlib route */
            if (!first) {
                if (compact) {
                    if (!wb_putc(b, ',')) return 0;
                } else if (!wb_put(b, ", ", 2)) {
                    return 0;
                }
            }
            first = 0;
            size_t kn = 0;
            if (!wb_json_str(b, k, &kn)) return 0;
            if (kn >= YEP_WIRE_KEY_SPAN) b->flags |= YEP_WF_LONG_KEY;
            if (colon) {
                if (!wb_putc(b, colon)) return 0;
            } else if (!wb_put(b, ": ", 2)) {
                return 0;
            }
            if (!wb_emit(b, val, nd, compact)) return 0;
        }
        return wb_putc(b, '}');
    }
    Py_ssize_t n = (t == &PyTuple_Type) ? PyTuple_Size(v) : PyList_Size(v);
    if (n < 0) {
        PyErr_Clear();
        return 0;
    }
    if (!wb_putc(b, '[')) return 0;
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject* item = (t == &PyTuple_Type) ? PyTuple_GetItem(v, i) : PyList_GetItem(v, i);
        if (item == NULL) {
            PyErr_Clear();
            return 0;
        }
        if (i > 0) {
            if (compact) {
                if (!wb_putc(b, ',')) return 0;
            } else if (!wb_put(b, ", ", 2)) {
                return 0;
            }
        }
        if (!wb_emit(b, item, nd, compact)) return 0;
    }
    return wb_putc(b, ']');
}

static PyObject* wire_encode_body(PyObject* obj, int compact, unsigned* flags_out) {
    wbuf b;
    b.heap = NULL;
    b.p = b.stack;
    b.len = 0;
    b.cap = sizeof(b.stack);
    b.flags = 0;
    *flags_out = 0;
    if (!wb_emit(&b, obj, 0, compact)) {
        free(b.heap);
        PyErr_Clear(); /* outside the table: the stdlib route owns the verdict */
        return NULL;
    }
    PyObject* out = PyUnicode_DecodeUTF8(b.p, (Py_ssize_t)b.len, NULL);
    *flags_out = b.flags;
    free(b.heap);
    if (out == NULL) {
        PyErr_Clear();
        return NULL;
    }
    return out;
}

static PyObject* py_wire_encode(PyObject* self, PyObject* args) {
    (void)self;
    PyObject* obj;
    int compact = 1;
    if (!PyArg_ParseTuple(args, "O|p", &obj, &compact)) return NULL;
    unsigned flags = 0;
    PyObject* out = wire_encode_body(obj, compact != 0, &flags);
    if (out == NULL) Py_RETURN_NONE;
    return out;
}

/* wire_encode + the dumps gate's facts: (wire, flags) or None. One call
 * answers both: no second scan of the wire. */
static PyObject* py_wire_encode_ex(PyObject* self, PyObject* args) {
    (void)self;
    PyObject* obj;
    int compact = 1;
    if (!PyArg_ParseTuple(args, "O|p", &obj, &compact)) return NULL;
    unsigned flags = 0;
    PyObject* out = wire_encode_body(obj, compact != 0, &flags);
    if (out == NULL) Py_RETURN_NONE;
    /* N steals `out` even when the build fails */
    return Py_BuildValue("(NI)", out, flags);
}

/* ---- CBOR: native decode and encode (yeptris-py#249) ----------------
 *
 * cbor.py's wire route was ctypes: decode to the engine's DOM, render
 * the DOM as JSON, scan it back with stdlib json.loads (load); and the
 * stdlib C JSON encoder + re-parse + engine encode (dump). The engine
 * calls were a fraction of the totals -- the DOM round trip and the
 * JSON detour priced the binding 3.9x behind cbor2 on the small parse.
 *
 * This walks the CBOR bytes / the Python tree directly, building and
 * reading host objects with no DOM and no JSON in between:
 *   cbor_load  the STRICT profile's JSON-compatible subset -- minimal
 *              length arguments, text-string map keys, definite
 *              lengths, integers through int64 (beyond it the engine's
 *              double rule), finite half/single/double floats,
 *              text strings, arrays, maps, false/true/null.
 *   cbor_dump  the trees the wire route carries: exact
 *              dict/list/tuple/str/int/float/bool/None, RCF 8949
 *              minimal heads, preferred floats (half/single/double),
 *              map keys sorted bytewise on their encoded forms in
 *              canonical mode, the diagnostic simple words ("undefined",
 *              "simple(N)") re-encoded as the engine does.
 * Anything outside that subset answers DECLINE (a module sentinel) and
 * cbor.py's existing routes own the verdict byte for byte: the typed
 * keys, byte strings, tags, indefinite lengths, non-finite floats, the
 * integer-width edge cases, the walk's key resolutions. All constants
 * and conversions mirror the engine's encode.c/decode.c ledgers. */

#define YEP_CB_MAX_DEPTH 512

/* ---- decode ---------------------------------------------------------- */

static double yep_half_to_double(uint16_t h) {
    uint32_t sign = ((uint32_t)(h & 0x8000u)) << 16;
    uint32_t exp = (h >> 10) & 0x1fu;
    uint32_t man = h & 0x3ffu;
    uint32_t bits;
    if (exp == 0) {
        if (man == 0) {
            bits = sign;
        } else {
            uint32_t e = 127 - 15 + 1;
            while ((man & 0x400u) == 0) {
                man <<= 1;
                e--;
            }
            man &= 0x3ffu;
            bits = sign | (e << 23) | (man << 13);
        }
    } else if (exp == 31) {
        bits = sign | 0x7f800000u | (man << 13);
    } else {
        bits = sign | ((exp + (127 - 15)) << 23) | (man << 13);
    }
    float f;
    memcpy(&f, &bits, 4);
    return (double)f;
}

typedef struct {
    const unsigned char* p;
    size_t len;
    size_t i;
    int depth;
} cbdec;

/* Minimal-length argument read (the STRICT profile rejects a wider
 * head than the value needs). 1 = ok, 0 = decline. */
static YEP_INLINE int cb_arg(cbdec* c, unsigned ai, uint64_t* out) {
    if (ai < 24) {
        *out = ai;
        return 1;
    }
    size_t need;
    uint64_t lo;
    switch (ai) {
    case 24: need = 1; lo = 24; break;
    case 25: need = 2; lo = 0x100ull; break;
    case 26: need = 4; lo = 0x10000ull; break;
    case 27: need = 8; lo = 0x100000000ull; break;
    default: return 0; /* 28-30 reserved, 31 indefinite */
    }
    if (c->len - c->i < need) return 0;
    uint64_t v = 0;
    for (size_t k = 0; k < need; k++) v = (v << 8) | c->p[c->i + k];
    c->i += need;
    if (v < lo) return 0;
    *out = v;
    return 1;
}

static PyObject* cb_str_from(cbdec* c, size_t n, int as_key) {
    const char* sp = (const char*)c->p + c->i;
    c->i += n;
    int bad = 0;
    PyObject* s = NULL;
    if (yep_cache_mode == 0 && as_key && n <= YEP_KEY_MAX) {
        s = yep_str_intern(yep_kc, YEP_KC - 1, sp, n, &bad);
    }
    if (bad) return NULL;
    if (s != NULL) return s;
    s = PyUnicode_DecodeUTF8(sp, (Py_ssize_t)n, NULL);
    if (s == NULL) {
        PyErr_Clear();
        return NULL;
    }
    return s;
}

static PyObject* cb_value(cbdec* c) {
    if (c->i >= c->len || c->depth >= YEP_CB_MAX_DEPTH) return NULL;
    unsigned b = c->p[c->i++];
    unsigned mt = b >> 5, ai = b & 31;
    switch (mt) {
    case 0: { /* unsigned */
        uint64_t v;
        if (!cb_arg(c, ai, &v)) return NULL;
        if (v <= (uint64_t)INT64_MAX) return PyLong_FromLongLong((long long)v);
        return PyFloat_FromDouble((double)v); /* beyond int64: the ledger's double */
    }
    case 1: { /* negative: value = -1 - v */
        uint64_t v;
        if (!cb_arg(c, ai, &v)) return NULL;
        if (v < (uint64_t)INT64_MAX) return PyLong_FromLongLong(-1 - (long long)v);
        if (v == (uint64_t)INT64_MAX) return PyLong_FromLongLong(INT64_MIN);
        if (v == (uint64_t)INT64_MAX + 1) { /* -2^63 - 1: one below INT64_MIN, still exact */
            PyObject* a = PyLong_FromLongLong(INT64_MIN);
            PyObject* one = PyLong_FromLong(1);
            PyObject* r = (a != NULL && one != NULL) ? PyNumber_Subtract(a, one) : NULL;
            Py_XDECREF(a);
            Py_XDECREF(one);
            if (r == NULL) PyErr_Clear();
            return r;
        }
        return PyFloat_FromDouble(-((double)v + 1.0));
    }
    case 3: { /* text string */
        uint64_t n;
        if (!cb_arg(c, ai, &n)) return NULL;
        if (n > c->len - c->i) return NULL; /* truncated: fallback reports */
        return cb_str_from(c, (size_t)n, 0);
    }
    case 4: { /* array */
        uint64_t n;
        if (!cb_arg(c, ai, &n)) return NULL;
        if (n > c->len - c->i) return NULL; /* each item >= 1 byte */
        PyObject* list = PyList_New((Py_ssize_t)n);
        if (list == NULL) {
            PyErr_Clear();
            return NULL;
        }
        c->depth++;
        for (uint64_t k = 0; k < n; k++) {
            PyObject* item = cb_value(c);
            if (item == NULL) {
                Py_DECREF(list);
                c->depth--;
                return NULL;
            }
            PyList_SetItem(list, (Py_ssize_t)k, item); /* steals */
        }
        c->depth--;
        return list;
    }
    case 5: { /* map: text keys only (the STRICT profile) */
        uint64_t n;
        if (!cb_arg(c, ai, &n)) return NULL;
        if (n > (c->len - c->i) / 2) return NULL;
        PyObject* d = PyDict_New();
        if (d == NULL) {
            PyErr_Clear();
            return NULL;
        }
        c->depth++;
        for (uint64_t k = 0; k < n; k++) {
            if (c->i >= c->len) {
                Py_DECREF(d);
                c->depth--;
                return NULL;
            }
            unsigned kb = c->p[c->i++];
            if ((kb >> 5) != 3) {
                Py_DECREF(d);
                c->depth--;
                return NULL;
            }
            uint64_t kn;
            if (!cb_arg(c, kb & 31, &kn) || kn > c->len - c->i) {
                Py_DECREF(d);
                c->depth--;
                return NULL;
            }
            PyObject* key = cb_str_from(c, (size_t)kn, 1);
            if (key == NULL) {
                Py_DECREF(d);
                c->depth--;
                return NULL;
            }
            PyObject* val = cb_value(c);
            if (val == NULL) {
                Py_DECREF(key);
                Py_DECREF(d);
                c->depth--;
                return NULL;
            }
            int rc = PyDict_SetItem(d, key, val);
            Py_DECREF(key);
            Py_DECREF(val);
            if (rc < 0) {
                PyErr_Clear();
                Py_DECREF(d);
                c->depth--;
                return NULL;
            }
        }
        c->depth--;
        return d;
    }
    case 7: {
        switch (ai) {
        case 20: Py_RETURN_FALSE;
        case 21: Py_RETURN_TRUE;
        case 22: Py_RETURN_NONE;
        case 25: { /* half */
            if (c->len - c->i < 2) return NULL;
            uint16_t h = (uint16_t)((c->p[c->i] << 8) | c->p[c->i + 1]);
            c->i += 2;
            double v = yep_half_to_double(h);
            if (!(v >= -DBL_MAX && v <= DBL_MAX)) return NULL; /* NaN/inf: fallback text */
            return PyFloat_FromDouble(v);
        }
        case 26: { /* single */
            if (c->len - c->i < 4) return NULL;
            uint32_t u = ((uint32_t)c->p[c->i] << 24) | ((uint32_t)c->p[c->i + 1] << 16) |
                         ((uint32_t)c->p[c->i + 2] << 8) | (uint32_t)c->p[c->i + 3];
            c->i += 4;
            float f;
            memcpy(&f, &u, 4);
            double v = (double)f;
            if (!(v >= -DBL_MAX && v <= DBL_MAX)) return NULL;
            return PyFloat_FromDouble(v);
        }
        case 27: { /* double */
            if (c->len - c->i < 8) return NULL;
            uint64_t u = 0;
            for (int k = 0; k < 8; k++) u = (u << 8) | c->p[c->i + k];
            c->i += 8;
            double v;
            memcpy(&v, &u, 8);
            if (!(v >= -DBL_MAX && v <= DBL_MAX)) return NULL;
            return PyFloat_FromDouble(v);
        }
        default: return NULL; /* simple values, undefined, break: fallback */
        }
    }
    default: return NULL; /* byte strings, tags: fallback */
    }
}

/* ---- encode ---------------------------------------------------------- */

typedef struct {
    unsigned char* heap;
    unsigned char* p;
    size_t len;
    size_t cap;
    unsigned char stack[512];
} cbuf;

static int cb_grow(cbuf* b, size_t need) {
    if (need <= b->cap - b->len) return 1;
    size_t cap = b->cap;
    while (cap < b->len + need) {
        if (cap > ((size_t)-1) / 2) return 0;
        cap *= 2;
    }
    unsigned char* np;
    if (b->heap == NULL) {
        np = (unsigned char*)malloc(cap);
        if (np == NULL) return 0;
        memcpy(np, b->p, b->len);
    } else {
        np = (unsigned char*)realloc(b->heap, cap);
        if (np == NULL) return 0;
    }
    b->heap = np;
    b->p = np;
    b->cap = cap;
    return 1;
}

static YEP_INLINE unsigned char* cb_reserve(cbuf* b, size_t k) {
    if (k > b->cap - b->len && !cb_grow(b, k)) return NULL;
    return b->p + b->len;
}

static YEP_INLINE int cb_put(cbuf* b, const void* s, size_t k) {
    unsigned char* out = cb_reserve(b, k);
    if (out == NULL) return 0;
    if (k > 0) memcpy(out, s, k);
    b->len += k;
    return 1;
}

static YEP_INLINE int cb_putc(cbuf* b, unsigned char c) {
    if (b->cap - b->len < 1 && !cb_grow(b, 1)) return 0;
    b->p[b->len++] = c;
    return 1;
}

static YEP_INLINE int cb_put_head(cbuf* b, unsigned mt, uint64_t arg) {
    unsigned char* out = cb_reserve(b, 9);
    if (out == NULL) return 0;
    size_t n;
    if (arg < 24) {
        out[0] = (unsigned char)((mt << 5) | arg);
        n = 1;
    } else if (arg <= 0xFFull) {
        out[0] = (unsigned char)((mt << 5) | 24);
        out[1] = (unsigned char)arg;
        n = 2;
    } else if (arg <= 0xFFFFull) {
        out[0] = (unsigned char)((mt << 5) | 25);
        out[1] = (unsigned char)(arg >> 8);
        out[2] = (unsigned char)arg;
        n = 3;
    } else if (arg <= 0xFFFFFFFFull) {
        out[0] = (unsigned char)((mt << 5) | 26);
        out[1] = (unsigned char)(arg >> 24);
        out[2] = (unsigned char)(arg >> 16);
        out[3] = (unsigned char)(arg >> 8);
        out[4] = (unsigned char)arg;
        n = 5;
    } else {
        out[0] = (unsigned char)((mt << 5) | 27);
        for (int k = 0; k < 8; k++) out[1 + k] = (unsigned char)(arg >> (56 - 8 * k));
        n = 9;
    }
    b->len += n;
    return 1;
}

/* Round-to-nearest-even double -> half (the engine's cbor_d2h). */
static uint16_t cb_d2h(double d) {
    uint64_t bits;
    memcpy(&bits, &d, sizeof(bits));
    uint32_t sign = (uint32_t)((bits >> 48) & 0x8000u);
    uint32_t exp = (uint32_t)((bits >> 52) & 0x7ffu);
    uint64_t man = bits & 0xfffffffffffffull;
    if (exp == 0x7ffu) {
        return man ? 0x7e00u : (uint16_t)(sign | 0x7c00u);
    }
    int e2 = (int)exp - 1023 + 15;
    if (e2 >= 0x1f) return (uint16_t)(sign | 0x7c00u);
    if (e2 > 0) {
        uint32_t m10 = (uint32_t)(man >> 42);
        uint64_t round = (man >> 41) & 1;
        uint64_t sticky = man & ((1ull << 41) - 1);
        if (round && (sticky || (m10 & 1))) {
            m10++;
            if (m10 == 0x400u) {
                m10 = 0;
                e2++;
                if (e2 >= 0x1f) return (uint16_t)(sign | 0x7c00u);
            }
        }
        return (uint16_t)(sign | ((uint32_t)e2 << 10) | m10);
    }
    if (e2 < -10) return (uint16_t)sign;
    uint64_t full = man | (1ull << 52);
    uint32_t shift = (uint32_t)(43 - e2);
    uint32_t m10 = (uint32_t)(full >> shift);
    uint32_t round = (uint32_t)((full >> (shift - 1)) & 1);
    uint64_t sticky = full & ((1ull << (shift - 1)) - 1);
    if (round && (sticky || (m10 & 1))) {
        m10++;
        if (m10 == 0x400u) return (uint16_t)(sign | (1u << 10));
    }
    return (uint16_t)(sign | m10);
}

/* The preferred float width (RFC 8949 s4.2.2): smallest of half /
 * single / double that round-trips -- the engine's yep_cbor_float_width. */
static YEP_INLINE int cb_put_float(cbuf* b, double d) {
    uint16_t h = cb_d2h(d);
    if (yep_half_to_double(h) == d) {
        unsigned char* out = cb_reserve(b, 3);
        if (out == NULL) return 0;
        out[0] = 0xf9;
        out[1] = (unsigned char)(h >> 8);
        out[2] = (unsigned char)h;
        b->len += 3;
        return 1;
    }
    float f = (float)d;
    if ((double)f == d) {
        uint32_t u;
        memcpy(&u, &f, 4);
        unsigned char* out = cb_reserve(b, 5);
        if (out == NULL) return 0;
        out[0] = 0xfa;
        out[1] = (unsigned char)(u >> 24);
        out[2] = (unsigned char)(u >> 16);
        out[3] = (unsigned char)(u >> 8);
        out[4] = (unsigned char)u;
        b->len += 5;
        return 1;
    }
    uint64_t u;
    memcpy(&u, &d, 8);
    unsigned char* out = cb_reserve(b, 9);
    if (out == NULL) return 0;
    out[0] = 0xfb;
    for (int k = 0; k < 8; k++) out[1 + k] = (unsigned char)(u >> (56 - 8 * k));
    b->len += 9;
    return 1;
}

/* The diagnostic words, byte for byte the engine's yep_cbor_simple_of. */
static int cb_simple_of(const char* p, size_t len) {
    if (len == 9 && memcmp(p, "undefined", 9) == 0) return 23;
    if (len > 9 && memcmp(p, "simple(", 7) == 0 && p[len - 1] == ')') {
        uint64_t val = 0;
        for (size_t i = 7; i + 1 < len; i++) {
            if (p[i] < '0' || p[i] > '9') return -1;
            val = val * 10 + (uint64_t)(p[i] - '0');
            if (val > 255) return -1;
        }
        if (val >= 24 && val < 32) return -1; /* 24..31 have no well-formed encoding */
        return (int)val;
    }
    return -1;
}

static int cb_emit_str(cbuf* b, PyObject* s) {
    Py_ssize_t n = 0;
    PyObject* keep = NULL;
    const char* p = yep_str_utf8(s, &n, &keep);
    if (p == NULL) {
        PyErr_Clear();
        return 0;
    }
    int sv = cb_simple_of(p, (size_t)n);
    int ok;
    if (sv >= 0) {
        ok = sv < 24 ? cb_putc(b, (unsigned char)(0xE0 | sv))
                     : (cb_putc(b, 0xF8) && cb_putc(b, (unsigned char)sv));
    } else {
        ok = cb_put_head(b, 3, (uint64_t)n) && cb_put(b, p, (size_t)n);
    }
    if (keep != NULL) Py_DECREF(keep);
    return ok;
}

/* An int beyond int64: the engine's JSON-wire route spells the decimal
 * text, runs the number kernel on it (texts past 32 chars fail
 * UNSUPPORTED there -> the caller declines and the walk raises), and
 * encodes the resulting double as a preferred float. */
static int cb_emit_bigint(cbuf* b, PyObject* v) {
    PyObject* s = PyObject_Str(v);
    if (s == NULL) {
        PyErr_Clear();
        return 0;
    }
    Py_ssize_t n = 0;
    PyObject* keep = NULL;
    const char* p = yep_str_utf8(s, &n, &keep);
    if (p == NULL) {
        PyErr_Clear();
        Py_DECREF(s);
        return 0;
    }
    int ok = 0;
    if (n <= 32) {
        size_t i = 0;
        int shape = 0;
        int64_t iv = 0;
        double dv = 0.0;
        if (yep_json_number_scan(p, (size_t)n, &i, &shape, &iv, &dv) && i == (size_t)n) {
            if (shape == 0) {
                ok = iv >= 0 ? cb_put_head(b, 0, (uint64_t)iv)
                             : cb_put_head(b, 1, (uint64_t)(-(iv + 1)));
            } else {
                ok = cb_put_float(b, dv);
            }
        }
    }
    if (keep != NULL) Py_DECREF(keep);
    Py_DECREF(s);
    return ok;
}

static int cb_emit(cbuf* b, PyObject* v, int depth, int canonical);

static int cb_emit_map_ins(cbuf* b, PyObject* d, Py_ssize_t n, int depth, int canonical) {
    if (!cb_put_head(b, 5, (uint64_t)n)) return 0;
    Py_ssize_t pos = 0;
    PyObject *k, *val;
    while (PyDict_Next(d, &pos, &k, &val)) {
        if (Py_TYPE(k) != &PyUnicode_Type) return 0; /* typed keys: the walk types them */
        if (!cb_emit_str(b, k)) return 0;
        if (!cb_emit(b, val, depth, canonical)) return 0;
    }
    return 1;
}

typedef struct {
    size_t off;
    size_t len;
    PyObject* val;
} cb_pair;

static int cb_key_cmp(const unsigned char* a, size_t la, const unsigned char* b, size_t lb) {
    size_t m = la < lb ? la : lb;
    int c = m > 0 ? memcmp(a, b, m) : 0;
    if (c != 0) return c;
    return la < lb ? -1 : (la > lb ? 1 : 0);
}

static int cb_emit_map_canon(cbuf* b, PyObject* d, Py_ssize_t n, int depth) {
    if (n == 0) return cb_put_head(b, 5, 0);
    cbuf kb;
    kb.heap = NULL;
    kb.p = kb.stack;
    kb.len = 0;
    kb.cap = sizeof(kb.stack);
    cb_pair stk[32];
    cb_pair* pairs = n <= 32 ? stk : (cb_pair*)malloc((size_t)n * sizeof(*pairs));
    if (pairs == NULL) {
        free(kb.heap);
        return 0;
    }
    Py_ssize_t pos = 0, cnt = 0;
    PyObject *k, *val;
    int ok = 1;
    while (PyDict_Next(d, &pos, &k, &val)) {
        if (Py_TYPE(k) != &PyUnicode_Type) {
            ok = 0;
            break;
        }
        size_t off = kb.len;
        if (!cb_emit_str(&kb, k)) {
            ok = 0;
            break;
        }
        pairs[cnt].off = off;
        pairs[cnt].len = kb.len - off;
        pairs[cnt].val = val;
        cnt++;
    }
    if (ok) {
        for (Py_ssize_t p = 1; p < cnt; p++) { /* insertion sort: stable bytewise */
            cb_pair cur = pairs[p];
            Py_ssize_t j = p;
            while (j > 0 &&
                   cb_key_cmp(kb.p + pairs[j - 1].off, pairs[j - 1].len, kb.p + cur.off, cur.len) > 0) {
                pairs[j] = pairs[j - 1];
                j--;
            }
            pairs[j] = cur;
        }
        ok = cb_put_head(b, 5, (uint64_t)n);
        for (Py_ssize_t p = 0; ok && p < cnt; p++) {
            ok = cb_put(b, kb.p + pairs[p].off, pairs[p].len) &&
                 cb_emit(b, pairs[p].val, depth, 1);
        }
    }
    if (pairs != stk) free(pairs);
    free(kb.heap);
    return ok;
}

static int cb_emit(cbuf* b, PyObject* v, int depth, int canonical) {
    if (v == Py_None) return cb_putc(b, 0xF6);
    if (v == Py_True) return cb_putc(b, 0xF5);
    if (v == Py_False) return cb_putc(b, 0xF4);
    PyTypeObject* t = Py_TYPE(v);
    if (t == &PyUnicode_Type) return cb_emit_str(b, v);
    if (t == &PyLong_Type) {
        int ov = 0;
        long long ll = PyLong_AsLongLongAndOverflow(v, &ov);
        if (ov == 0) {
            if (ll == -1 && PyErr_Occurred()) {
                PyErr_Clear();
                return 0;
            }
            if (ll >= 0) return cb_put_head(b, 0, (uint64_t)ll);
            return cb_put_head(b, 1, (uint64_t)(-(ll + 1)));
        }
        return cb_emit_bigint(b, v);
    }
    if (t == &PyFloat_Type) {
        double d = PyFloat_AsDouble(v);
        if (!(d >= -DBL_MAX && d <= DBL_MAX)) return 0; /* non-finite: fallback raises */
        return cb_put_float(b, d);
    }
    if (t == &PyDict_Type) {
        int nd = depth + 1;
        if (nd > YEP_CB_MAX_DEPTH) return 0;
        Py_ssize_t n = PyDict_Size(v);
        if (n < 0) {
            PyErr_Clear();
            return 0;
        }
        return canonical ? cb_emit_map_canon(b, v, n, nd) : cb_emit_map_ins(b, v, n, nd, canonical);
    }
    if (t == &PyList_Type || t == &PyTuple_Type) {
        int nd = depth + 1;
        if (nd > YEP_CB_MAX_DEPTH) return 0;
        int is_tuple = t == &PyTuple_Type;
        Py_ssize_t n = is_tuple ? PyTuple_Size(v) : PyList_Size(v);
        if (n < 0) {
            PyErr_Clear();
            return 0;
        }
        if (!cb_put_head(b, 4, (uint64_t)n)) return 0;
        for (Py_ssize_t i = 0; i < n; i++) {
            PyObject* item = is_tuple ? PyTuple_GetItem(v, i) : PyList_GetItem(v, i);
            if (item == NULL) {
                PyErr_Clear();
                return 0;
            }
            if (!cb_emit(b, item, nd, canonical)) return 0;
        }
        return 1;
    }
    return 0; /* outside the wire route's set: the walk owns the verdict */
}

static PyObject* yep_decline = NULL;

static PyObject* py_cbor_load(PyObject* self, PyObject* obj) {
    (void)self;
    if (!PyBytes_Check(obj)) {
        PyErr_SetString(PyExc_TypeError, "cbor_load() expects bytes");
        return NULL;
    }
    const unsigned char* p = (const unsigned char*)PyBytes_AsString(obj);
    Py_ssize_t n = PyBytes_Size(obj);
    if (p == NULL) return NULL;
    cbdec c;
    c.p = p;
    c.len = (size_t)n;
    c.i = 0;
    c.depth = 0;
    PyObject* v = cb_value(&c);
    if (v == NULL || c.i != (size_t)n) {
        Py_XDECREF(v);
        PyErr_Clear();
        Py_INCREF(yep_decline);
        return yep_decline;
    }
    return v;
}

static PyObject* py_cbor_dump(PyObject* self, PyObject* args) {
    (void)self;
    PyObject* obj;
    int canonical = 1;
    if (!PyArg_ParseTuple(args, "O|p", &obj, &canonical)) return NULL;
    cbuf b;
    b.heap = NULL;
    b.p = b.stack;
    b.len = 0;
    b.cap = sizeof(b.stack);
    int ok = cb_emit(&b, obj, 0, canonical != 0);
    if (!ok) {
        free(b.heap);
        PyErr_Clear();
        Py_INCREF(yep_decline);
        return yep_decline;
    }
    PyObject* out = PyBytes_FromStringAndSize((const char*)b.p, (Py_ssize_t)b.len);
    free(b.heap);
    if (out == NULL) {
        PyErr_Clear();
        Py_INCREF(yep_decline);
        return yep_decline;
    }
    return out;
}

static PyObject* py_cache_mode(PyObject* self, PyObject* args) {
    (void)self;
    (void)args;
    return PyLong_FromLong(yep_cache_mode == 0 ? 1 : 0);
}

static PyMethodDef methods[] = {
    {"loads", py_loads, METH_O, "Parse strict JSON text into Python objects."},
    {"json_loads", (PyCFunction)(void (*)(void))py_json_loads, METH_VARARGS | METH_KEYWORDS,
     "The yeptris.json.loads entry: strict JSON text (or bytes) to Python objects."},
    {"json_dumps", (PyCFunction)(void (*)(void))py_json_dumps, METH_VARARGS | METH_KEYWORDS,
     "The yeptris.json.dumps entry: one Python value to the contract JSON text."},
    {"_set_json_module", py_set_json_module, METH_O,
     "Register the owning yeptris.json module for the bound entries' callbacks."},
    {"wire_encode", py_wire_encode, METH_VARARGS,
     "The stdlib JSON wire for a plain Python value (None when the class "
     "or a coercion is outside the table: the stdlib route owns it)."},
    {"wire_encode_ex", py_wire_encode_ex, METH_VARARGS,
     "(wire, flags) for a plain Python value, or None: wire_encode plus "
     "the dumps gate's facts in one call (bit0 float, bit1 deep, bit2 long key)."},
    {"cbor_load", py_cbor_load, METH_O,
     "Decode one CBOR item (the STRICT JSON-compatible subset) or DECLINE."},
    {"cbor_dump", py_cbor_dump, METH_VARARGS,
     "Encode one Python value as CBOR (opts: canonical=1), or DECLINE."},
    {"cache_mode", py_cache_mode, METH_NOARGS, "1 when the token cache is on."},
    {NULL, NULL, 0, NULL},
};

/* Multi-phase init (PEP 489) is available — and needed for the PEP 703
 * Py_mod_gil slot — only outside the 3.9 stable ABI (the free-threaded
 * cpXYt build compiles against the full 3.13+ C API). */
#if defined(Py_mod_gil) && defined(Py_MOD_GIL_NOT_USED) && \
    defined(Py_mod_multiple_interpreters) && defined(Py_MOD_MULTIPLE_INTERPRETERS_NOT_SUPPORTED)
#define YEP_MULTI_PHASE 1
#else
#define YEP_MULTI_PHASE 0
#endif

/* The exec slot (multi-phase init, PEP 489): the process-wide state
 * is written once, before the module is published to Python threads. */
static int yep_exec(PyObject* m) {
    const char* cm = getenv("YEPTRIS_NATIVE_CACHE");
    if (yep_cache_mode == 0 && cm != NULL && strcmp(cm, "off") == 0) yep_cache_mode = 1;
    yep_resolve_utf8();
    if (JSONDecodeError == NULL) {
        PyObject* jd = PyImport_ImportModule("json.decoder");
        if (jd == NULL) return -1;
        PyObject* jde = PyObject_GetAttrString(jd, "JSONDecodeError");
        Py_DECREF(jd);
        if (jde == NULL) return -1;
        JSONDecodeError = jde;
    }
    if (yep_decline == NULL) {
        PyObject* d = PyObject_CallObject((PyObject*)&PyBaseObject_Type, NULL);
        if (d == NULL) return -1;
        yep_decline = d; /* the global owns the first reference */
    }
    Py_INCREF(yep_decline); /* the module attribute owns one too */
    if (PyModule_AddObject(m, "DECLINE", yep_decline) < 0) {
        Py_DECREF(yep_decline);
        return -1;
    }
    return 0;
}

#if YEP_MULTI_PHASE

static PyModuleDef_Slot yep_slots[] = {
    {Py_mod_exec, (void*)yep_exec},
    /* the caches are process-wide and hold objects from the first
     * interpreter: the module is not re-entrant (multi-phase's default
     * without this slot is "supports multiple interpreters") */
    {Py_mod_multiple_interpreters, Py_MOD_MULTIPLE_INTERPRETERS_NOT_SUPPORTED},
    /* PEP 703 (yeptris-py#268): importing never re-enables the GIL */
    {Py_mod_gil, Py_MOD_GIL_NOT_USED},
    {0, NULL},
};

static struct PyModuleDef moduledef = {
    PyModuleDef_HEAD_INIT,
    "yeptris._native",
    "Fused RFC 8259 scanner/materializer over libyeptris kernels.",
    0,
    methods,
    yep_slots,
    NULL, NULL, NULL,
};

PyMODINIT_FUNC PyInit__native(void) {
    return PyModuleDef_Init(&moduledef);
}

#else /* the abi3 (Py_LIMITED_API 0x03090000) build: GIL builds only */

/* The stable ABI hides the Py_mod_gil / Py_mod_multiple_interpreters
 * slots (and abi3 wheels never load on a free-threaded interpreter),
 * so the abi3 build keeps single-phase init with m_size -1: the legacy
 * path's built-in "not re-entrant" rejection, never multi-phase's
 * default multiple-interpreter support (which would share the
 * process-wide caches across interpreters). */
static struct PyModuleDef moduledef = {
    PyModuleDef_HEAD_INIT,
    "yeptris._native",
    "Fused RFC 8259 scanner/materializer over libyeptris kernels.",
    -1,
    methods,
    NULL, NULL, NULL, NULL,
};

PyMODINIT_FUNC PyInit__native(void) {
    PyObject* m = PyModule_Create(&moduledef);
    if (m == NULL) return NULL;
    if (yep_exec(m) < 0) {
        Py_DECREF(m);
        return NULL;
    }
    return m;
}

#endif /* YEP_MULTI_PHASE */

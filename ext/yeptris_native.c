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
 * Python 3.9+ ABI. GIL held throughout (refcounted object building).
 * No GC games: refcounting replaces Ruby's page-growth mechanism. */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "scan/json.h"
#include "parse/scalars.h"

#define YEP_JP_MAX 1000
#define YEP_KC 1024

/* Cache slots carry the fill-time key BYTES inline: the probe is
 * memcmp against the slot copy — no CPython unicode introspection
 * (PyUnicode_AsUTF8AndSize is 3.10+ stable-ABI; the 3.9 floor rules
 * it out), no allocation on either path. Keys longer than the copy
 * are not cache-eligible. */
#define YEP_KEY_MAX 48

typedef struct {
    uint64_t h;
    uint32_t len;
    char cp[YEP_KEY_MAX];
    PyObject* key;
} kcent;

typedef struct {
    const char* p;
    size_t len;
    size_t i;
    char* scratch;
    size_t scratch_cap;
    int depth;
    int err;    /* 0 ok, -1 memory (Python error set), -2 syntax */
    size_t errpos;
    uint32_t kmask; /* slots - 1: the table is sized to the document */
    kcent kc[YEP_KC];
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

static uint64_t jp_hash(const char* sp, size_t sl) {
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

static PyObject* jp_cached(jp* j, const char* sp, size_t sl) {
    uint64_t h = jp_hash(sp, sl);
    kcent* e = &j->kc[(uint32_t)(h & j->kmask)];
    if (e->key != NULL && e->h == h && e->len == (uint32_t)sl &&
        memcmp(e->cp, sp, sl) == 0) {
        Py_INCREF(e->key);
        return e->key;
    }
    PyObject* s = PyUnicode_DecodeUTF8(sp, (Py_ssize_t)sl, NULL);
    if (s == NULL) {
        PyErr_Clear();
        j->err = -2;
        j->errpos = j->i;
        return NULL;
    }
    /* NO interning: the cache itself returns the identical object for
     * repeated keys, so dict probes already take the pointer-equality
     * fast path — registering in the interned dict is pure overhead
     * on unique-key documents (measured 2x on a flat str:str corpus) */
    Py_XDECREF(e->key);
    e->h = h;
    e->len = (uint32_t)sl;
    memcpy(e->cp, sp, sl);
    e->key = s; /* the table owns this reference */
    Py_INCREF(s);
    return s;
}

static PyObject* jp_str(jp* j, int as_key) {
    size_t start = j->i, close = 0;
    int has_esc = 0;
    if (!yep_json_string(j->p, j->len, &j->i, &close, &has_esc)) {
        j->err = -2;
        j->errpos = start;
        return NULL;
    }
    const char* sp;
    size_t sl;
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
    if (yep_cache_mode == 0 && sl <= YEP_KEY_MAX && (as_key || sl <= 24)) {
        return jp_cached(j, sp, sl);
    }
    PyObject* s = PyUnicode_DecodeUTF8(sp, (Py_ssize_t)sl, NULL);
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

static PyObject* jp_value(jp* j);

static PyObject* jp_object(jp* j) {
    j->i++;
    j->depth++;
    PyObject* d = PyDict_New();
    if (d == NULL) { j->err = -1; j->depth--; return NULL; }
    jp_ws(j);
    if (j->i < j->len && j->p[j->i] == '}') { j->i++; j->depth--; return d; }
    for (;;) {
        jp_ws(j);
        if (j->i >= j->len || j->p[j->i] != '"') { j->err = -2; j->errpos = j->i; goto fail; }
        PyObject* key = jp_str(j, 1);
        if (key == NULL) goto fail;
        jp_ws(j);
        if (j->i >= j->len || j->p[j->i] != ':') {
            Py_DECREF(key);
            j->err = -2;
            j->errpos = j->i;
            goto fail;
        }
        j->i++;
        PyObject* val = jp_value(j);
        if (val == NULL) { Py_DECREF(key); goto fail; }
        int rc = PyDict_SetItem(d, key, val);
        Py_DECREF(key);
        Py_DECREF(val);
        if (rc < 0) { j->err = -1; goto fail; }
        jp_ws(j);
        if (j->i >= j->len) { j->err = -2; j->errpos = j->i; goto fail; }
        if (j->p[j->i] == ',') { j->i++; continue; }
        if (j->p[j->i] == '}') { j->i++; break; }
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
    jp_ws(j);
    if (j->i < j->len && j->p[j->i] == ']') { j->i++; j->depth--; return a; }
    for (;;) {
        PyObject* v = jp_value(j);
        if (v == NULL) goto fail;
        int rc = PyList_Append(a, v);
        Py_DECREF(v);
        if (rc < 0) { j->err = -1; goto fail; }
        jp_ws(j);
        if (j->i >= j->len) { j->err = -2; j->errpos = j->i; goto fail; }
        if (j->p[j->i] == ',') { j->i++; continue; }
        if (j->p[j->i] == ']') { j->i++; break; }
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

static PyObject* jp_value(jp* j) {
    if (j->depth >= YEP_JP_MAX) { j->err = -2; j->errpos = j->i; return NULL; }
    jp_ws(j);
    if (j->i >= j->len) { j->err = -2; j->errpos = j->i; return NULL; }
    char c = j->p[j->i];
    if (c == '{') return jp_object(j);
    if (c == '[') return jp_array(j);
    if (c == '"') return jp_str(j, 0);
    if (c == 't' || c == 'f' || c == 'n') {
        const char* word = c == 't' ? "true" : (c == 'f' ? "false" : "null");
        if (!yep_json_literal(j->p, j->len, &j->i, word)) {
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

static void jp_release(jp* j) {
    for (uint32_t k = 0; k <= j->kmask; k++) Py_XDECREF(j->kc[k].key);
    free(j->scratch);
}

/* The table is sized to the document (#249): a slot can only be claimed
 * by a key, and the shortest key the grammar admits costs four bytes of
 * wire ('"k",' or '"k":'), so len/8 slots cover any document's distinct
 * keys with room for the hash's collisions. The full 1024-slot table is
 * 72 KiB — zeroing it and walking it again on release was ~1.3 us on
 * EVERY parse, 3x the whole materialization of a 142-byte document
 * (measured: loads('{}') 1.36 us, msgspec 0.10 us). Slots stay a power
 * of two so the mask is the only arithmetic. */
static uint32_t jp_slots(size_t len) {
    size_t want = len >> 3;
    uint32_t slots = 16;
    while ((size_t)slots < want && slots < YEP_KC) slots <<= 1;
    return slots;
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

static PyObject* py_loads(PyObject* self, PyObject* args) {
    (void)self;
    PyObject* obj;
    if (!PyArg_ParseTuple(args, "O", &obj)) return NULL;
    const char* data;
    Py_ssize_t dlen;
    PyObject* keepalive = NULL;
    if (PyUnicode_Check(obj)) {
        /* limited-API safe: PyUnicode_AsUTF8AndSize is 3.10+ stable */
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
    j.kmask = jp_slots((size_t)dlen) - 1;
    memset(j.kc, 0, ((size_t)j.kmask + 1) * sizeof(kcent));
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
         * bytes): loads_error copies the document text out of it, so
         * the buffer must outlive that read — releasing it before was
         * a use-after-free on every str-input error path, and on the
         * trailing-content check above (the freed block's bytes are
         * whatever the allocator left there). */
        PyObject* exc = loads_error(&j, data, dlen);
        jp_release(&j);
        Py_XDECREF(keepalive); /* the parse never retains the input buffer */
        if (exc == NULL) return NULL;
        PyErr_SetObject(JSONDecodeError, exc);
        Py_DECREF(exc);
        return NULL;
    }
    jp_release(&j);
    Py_XDECREF(keepalive); /* the parse never retains the input buffer */
    return v;
}

/* ---- the wire encoder (native dumps; yeptris-py#249 remainder) --------
 *
 * json.py's dump floor was CPython's _json C encoder — but it hands
 * the wire back as a CHUNK ITERATOR: every key, colon, comma and value
 * is a separate str object, collected and joined ("".join(enc(obj, 0))).
 * On the serialbench documents that is ~8x msgspec's direct-buffer
 * encoder (the "CPython host-encode floor" the issue names).
 *
 * This is the same tree walk writing ONE growable byte buffer: the
 * bytes are CPython's wire exactly (ensure_ascii=False: '"', '\\' and
 * the C0 controls escaped, \b \f \n \r \t spelled, lowercase \u00xx
 * otherwise, every byte >= 0x20 raw UTF-8; float reprs from repr() of
 * the exact float VALUE — a float subclass's __repr__ never reaches
 * the wire; ints decimal; the separators the padding picks). json.py
 * proves the equivalence on the LOADED interpreter before trusting it
 * (the wire probe; a drift keeps the stdlib route) — the
 * trust-then-verify law the canonical probe below rides.
 *
 * Answers None when anything is outside this table — a class the json
 * data model does not carry, a dict key needing CPython's coercion
 * (int/float/bool/None keys), a non-finite float, a lone surrogate
 * (PyUnicode_AsUTF8String refuses it), a cycle past the depth cap —
 * and the stdlib route owns the verdict byte for byte (its TypeError /
 * ValueError / RecursionError / UnicodeEncodeError unchanged).
 * Stable ABI only (3.9+ abi3): PyTypeObjects compare through Py_TYPE,
 * floats through PyFloat_AsDouble + a fresh exact float. */
#include <float.h>

#define YEP_WIRE_MAX_DEPTH 900

typedef struct {
    char* p;
    size_t len;
    size_t cap;
    int has_float; /* a float value reached the wire (json.py's gate) */
} wbuf;

static int wb_grow(wbuf* b, size_t k) {
    size_t cap = b->cap ? b->cap : 128;
    while (cap < b->len + k) {
        if (cap > ((size_t)-1) / 2) return 0;
        cap *= 2;
    }
    char* np = (char*)realloc(b->p, cap);
    if (np == NULL) return 0;
    b->p = np;
    b->cap = cap;
    return 1;
}

static int wb_put(wbuf* b, const char* s, size_t k) {
    if (k > b->cap - b->len && !wb_grow(b, k)) return 0;
    memcpy(b->p + b->len, s, k);
    b->len += k;
    return 1;
}

static int wb_putc(wbuf* b, char c) {
    if (b->cap - b->len < 1 && !wb_grow(b, 1)) return 0;
    b->p[b->len++] = c;
    return 1;
}

static const char WB_HEX[16] = "0123456789abcdef";

/* A Python str as CPython's ensure_ascii=False wire string: the quotes
 * and backslash escaped, \b \f \n \r \t spelled, any other byte below
 * 0x20 as a lowercase \u00xx, everything else the raw UTF-8 bytes.
 * PyUnicode_AsUTF8String refuses a lone surrogate (error cleared: the
 * stdlib route raises the UnicodeEncodeError the face always raised). */
static int wb_json_str(wbuf* b, PyObject* s) {
    PyObject* by = PyUnicode_AsUTF8String(s);
    if (by == NULL) {
        PyErr_Clear();
        return 0;
    }
    const char* p = PyBytes_AsString(by);
    Py_ssize_t n = PyBytes_Size(by);
    int ok = wb_putc(b, '"');
    Py_ssize_t i = 0, start = 0;
    while (ok && i < n) {
        unsigned char c = (unsigned char)p[i];
        if (c >= 0x20 && c != '"' && c != '\\') {
            i++;
            continue;
        }
        if (i > start && !wb_put(b, p + start, (size_t)(i - start))) {
            ok = 0;
            break;
        }
        char esc[6];
        size_t el = 2;
        switch (c) {
        case '"': esc[0] = '\\'; esc[1] = '"'; break;
        case '\\': esc[0] = '\\'; esc[1] = '\\'; break;
        case '\b': esc[0] = '\\'; esc[1] = 'b'; break;
        case '\f': esc[0] = '\\'; esc[1] = 'f'; break;
        case '\n': esc[0] = '\\'; esc[1] = 'n'; break;
        case '\r': esc[0] = '\\'; esc[1] = 'r'; break;
        case '\t': esc[0] = '\\'; esc[1] = 't'; break;
        default: /* another C0 control: lowercase \u00xx */
            esc[0] = '\\'; esc[1] = 'u'; esc[2] = '0'; esc[3] = '0';
            esc[4] = WB_HEX[c >> 4]; esc[5] = WB_HEX[c & 15];
            el = 6;
            break;
        }
        if (!wb_put(b, esc, el)) {
            ok = 0;
            break;
        }
        i++;
        start = i;
    }
    if (ok && i > start) ok = wb_put(b, p + start, (size_t)(i - start));
    if (ok) ok = wb_putc(b, '"');
    Py_DECREF(by);
    return ok;
}

static int wb_int64(wbuf* b, long long v) {
    char tmp[24];
    size_t i = sizeof(tmp);
    unsigned long long u = v < 0 ? (unsigned long long)(-(v + 1)) + 1ull
                                 : (unsigned long long)v;
    do {
        tmp[--i] = (char)('0' + (u % 10ull));
        u /= 10ull;
    } while (u != 0);
    if (v < 0) tmp[--i] = '-';
    return wb_put(b, tmp + i, sizeof(tmp) - i);
}

/* repr() of the float VALUE: json's floatstr formats the value, never
 * a subclass's __repr__ (the probe corpus pins it). Non-finite answers
 * 0 — json refuses it (ValueError) and the stdlib route raises. */
static int wb_float(wbuf* b, PyObject* v) {
    PyObject* exact = v;
    if (Py_TYPE(v) != &PyFloat_Type) {
        double d = PyFloat_AsDouble(v);
        if (d == -1.0 && PyErr_Occurred()) {
            PyErr_Clear();
            return 0;
        }
        exact = PyFloat_FromDouble(d);
        if (exact == NULL) {
            PyErr_Clear();
            return 0;
        }
    }
    double d = PyFloat_AsDouble(exact);
    if (d != d || d > DBL_MAX || d < -DBL_MAX) {
        if (exact != v) Py_DECREF(exact);
        return 0;
    }
    PyObject* r = PyObject_Repr(exact);
    if (exact != v) Py_DECREF(exact);
    if (r == NULL) {
        PyErr_Clear();
        return 0;
    }
    PyObject* by = PyUnicode_AsUTF8String(r);
    Py_DECREF(r);
    if (by == NULL) {
        PyErr_Clear();
        return 0;
    }
    int ok = wb_put(b, PyBytes_AsString(by), (size_t)PyBytes_Size(by));
    Py_DECREF(by);
    if (ok) b->has_float = 1;
    return ok;
}

static int wb_value(wbuf* b, PyObject* v, int depth, int compact);

static int wb_dict(wbuf* b, PyObject* d, int depth, int compact) {
    const char* colon = compact ? ":" : ": ";
    const char* comma = compact ? "," : ", ";
    Py_ssize_t pos = 0;
    PyObject *k, *val;
    int first = 1;
    if (!wb_putc(b, '{')) return 0;
    while (PyDict_Next(d, &pos, &k, &val)) {
        if (!PyUnicode_Check(k)) return 0; /* coercing keys: stdlib route */
        if (!first && !wb_put(b, comma, compact ? 1u : 2u)) return 0;
        first = 0;
        if (!wb_json_str(b, k)) return 0;
        if (!wb_put(b, colon, compact ? 1u : 2u)) return 0;
        if (!wb_value(b, val, depth + 1, compact)) return 0;
    }
    return wb_putc(b, '}');
}

static int wb_seq(wbuf* b, PyObject* s, int is_tuple, int depth, int compact) {
    const char* comma = compact ? "," : ", ";
    Py_ssize_t n = is_tuple ? PyTuple_Size(s) : PyList_Size(s);
    if (n < 0) {
        PyErr_Clear();
        return 0;
    }
    if (!wb_putc(b, '[')) return 0;
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject* item = is_tuple ? PyTuple_GetItem(s, i) : PyList_GetItem(s, i);
        if (item == NULL) {
            PyErr_Clear();
            return 0;
        }
        if (i > 0 && !wb_put(b, comma, compact ? 1u : 2u)) return 0;
        if (!wb_value(b, item, depth + 1, compact)) return 0;
    }
    return wb_putc(b, ']');
}

static int wb_value(wbuf* b, PyObject* v, int depth, int compact) {
    if (depth > YEP_WIRE_MAX_DEPTH) return 0; /* a cycle: the walk's cap owns it */
    if (v == Py_None) return wb_put(b, "null", 4);
    if (v == Py_True) return wb_put(b, "true", 4);
    if (v == Py_False) return wb_put(b, "false", 5);
    if (PyUnicode_Check(v)) return wb_json_str(b, v);
    if (Py_TYPE(v) == &PyLong_Type) {
        int ov = 0;
        long long ll = PyLong_AsLongLongAndOverflow(v, &ov);
        if (ov == 0) {
            if (ll == -1 && PyErr_Occurred()) {
                PyErr_Clear();
                return 0;
            }
            return wb_int64(b, ll);
        }
        /* beyond int64: the int's own exact decimal digits */
        PyObject* s = PyObject_Str(v);
        if (s == NULL) {
            PyErr_Clear();
            return 0;
        }
        PyObject* by = PyUnicode_AsUTF8String(s);
        Py_DECREF(s);
        if (by == NULL) {
            PyErr_Clear();
            return 0;
        }
        int ok = wb_put(b, PyBytes_AsString(by), (size_t)PyBytes_Size(by));
        Py_DECREF(by);
        return ok;
    }
    if (PyLong_Check(v)) { /* int subclass: the value, not its __str__ */
        int ov = 0;
        long long ll = PyLong_AsLongLongAndOverflow(v, &ov);
        if (ov == 0 && !(ll == -1 && PyErr_Occurred())) return wb_int64(b, ll);
        PyErr_Clear();
        return 0; /* a big int subclass: the stdlib route formats it */
    }
    if (PyFloat_Check(v)) return wb_float(b, v);
    if (PyDict_Check(v)) return wb_dict(b, v, depth, compact);
    if (PyList_Check(v)) return wb_seq(b, v, 0, depth, compact);
    if (PyTuple_Check(v)) return wb_seq(b, v, 1, depth, compact);
    return 0; /* outside the JSON data model: stdlib raises its TypeError */
}

/* The shared body: the wire str, or NULL (Python error cleared) when the
 * object is outside the encoder's table. `b.has_float` is the float
 * verdict the dumps gate reads: a float value anywhere in the walk means
 * the canonical writer's spelling may differ, so the gate takes the
 * engine route without scanning or re-parsing the wire. */
static PyObject* wire_encode_body(PyObject* obj, int compact, int* has_float) {
    wbuf b;
    b.p = NULL;
    b.len = 0;
    b.cap = 0;
    b.has_float = 0;
    *has_float = 0;
    if (!wb_value(&b, obj, 0, compact)) {
        free(b.p);
        PyErr_Clear(); /* outside the table: the stdlib route owns the verdict */
        return NULL;
    }
    PyObject* out = PyUnicode_DecodeUTF8(b.p, (Py_ssize_t)b.len, NULL);
    *has_float = b.has_float;
    free(b.p);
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
    int hf = 0;
    PyObject* out = wire_encode_body(obj, compact != 0, &hf);
    if (out == NULL) Py_RETURN_NONE;
    return out;
}

/* wire_encode + the float verdict: `(wire, has_float)` or None. The
 * tuple is the dumps gate's door: no shared mutable state, no second
 * scan of the wire. */
static PyObject* py_wire_encode_ex(PyObject* self, PyObject* args) {
    (void)self;
    PyObject* obj;
    int compact = 1;
    if (!PyArg_ParseTuple(args, "O|p", &obj, &compact)) return NULL;
    int hf = 0;
    PyObject* out = wire_encode_body(obj, compact != 0, &hf);
    if (out == NULL) Py_RETURN_NONE;
    PyObject* tup = PyTuple_New(2);
    if (tup == NULL) {
        Py_DECREF(out);
        return NULL;
    }
    PyObject* flag = hf ? Py_True : Py_False;
    Py_INCREF(flag);
    /* PyTuple_SetItem steals the references (the limited-API form) */
    if (PyTuple_SetItem(tup, 0, out) != 0 || PyTuple_SetItem(tup, 1, flag) != 0) {
        Py_DECREF(tup);
        return NULL;
    }
    return tup;
}

static PyObject* py_cache_mode(PyObject* self, PyObject* args) {
    (void)self;
    (void)args;
    return PyLong_FromLong(yep_cache_mode == 0 ? 1 : 0);
}

static PyMethodDef methods[] = {
    {"loads", py_loads, METH_VARARGS, "Parse strict JSON text into Python objects."},
    {"wire_encode", py_wire_encode, METH_VARARGS,
     "The stdlib JSON wire for a plain Python value (None when the class "
     "or a coercion is outside the table: the stdlib route owns it)."},
    {"wire_encode_ex", py_wire_encode_ex, METH_VARARGS,
     "(wire, has_float) for a plain Python value, or None: wire_encode plus "
     "the dumps gate's float verdict in one call."},
    {"cache_mode", py_cache_mode, METH_NOARGS, "1 when the token cache is on."},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef moduledef = {
    PyModuleDef_HEAD_INIT,
    "yeptris._native",
    "Fused RFC 8259 scanner/materializer over libyeptris kernels.",
    -1,
    methods,
    NULL, NULL, NULL, NULL,
};

PyMODINIT_FUNC PyInit__native(void) {
    const char* cm = getenv("YEPTRIS_NATIVE_CACHE");
    if (cm != NULL && strcmp(cm, "off") == 0) yep_cache_mode = 1;
    PyObject* m = PyModule_Create(&moduledef);
    if (m == NULL) return NULL;
    PyObject* jd = PyImport_ImportModule("json.decoder");
    if (jd == NULL) { Py_DECREF(m); return NULL; }
    JSONDecodeError = PyObject_GetAttrString(jd, "JSONDecodeError");
    Py_DECREF(jd);
    if (JSONDecodeError == NULL) { Py_DECREF(m); return NULL; }
    return m;
}

/* The per-version twin of yeptris_native.c (#269): the SAME source
 * compiled without Py_LIMITED_API under the module name
 * yeptris._native_fast (setup.py's "versioned" allele). The wrapper TU
 * keeps build/temp's object files apart from the abi3 build's; the
 * package imports this module first when present (yeptris._ffi.load_native),
 * the abi3 baseline behind it. */
#define YEP_NATIVE_MODULE _native_fast
#include "yeptris_native.c"

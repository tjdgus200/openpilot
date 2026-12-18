/* x86_64 test-archive compatibility for WSL glibc test only. */
#include <stdarg.h>
#include <stdio.h>
int __isoc23_sscanf(const char *s, const char *format, ...) {
  va_list args;
  va_start(args, format);
  int result = vsscanf(s, format, args);
  va_end(args);
  return result;
}

#include <stdlib.h>
long __isoc23_strtol(const char *p, char **end, int base) { return strtol(p, end, base); }
long long __isoc23_strtoll(const char *p, char **end, int base) { return strtoll(p, end, base); }
unsigned long __isoc23_strtoul(const char *p, char **end, int base) { return strtoul(p, end, base); }

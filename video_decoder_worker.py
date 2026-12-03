"""Trusted exec wrapper: Linux hard limits survive replacement by FFmpeg/ffprobe."""
import os
import sys

# Debian FFmpeg's shared-library mappings alone need about 261 MiB of virtual
# address space (about 44 MiB resident). Keep a separate, smaller heap/data cap;
# neither value is an RSS limit. Both are inherited across exec and cannot grow.
MEMORY_BYTES = 384 * 1024 * 1024
DATA_BYTES = 128 * 1024 * 1024
CPU_SECONDS = 6


def main():
    if len(sys.argv) < 3 or not os.path.isabs(sys.argv[1]):
        return 2
    if sys.platform != 'win32':
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
        resource.setrlimit(resource.RLIMIT_DATA, (DATA_BYTES, DATA_BYTES))
        resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    # No shell, child spawning or input-derived filenames. The process identity
    # is retained, so timeout/cancellation kills the actual decoder.
    os.execv(sys.argv[1], sys.argv[1:])


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        sys.exit(2)

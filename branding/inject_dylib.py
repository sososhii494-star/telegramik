#!/usr/bin/env python3
"""Добавляет в Mach-O (тонкий или fat) команду LC_LOAD_DYLIB, чтобы приложение само грузило dylib.
Использование: inject_dylib.py <бинарник> @rpath/SideloadFix.dylib
Место берётся из свободного пространства после load commands (у сборок Xcode его хватает)."""
import struct
import sys

LC_LOAD_DYLIB = 0xC
MH_MAGIC_64 = 0xFEEDFACF
FAT_MAGIC = 0xCAFEBABE
FAT_MAGIC_64 = 0xCAFEBABF
LC_SEGMENT_64 = 0x19


def patch_slice(data, off, dylib):
    magic, = struct.unpack_from("<I", data, off)
    if magic != MH_MAGIC_64:
        raise SystemExit("не 64-битный Mach-O (magic %#x)" % magic)
    _, _, _, _, ncmds, sizeofcmds, _, _ = struct.unpack_from("<IiiIIIII", data, off)
    hdr = 32
    p = off + hdr
    first_sect = None
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", data, p)
        if cmd in (LC_LOAD_DYLIB, 0x80000018, 0x8000001F):  # LOAD / WEAK / REEXPORT
            name_off, = struct.unpack_from("<I", data, p + 8)
            name = bytes(data[p + name_off:p + size]).split(b"\0", 1)[0].decode()
            if name == dylib:
                print("уже подключено:", dylib)
                return False
        if cmd == LC_SEGMENT_64:
            nsects, = struct.unpack_from("<I", data, p + 64)
            for i in range(nsects):
                s = p + 72 + i * 80
                sec_off, = struct.unpack_from("<I", data, s + 48)
                if sec_off and (first_sect is None or sec_off < first_sect):
                    first_sect = sec_off
        p += size
    name = dylib.encode() + b"\0"
    cmdsize = (24 + len(name) + 7) & ~7
    end = off + hdr + sizeofcmds
    limit = off + (first_sect if first_sect else len(data) - off)
    if end + cmdsize > limit or any(data[end:end + cmdsize]):
        raise SystemExit("нет места для новой команды в заголовке")
    cmd = struct.pack("<IIIIII", LC_LOAD_DYLIB, cmdsize, 24, 2, 0x10000, 0x10000) + name
    cmd += b"\0" * (cmdsize - len(cmd))
    data[end:end + cmdsize] = cmd
    struct.pack_into("<II", data, off + 16, ncmds + 1, sizeofcmds + cmdsize)
    print("подключено:", dylib)
    return True


def main():
    path, dylib = sys.argv[1], sys.argv[2]
    data = bytearray(open(path, "rb").read())
    magic, = struct.unpack_from(">I", data, 0)
    changed = False
    if magic in (FAT_MAGIC, FAT_MAGIC_64):
        n, = struct.unpack_from(">I", data, 4)
        for i in range(n):
            if magic == FAT_MAGIC:
                _, _, off, _, _ = struct.unpack_from(">iiIII", data, 8 + i * 20)
            else:
                _, _, off, _, _, _ = struct.unpack_from(">iiQQII", data, 8 + i * 32)
            changed |= patch_slice(data, off, dylib)
    else:
        changed = patch_slice(data, 0, dylib)
    if changed:
        open(path, "wb").write(data)


if __name__ == "__main__":
    main()

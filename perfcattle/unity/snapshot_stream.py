"""Convert little-endian Unity 2022.3 MemorySnapshotProcess v16 streams."""
import mmap
import os
import struct
import tempfile

from .snapshot_parser import (DIRECTORY_SIGNATURE, FOOTER_SIGNATURE,
                              SECTION_VERSION, SNAPSHOT_MAGIC_NEW)


# EntryType numbers and chapter kinds from MemorySnapshotFileWriter::OpenChapter.
_SINGLE = {0, 1, 2, 3, 4, 59, 60}
_DYNAMIC = {5, 11, 19, 21, 23, 24, 25, 26, 33, 36, 37, 46, 52, 55, 57,
            62, 63, 64, 73, 82, 87}
_WIDE = {12, 13, 14, 15, 18, 20, 29, 35, 38, 40, 41, 42, 43, 48, 49,
         53, 56, 61, 70, 71, 72, 75, 76, 77, 78, 79, 83, 84, 85}
_WIDTH = [8 if i in _WIDE else 4 for i in range(88)]
_WIDTH[34], _WIDTH[86] = 1, 2
_U32 = struct.Struct('<I')
_U64 = struct.Struct('<Q')


class _Stream:
    def __init__(self, data):
        self.data = data
        self.pos = 0
        self.columns = [bytearray() for _ in _WIDTH]
        self.offsets = {i: bytearray(8) for i in _DYNAMIC}
        self.singles = set()

    def take(self, size):
        start = self.pos
        if size > len(self.data) - start:
            raise ValueError('truncated snapshot at byte %d' % start)
        self.pos += size
        return self.data[start:self.pos]

    def number(self, fmt=_U32):
        value = fmt.unpack_from(self.data, self.pos)[0]
        self.pos += fmt.size
        return value

    def expect(self, value):
        if self.number() != value:
            raise ValueError('expected %#x at byte %d' % (value, self.pos - 4))

    def records(self, magic):
        self.expect(magic)
        return range(self.number())

    def single(self, key, size):
        self.columns[key].extend(self.take(size))
        self.singles.add(key)

    def dynamic(self, key, data):
        self.columns[key].extend(data)
        self.offsets[key].extend(_U64.pack(len(self.columns[key])))

    def blob(self, key):
        self.dynamic(key, self.take(self.number()))

    def fixed(self, *keys):
        for key in keys:
            self.columns[key].extend(self.take(_WIDTH[key]))

    def managed(self):
        for magic, key in ((0x9111DAAA, 18), (0x147358AA, 20)):
            for _ in self.records(magic):
                self.fixed(key)
                self.blob(key + 1)
        for index in self.records(0x4891AEFD):
            self.fixed(22, 27)
            first = len(self.columns[31]) // 4
            # Array types carry neither fields nor a static-data length.
            if self.columns[22][-4] & 2:
                self.dynamic(26, b'')
            else:
                for _ in range(self.number()):
                    self.fixed(31, 32)
                    self.blob(33)
                    self.fixed(34)
                self.blob(26)
            end = len(self.columns[31]) // 4
            self.dynamic(25, b''.join(map(_U32.pack, range(first, end))))
            self.blob(23)
            self.blob(24)
            self.fixed(29, 28)
            self.columns[30].extend(_U32.pack(index))
        handles = self.records(0x3456132C)
        self.columns[15].extend(self.take(len(handles) * 8))

    def objects(self):
        for index in self.records(0x78514753):
            self.expect(index)
            self.fixed(6)
            self.blob(5)
        for _ in self.records(0x6173FAFE):
            self.blob(11)
            self.fixed(10, 13, 7, 8, 9, 12, 14, 58)
            for _ in range(self.number()):
                self.fixed(16, 17)
            metadata = self.number()
            self.columns[81].extend(_U32.pack(metadata))
            if metadata != 0xffffffff:
                if metadata != len(self.offsets[82]) // 8 - 1:
                    raise ValueError('invalid object metadata index')
                self.blob(82)
        for _ in self.records(0x2913BEEF):
            self.blob(62)
            self.fixed(65)
            self.blob(63)
            self.blob(64)
            self.fixed(67, 66)
            count = _U32.unpack_from(self.columns[66], -4)[0]
            self.columns[68].extend(self.take(count * 4))

    def allocations(self, flags):
        self.expect(0x0324ABAA)
        self.expect(0x3734BEEF)
        self.expect(0x20180124)
        for _ in self.records(0x1234EFAB):
            self.blob(52)
            self.fixed(61, 69)
        for _ in self.records(0x4321BAFE):
            self.expect(0x5674AAAA)
            self.fixed(35)
            self.expect(0x7589AEAA)
            self.blob(36)
            self.expect(0x4374BEAA)
            self.blob(37)
            self.expect(0x8883CEAA)
            self.fixed(38)
            self.expect(0x4638AEEF)
        for _ in self.records(0x1638EFAB):
            self.fixed(70, 71, 72)
        for _ in self.records(0xFD34EFAB):
            self.blob(73)
            self.fixed(74, 75, 76, 77, 78, 79, 80)
        self.regions()
        if flags & 8:
            while True:
                marker = self.number()
                if marker == 0x2334AADA:
                    break
                if marker != 0x3283AFAA:
                    raise ValueError('invalid allocation site marker')
                self.fixed(53, 54)
                count = self.number()
                self.expect(count * 8)
                self.dynamic(55, self.take(count * 8))
        if flags & 16:
            for _ in self.records(0x8738ACAA):
                self.fixed(56)
                self.blob(57)
            self.expect(0x8376ECAA)
        self.expect(0x4525EDFF)

    def regions(self):
        # Region indices are implicit. Parent counts include nested allocations.
        stack = []
        columns = self.columns
        while True:
            marker = self.number()
            if marker == 0x5674AAEA:
                self.blob(46)
                self.fixed(48, 49)
                columns[47].extend(stack[-1][0] if stack else b'\xff' * 4)
                index = len(columns[51]) // 4
                first = len(columns[39]) // 4
                columns[50].extend(_U32.pack(first))
                columns[51].extend(bytes(4))
                stack.append((_U32.pack(index), first))
            elif marker == 0x7653AEEA and stack:
                region, first = stack.pop()
                _U32.pack_into(columns[51], _U32.unpack(region)[0] * 4,
                               len(columns[39]) // 4 - first)
                if not stack:
                    return
            elif marker == 0x27638EEF and stack:
                columns[39].extend(stack[-1][0])
                self.fixed(42, 43, 40, 44, 45, 41)
                # SerializeAllocationStateData consumes one extra int, not an entry.
                self.number()
            else:
                raise ValueError('invalid region marker at byte %d' % (self.pos - 4))

    def decode(self):
        self.expect(0xFABCED01)
        self.single(0, 4)
        if self.columns[0] != _U32.pack(16):
            raise ValueError('unsupported snapshot stream version')
        self.single(1, 8)
        self.single(2, self.number(_U64))
        self.single(3, 4)
        flags = _U32.unpack(self.columns[3])[0]
        if flags & ~31:
            raise ValueError('unknown snapshot capture flags')
        if flags & 1:
            self.managed()
        if flags & 2:
            self.objects()
        self.expect(0x0183EFAC)
        self.single(4, 24)
        if flags & 4:
            self.allocations(flags)
        for key, size in ((59, 520), (60, 264)):
            if self.number(_U64) != size:
                raise ValueError('invalid profile target size')
            self.single(key, size)
        for _ in self.records(0x22030901):
            self.fixed(83, 84, 85, 86)
            self.blob(87)
        self.expect(0x22030902)
        self.expect(0x865EEAAF)
        if self.pos != len(self.data):
            raise ValueError('trailing snapshot data')

    def write(self, file):
        # One block per populated chapter, with contiguous 4 MiB chunks.
        file.write(SNAPSHOT_MAGIC_NEW)
        blocks = []
        chapters = [0] * len(self.columns)
        chunk = 4 << 20
        for key, payload in enumerate(self.columns):
            offsets = self.offsets.get(key)
            if not payload and key not in self.singles and not (offsets and len(offsets) > 8):
                continue
            start = file.tell()
            file.write(payload)
            block = len(blocks)
            blocks.append(file.tell())
            file.write(struct.pack('<QQ', chunk, len(payload)))
            for pos in range(0, len(payload), chunk):
                file.write(_U64.pack(start + pos))
            chapters[key] = file.tell()
            if key in _SINGLE:
                file.write(struct.pack('<HIIQ', 1, block, len(payload), 0))
            elif offsets is not None:
                file.write(struct.pack('<HII', 3, block, len(offsets) // 8 - 1))
                file.write(offsets)
            else:
                size = _WIDTH[key]
                file.write(struct.pack('<HIII', 2, block, size, len(payload) // size))
        table = file.tell()
        file.write(struct.pack('<II', SECTION_VERSION, len(blocks)))
        file.write(struct.pack('<%dQ' % len(blocks), *blocks))
        directory = file.tell()
        file.write(struct.pack('<IIQI', DIRECTORY_SIGNATURE, SECTION_VERSION, table, len(chapters)))
        file.write(struct.pack('<88Q', *chapters))
        file.write(struct.pack('<QI', directory, FOOTER_SIGNATURE))


def convert_snapshot(source, target):
    """Validate the entire stream before atomically publishing a .snap file."""
    temporary = None
    try:
        if os.path.exists(target) and os.path.samefile(source, target):
            raise ValueError('source and target must be different')
        with open(source, 'rb') as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            stream = _Stream(data)
            stream.decode()
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(target)),
                                         delete=False) as output:
            temporary = output.name
            stream.write(output)
        os.replace(temporary, target)
        temporary = None
    except (OSError, struct.error, OverflowError) as exc:
        raise ValueError('snapshot conversion failed: %s' % exc) from exc
    finally:
        if temporary is not None:
            os.unlink(temporary)

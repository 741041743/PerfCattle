import struct

import pytest

from perfcattle.unity.snapshot_parser import NewSnapshotReader, parse_snapshot
from perfcattle.unity.snapshot_stream import convert_snapshot


def words(*values):
    return struct.pack('<%dI' % len(values), *values)


def blob(data):
    return words(len(data)) + data


def stream():
    return b''.join((
        words(0xFABCED01, 16, 0, 0, 0, 0, 7),
        words(0x9111DAAA, 1, 100, 0), blob(b'heap'),
        words(0x147358AA, 0, 0x4891AEFD, 2),
        words(0, 0xffffffff, 1, 8, 1), blob(b'field'), b'\x01', blob(b'static'),
        blob(b'T'), blob(b'A'), words(10, 0, 16),
        words(2, 0), blob(b'T[]'), blob(b'A'), words(20, 0, 32),
        words(0x3456132C, 1, 100, 0),
        words(0x78514753, 1, 0, 0xffffffff), blob(b'Object'),
        words(0x6173FAFE, 1), blob(b'name'),
        struct.pack('<IQIIIQQI', 7, 100, 0, 0, 0, 4096, 1, 0),
        words(1, 7, 8, 0), blob(b'meta'), words(0x2913BEEF, 0),
        words(0x0183EFAC, 8, 16, 32, 16, 24, 16),
        words(0x0324ABAA, 0x3734BEEF, 0x20180124, 0x1234EFAB, 1),
        blob(b'Label'), words(32, 0, 3, 0x4321BAFE, 1),
        words(0x5674AAAA, 1, 0, 0x7589AEAA), blob(b'Area'),
        words(0x4374BEAA), blob(b'Root'), words(0x8883CEAA, 32, 0, 0x4638AEEF),
        words(0x1638EFAB, 0, 0xFD34EFAB, 0),
        words(0x5674AAEA), blob(b'Outer'), words(0, 0, 4096, 0),
        words(0x5674AAEA), blob(b'Inner'), words(0, 0, 512, 0),
        words(0x27638EEF), struct.pack('<QQQIIQi', 128, 32, 1, 8, 0, 0, -1),
        words(0x7653AEEA, 0x7653AEEA, 0x4525EDFF),
        words(520, 0), bytes(520), words(264, 0), bytes(264),
        words(0x22030901, 1), struct.pack('<QQQH', 4096, 512, 128, 1),
        blob(b'mapped'), words(0x22030902, 0x865EEAAF),
    ))


def test_convert_stream(tmp_path):
    source, target = tmp_path / 'source', tmp_path / 'target.snap'
    source.write_bytes(stream())
    assert convert_snapshot(source, target) is None
    with NewSnapshotReader(str(target)) as reader:
        assert reader._entry_element('ManagedHeapSections_Bytes', 0) == b'heap'
        assert reader._entry_element('TypeDescriptions_FieldIndices', 0) == words(0)
        assert reader._entry_element('TypeDescriptions_FieldIndices', 1) == b''
        assert reader._entry_raw('NativeMemoryRegions_NumAllocations') == words(1, 1)
        assert reader._entry_raw('NativeAllocations_MemoryRegionIndex') == words(1)
        assert reader._entry_raw('NativeRootReferences_ObjectName') == b'Root'
        assert reader._entry_raw('ObjectMetaData_MetaDataBuffer') == b'meta'
        assert reader._entry_raw('SystemMemoryRegions_Name') == b'mapped'
    assert parse_snapshot(str(target))['capture']['capture_flags'] == 7


def test_optional_sites_and_callstacks(tmp_path):
    source, target = tmp_path / 'source', tmp_path / 'target.snap'
    data = stream().replace(words(7, 0x9111DAAA), words(31, 0x9111DAAA))
    sites = (words(0x3283AFAA, 42, 0, 0, 1) + blob(words(99, 0)) +
             words(0x2334AADA, 0x8738ACAA, 1, 99, 0) + blob(b'frame') +
             words(0x8376ECAA, 0x4525EDFF))
    source.write_bytes(data.replace(words(0x4525EDFF), sites))
    convert_snapshot(source, target)
    with NewSnapshotReader(str(target)) as reader:
        assert reader._entry_element('NativeAllocationSites_CallstackSymbols', 0) == words(99, 0)
        assert reader._entry_raw('NativeCallstackSymbol_ReadableStackTrace') == b'frame'


def test_no_optional_sections(tmp_path):
    source, target = tmp_path / 'source', tmp_path / 'target.snap'
    data = stream()
    source.write_bytes(data[:24] + words(0) + words(0x0183EFAC, 8, 16, 32, 16, 24, 16) +
                       data[data.index(words(0x4525EDFF)) + 4:])
    convert_snapshot(source, target)
    with NewSnapshotReader(str(target)) as reader:
        assert not reader.has_entry('NativeAllocations_Size')
        assert reader._entry_raw('SystemMemoryRegions_Type') == b'\x01\x00'


@pytest.mark.parametrize('invalid', [b'', b'bad!', stream()[:-1], stream() + b'x',
                                     stream().replace(words(0x7589AEAA), words(0)),
                                     stream().replace(words(16), words(17), 1),
                                     stream().replace(blob(b'heap'), words(0xffffffff))])
def test_reject_invalid_without_output(tmp_path, invalid):
    source, target = tmp_path / 'source', tmp_path / 'target.snap'
    source.write_bytes(invalid)
    with pytest.raises(ValueError):
        convert_snapshot(source, target)
    assert not target.exists()
    target.write_bytes(b'original')
    with pytest.raises(ValueError):
        convert_snapshot(source, target)
    assert target.read_bytes() == b'original'

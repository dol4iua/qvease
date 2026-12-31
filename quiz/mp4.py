"""Виправлення фрагментованих MP4, які записує браузер або програма запису екрана."""
import struct

CONTAINERS = (b'moov', b'trak', b'mdia', b'mvex')
# Опис відео займає кілобайти, у довгих фільмах мегабайти. Більший означає пошкоджений файл
MAX_MOOV_BYTES = 64 * 1024 * 1024


def _boxes(data, start, end):
    while start + 8 <= end:
        size, kind = struct.unpack_from('>I4s', data, start)
        header = 8
        if size == 1 and start + 16 <= end:
            size, header = struct.unpack_from('>Q', data, start + 8)[0], 16
        elif size == 0:
            size = end - start
        if size < header or start + size > end:
            return
        yield kind, start + header, start + size
        if kind in CONTAINERS:
            yield from _boxes(data, start + header, start + size)
        start += size


def _read_moov(file):
    """Повертає місце moov у файлі та його вміст. Самі кадри не читає, тож великий файл не займає памʼяті."""
    end = file.seek(0, 2)
    start = 0
    while start + 8 <= end:
        file.seek(start)
        head = file.read(16)
        size, kind = struct.unpack_from('>I4s', head)
        if size == 1 and len(head) == 16:
            size = struct.unpack_from('>Q', head, 8)[0]
        elif size == 0:
            size = end - start
        if size < 8 or start + size > end:
            return None
        if kind == b'moov':
            if size > MAX_MOOV_BYTES:
                return None
            file.seek(start)
            return start, file.read(size)
        start += size
    return None


def _number(data, body, offset, version_offset):
    """Місце й довжина тривалості: версія 1 зберігає її у 8 байтах, версія 0 — у 4."""
    return (body + version_offset, 8) if data[body] == 1 else (body + offset, 4)


def _add_total_duration(file, start, moov, boxes):
    """Пише повну тривалість у mehd. Файл не довшає: 16 байтів береться зі списку сумісних форматів у ftyp.

    Інакше зсунулися б усі кадри, а їхні місця записані у файлі.
    """
    file.seek(0)
    ftyp = file.read(start)
    # shortcut: у файлі з коротким ftyp тривалість у Firefox росте, поки він завантажується; переписати файл, якщо такі трапляться
    if ftyp[4:8] != b'ftyp' or len(ftyp) != struct.unpack_from('>I', ftyp)[0] or start < 32:
        return moov, start
    total = next((int.from_bytes(moov[place:place + length]) for kind, body, _ in boxes if kind == b'mvhd'
                  for place, length in [_number(moov, body, 16, 24)]), 0)
    if not 0 < total < 2 ** 32:
        return moov, start
    mvex = next(body for kind, body, _ in boxes if kind == b'mvex')
    mvex_size, moov_size = struct.unpack_from('>I', moov, mvex - 8)[0], struct.unpack_from('>I', moov)[0]
    if mvex_size < 8 or moov_size < 8:
        return moov, start
    moov = moov[:mvex] + struct.pack('>I4sII', 16, b'mehd', 0, total) + moov[mvex:]
    moov = bytearray(moov)
    struct.pack_into('>I', moov, mvex - 8, mvex_size + 16)
    struct.pack_into('>I', moov, 0, moov_size + 16)
    return struct.pack('>I', start - 16) + ftyp[4:-16] + moov, 0


def fix_recorded_mp4(file):
    """Робить відео, записане в Chrome, придатним для перемотування у Firefox.

    У фрагментованому MP4 тривалість доріжки (mdhd) має бути 0, а повна стоїть у mehd. Chrome робить навпаки,
    тож Firefox показує тривалість лише прочитаної частини й після паузи починає відео спочатку.
    """
    found = _read_moov(file)
    if not found:
        return False
    start, moov = found
    boxes = list(_boxes(moov, 0, len(moov)))
    kinds = {kind for kind, _, _ in boxes}
    if b'mvex' not in kinds:
        return False
    fixed = bytearray(moov)
    for kind, body, end in boxes:
        if kind == b'mdhd' and body < end:
            place, length = _number(moov, body, 16, 24)
            if place + length <= end:
                fixed[place:place + length] = bytes(length)
    if b'mehd' not in kinds:
        fixed, start = _add_total_duration(file, start, fixed, boxes)
    file.seek(start)
    if file.read(len(fixed)) == fixed:
        return False
    file.seek(start)
    file.write(fixed)
    return True

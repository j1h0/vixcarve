#!/usr/bin/env python3
"""vixcarve: read residue of SQL Server 2025 vector indexes (DiskANN) and base tables from file copies (mdf, ldf) only.

No server connection. Python standard library only. Files are opened read-only.

    python3 vixcarve.py mdf <data file copy> -o <result.json>
    python3 vixcarve.py ldf <log file copy>  -o <result.json>

mdf: for each page (8,192 bytes), read the header and the PFS allocation status, and find two kinds of rows.
  - edge row (internal table of the vector index): 30 00 08 00 | src_id(int) | 3 columns | 1-2 variable columns (sequence of 4-byte ids)
  - base table row: 30 00 08 00 | id(int) | 3 columns | 2 variable columns (title, vector value). Vector value: a9 01 | dimensions(2) | 0 0 0 0 | float32 x dimensions
  Each row is tagged with its location (page, offset) and class:
    live     : row referenced by a slot on an allocated data page
    ghost    : row referenced by a slot but marked as a ghost record
    old-slot : row referenced by a slot on a deallocated page (the old page remains intact)
    free     : row found at a location no slot references (inter-row free space or page tail)
Optional first byte restoration (v0.3, on by default, --no-restore-first-byte to disable): see README.
ldf: walk the log blocks, restore the first byte of each 512-byte sector to its original value, then find edge row records and transaction begin/end records.
"""
import argparse, collections, datetime, json, mmap, struct, sys

PG = 8192
PFS_SPAN = 8088
MAXNB = 512          # upper bound on neighbors per row (observed: 48)
SIGS = (b'\x30\x00\x08\x00', b'\x3c\x00\x08\x00')
VERSION = '0.3.0'
FIRST_ROW_OFF = 96   # page offset of the first row (right after the 96-byte page header)


# ---------- mdf ----------
def parse_row(b, k, lim):
    """Read one row at b[k:]. Edge row: ('edge', id, length, (lists...)); base table row: ('vec', id, length, (title end, vector start, dimensions)); otherwise None."""
    if k + 17 > lim or b[k + 8:k + 10] != b'\x03\x00':
        return None
    rid = struct.unpack_from('<i', b, k + 4)[0]
    nvar = struct.unpack_from('<H', b, k + 11)[0]
    if rid <= 0 or not 1 <= nvar <= 2:
        return None
    st = 13 + 2 * nvar
    if k + st > lim:
        return None
    ends = [struct.unpack_from('<H', b, k + 13 + 2 * j)[0] & 0x7fff for j in range(nvar)]
    if ends != sorted(ends) or ends[0] < st or k + ends[-1] > lim:
        return None
    if nvar == 2 and ends[1] - ends[0] >= 12 and b[k + ends[0]:k + ends[0] + 2] == b'\xa9\x01':
        dims = struct.unpack_from('<H', b, k + ends[0] + 2)[0]
        if ends[1] - ends[0] == 8 + 4 * dims and b[k + ends[0] + 4:k + ends[0] + 8] == b'\x00\x00\x00\x00':
            return 'vec', rid, ends[1], (ends[0], ends[0] + 8, dims)
        return None
    cols = []
    for e in ends:
        if (e - st) % 4 or (e - st) // 4 > MAXNB:
            return None
        cols.append(struct.unpack_from('<%di' % ((e - st) // 4), b, k + st))
        st = e
    flat = [v for c in cols for v in c]
    if not flat or min(flat) <= 0 or rid in cols[0] or len(set(cols[0])) != len(cols[0]):
        return None
    return 'edge', rid, ends[-1], tuple(cols)


def lsn_of(b, o):
    v, blk, s = struct.unpack_from('<IIH', b, o)
    return '%08x:%08x:%04x' % (v, blk, s)


def first_byte_candidate(b):
    """Page shape of the one-byte change observed in the paper (post hoc): page type 20, slot count 0, and offset 96 holds 0x00
    where the rest of an edge row header (00 08 00) follows. Whether the page object is an edge page is checked by the caller."""
    return b[1] == 20 and struct.unpack_from('<H', b, 22)[0] == 0 and b[FIRST_ROW_OFF] == 0 and b[FIRST_ROW_OFF + 1:FIRST_ROW_OFF + 4] == SIGS[0][1:]


def restore_first_byte(b):
    """Return (row, rec fields) for the edge row at offset 96 if setting the byte to 0x30 yields a complete edge row, else None. Memory only."""
    r = parse_row(b[:FIRST_ROW_OFF] + b'\x30' + b[FIRST_ROW_OFF + 1:], FIRST_ROW_OFF, PG)
    return r if r and r[0] == 'edge' else None


def scan_mdf(path, restore=True):
    fh = open(path, 'rb')
    mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    npg = mm.size() // PG
    rows, pages, cands = [], {}, []
    for pg in range(npg):
        b = mm[pg * PG:(pg + 1) * PG]
        if restore and first_byte_candidate(b):
            cands.append(pg)
        if not any(b.find(s) >= 0 for s in SIGS):
            continue
        pfs_pg = 1 if pg < PFS_SPAN else (pg // PFS_SPAN) * PFS_SPAN
        alloc = bool(mm[pfs_pg * PG + 100 + pg % PFS_SPAN] & 0x40) if pfs_pg < npg else None
        ptype, nslot, objid = b[1], struct.unpack_from('<H', b, 22)[0], struct.unpack_from('<I', b, 24)[0]
        slots = set()
        if ptype == 1 and nslot <= 1000:
            slots = {struct.unpack_from('<H', b, PG - 2 * (i + 1))[0] for i in range(nslot)}
        found = False
        for sig in SIGS:
            k = b.find(sig, 96)
            while k >= 0:
                r = parse_row(b, k, PG)
                if r:
                    kind, rid, ln, extra = r
                    inslot = k in slots
                    if b[k] == 0x3c:
                        cls = 'ghost' if inslot and alloc else 'free' if not inslot else 'old-slot'
                    else:
                        cls = ('live' if alloc else 'old-slot') if inslot else 'free'
                    rec = {'kind': kind, 'id': rid, 'page': pg, 'off': k, 'len': ln, 'cls': cls}
                    if kind == 'edge':
                        rec['cols'] = [list(c) for c in extra]
                    else:
                        rec['title'] = b[k + 17:k + extra[0]].decode('latin-1')
                        rec['vec_file_off'] = pg * PG + k + extra[1]
                        rec['dims'] = extra[2]
                    rows.append(rec)
                    found = True
                k = b.find(sig, k + 1)
        if found:
            pages[pg] = {'type': ptype, 'objid': objid, 'index_id': struct.unpack_from('<H', b, 6)[0], 'allocated': alloc,
                         'slots': nslot, 'lsn': lsn_of(b, 32)}
    # first byte restoration (v0.3): only on pages of the observed shape whose object number is that of a page holding an edge row
    # found by the signature search; the restored row must parse as a complete edge row. The file copy is never modified.
    edge_objs = {(pages[r['page']]['objid'], pages[r['page']]['index_id']) for r in rows if r['kind'] == 'edge' and r['cls'] == 'live'}
    for pg in cands:
        b = mm[pg * PG:(pg + 1) * PG]
        if (struct.unpack_from('<I', b, 24)[0], struct.unpack_from('<H', b, 6)[0]) not in edge_objs:
            continue
        r = restore_first_byte(b)
        if not r:
            continue
        pfs_pg = 1 if pg < PFS_SPAN else (pg // PFS_SPAN) * PFS_SPAN
        alloc = bool(mm[pfs_pg * PG + 100 + pg % PFS_SPAN] & 0x40) if pfs_pg < npg else None
        rows.append({'kind': 'edge', 'id': r[1], 'page': pg, 'off': FIRST_ROW_OFF, 'len': r[2], 'cls': 'free',
                     'cols': [list(c) for c in r[3]], 'restored_first_byte': True})
        if pg not in pages:
            pages[pg] = {'type': b[1], 'objid': struct.unpack_from('<I', b, 24)[0], 'index_id': struct.unpack_from('<H', b, 6)[0],
                         'allocated': alloc, 'slots': 0, 'lsn': lsn_of(b, 32)}
    return npg, rows, pages


def summarize_mdf(rows):
    """Identify deleted ids using only information inside the file. No ground truth is used."""
    live_base = {r['id'] for r in rows if r['kind'] == 'vec' and r['cls'] == 'live'}
    live_edge = {r['id'] for r in rows if r['kind'] == 'edge' and r['cls'] == 'live'}
    # v0.2 (post hoc, 2026-11-13; not validated on new data): every neighbor must be a node. A row containing an id larger than
    # the largest node id seen in the file is treated as partially overwritten: flagged and excluded from the decision
    bound = max([r['id'] for r in rows if r['kind'] == 'vec' or (r['kind'] == 'edge' and r['cls'] != 'free')], default=0)
    for r in rows:
        if r['kind'] == 'edge' and (r['id'] > bound or any(v > bound for c in r['cols'] for v in c)):
            r['suspect'] = True
    resid = [r for r in rows if r['kind'] == 'edge' and r['cls'] in ('old-slot', 'free') and not r.get('suspect')]
    src = {r['id'] for r in resid}
    mention = {v for r in resid for c in r['cols'] for v in c}
    resid_vec = {r['id'] for r in rows if r['kind'] == 'vec' and r['cls'] != 'live'}
    return {
        'live_base_rows': len(live_base), 'live_edge_rows': len(live_edge),
        'restored_first_byte_rows': sum(1 for r in rows if r.get('restored_first_byte')), 'node_id_bound': bound, 'suspect_edge_rows': sum(1 for r in rows if r.get('suspect')),
        'residual_edge_rows': len(resid), 'residual_edge_src_ids': len(src),
        'deleted_by_src': sorted(src - live_base),            # method 1: src_id of residual edge rows, absent from the base table
        'deleted_by_mention': sorted((src | mention) - live_base),  # method 2: src_id or neighbor in residual edge rows, absent from the base table
        'deleted_by_vector': sorted(resid_vec - live_base),   # method 3: residual vector value, absent from the base table
    }


# ---------- ldf ----------
def restore_log(raw):
    """Walk the log blocks and restore the first byte of each 512-byte sector from the original values stored at the end of the block."""
    b = bytearray(raw)
    o, blocks = PG, []
    n = len(raw)
    while o + 512 <= n:
        f = raw[o]
        if f & 0x10 and (f & 0xc0) in (0x40, 0x80) and not f & 0x27:
            size = struct.unpack_from('<H', raw, o + 6)[0]
            par = f & 0xc0
            if size and size % 512 == 0 and size <= 61440 and o + size <= n:
                ns = size // 512
                if all((raw[o + 512 * i] & 0xd0) == par for i in range(1, ns)) and (ns == 1 or raw[o + 512 * (ns - 1)] & 0x08):
                    for i in range(1, ns):
                        b[o + 512 * i] = raw[o + size - 1 - i]
                    blocks.append((o, size, struct.unpack_from('<H', raw, o + 2)[0], struct.unpack_from('<I', raw, o + 12)[0]))
                    o += size
                    continue
        o += 512
    return bytes(b), blocks


def log_time(b, o):
    ticks, days = struct.unpack_from('<II', b, o)
    if not 30000 < days < 80000:
        return None
    return (datetime.datetime(1900, 1, 1) + datetime.timedelta(days=days, seconds=ticks / 300)).isoformat(sep=' ', timespec='milliseconds')


def elements(r, fl):
    n = struct.unpack_from('<H', r, fl)[0]
    if n > 64 or fl + 2 + 2 * n > len(r):
        return None
    lens = struct.unpack_from('<%dH' % n, r, fl + 2)
    o, out = fl + 2 + 2 * n, []
    for ln in lens:
        o = (o + 3) & ~3
        if o + ln > len(r):
            return None
        out.append(r[o:o + ln])
        o += ln
    return out


def edge_lists(row):
    """Return the lists if the row bytes match the edge row layout to the end."""
    r = parse_row(row, 0, len(row))
    if r and r[0] == 'edge' and r[2] == len(row):
        return [list(c) for c in r[3]]
    return None


def scan_ldf(path):
    raw = open(path, 'rb').read()
    buf, blocks = restore_log(raw)
    xacts = collections.OrderedDict()
    state, info, deletes = {}, {}, []
    stat = collections.Counter()
    for bo, size, nrec, seq in sorted(blocks, key=lambda t: (t[3], t[0])):
        used = struct.unpack_from('<H', buf, bo + 4)[0]
        if used > size or used < 72 + 2 * nrec:
            stat['block_bad_header'] += 1
            continue
        offs = [struct.unpack_from('<H', buf, bo + used - 2 * (j + 1))[0] for j in range(nrec)]
        if any(not 72 <= x < used - 2 * nrec for x in offs) or offs != sorted(offs):
            stat['block_bad_slots'] += 1
            continue
        stat['blocks_read'] += 1
        blkno = struct.unpack_from('<I', buf, bo + 16)[0]
        for j, a in enumerate(offs):
            r = buf[bo + a:bo + (offs[j + 1] if j + 1 < nrec else used - 2 * nrec)]
            if len(r) < 24:
                continue
            fl, op, ctx = struct.unpack_from('<H', r, 2)[0], r[22], r[23]
            xid = '%04x:%08x' % (struct.unpack_from('<H', r, 20)[0], struct.unpack_from('<I', r, 16)[0])
            lsn = '%08x:%08x:%04x' % (seq, blkno, j + 1)
            stat['records'] += 1
            x = xacts.setdefault(xid, {'name': None, 'begin': None, 'end': None, 'first_lsn': lsn, 'ops': collections.Counter()})
            x['last_lsn'] = lsn
            if op == 128 and fl == 76 and len(r) >= 84:
                x['begin'] = log_time(r, 40)
                el = elements(r, fl)
                if el:
                    x['name'] = el[0].decode('utf-16-le', 'replace')
                continue
            if op == 129 and fl == 80:
                x['end'] = log_time(r, 24)
                continue
            if op not in (2, 3, 4, 6) or fl != 62 or len(r) < 66:
                continue
            obj = struct.unpack_from('<I', r, 32)[0]
            x['ops']['%d:%d:%d' % (op, ctx, obj)] += 1
            el = elements(r, fl)
            if not el:
                stat['record_bad_elements'] += 1
                continue
            if op in (2, 3):
                pr = parse_row(el[0], 0, len(el[0])) if el[0][:1] in (b'\x30', b'\x3c') and el[0][1:4] == b'\x00\x08\x00' else None
                if not pr:
                    continue
                if pr[0] == 'vec':
                    if op == 3:
                        deletes.append({'obj': obj, 'id': pr[1], 'lsn': lsn, 'xid': xid, 'page': struct.unpack_from('<I', r, 24)[0],
                                        'title': el[0][17:pr[3][0]].decode('latin-1'), 'dims': pr[3][2],
                                        'vec_hex': el[0][pr[3][1]:pr[2]].hex()})
                    continue
                if op == 2:
                    k = (obj, pr[1])
                    state[k] = bytes(el[0][:pr[2]])
                    info[k] = {'applied': 1, 'broken': 0, 'lsn': lsn, 'xid': xid}
                continue
            if len(el) < 3 or len(el[2]) != 8 or el[2][0] != 0x16 or el[2][5:8] != b'\x01\x00\x00':
                continue
            src = struct.unpack_from('<i', el[2], 1)[0]
            k = (obj, src)
            cur = state.get(k)
            inf = info.setdefault(k, {'applied': 0, 'broken': 0, 'lsn': lsn, 'xid': xid})
            new = None
            if op == 4:
                off = struct.unpack_from('<H', r, 56)[0]
                if cur is not None and cur[off:off + len(el[0])] == el[0]:
                    new = cur[:off] + el[1] + cur[off + len(el[0]):]
                elif off == 11:
                    cand = b'\x30\x00\x08\x00' + struct.pack('<i', src) + b'\x03\x00\x00' + el[1]
                    if edge_lists(cand) is not None:
                        new = cand
            elif op == 6 and cur is not None and len(el) >= 6 and len(el[0]) % 4 == 0:
                n = len(el[0]) // 4
                pairs = struct.unpack_from('<%dH' % (2 * n), el[0])
                if len(el) >= 4 + 2 * n:
                    out, pos, ok = [], 0, True
                    for c in range(n):
                        oo, old, nw = pairs[2 * c], el[4 + 2 * c], el[5 + 2 * c]
                        if oo < pos or cur[oo:oo + len(old)] != old:
                            ok = False
                            break
                        out.append(cur[pos:oo])
                        out.append(nw)
                        pos = oo + len(old)
                    if ok:
                        new = b''.join(out) + cur[pos:]
            if new is None:
                if cur is not None:
                    inf['broken'] += 1
                    state[k] = None
                else:
                    stat['edge_record_without_base'] += 1
                continue
            state[k] = new
            inf.update(applied=inf['applied'] + 1, lsn=lsn, xid=xid)
    edges = []
    for (obj, src), row in state.items():
        inf = info[(obj, src)]
        cols = edge_lists(row) if row is not None else None
        edges.append({'obj': obj, 'id': src, 'cols': cols, 'applied': inf['applied'], 'broken': inf['broken'], 'last_lsn': inf['lsn'], 'last_xid': inf['xid']})
    for x in xacts.values():
        x['ops'] = dict(x['ops'])
    return {'file_bytes': len(raw), 'blocks_found': len(blocks), 'stat': dict(stat), 'transactions': xacts, 'edge_rows': edges, 'deleted_base_rows': deletes}


def main():
    ap = argparse.ArgumentParser(description='Read SQL Server 2025 vector index residue from file copies only')
    ap.add_argument('kind', choices=('mdf', 'ldf'))
    ap.add_argument('file')
    ap.add_argument('-o', '--out', required=True)
    ap.add_argument('--no-restore-first-byte', action='store_true', help='mdf: skip the first byte restoration (v0.2 behavior)')
    ap.add_argument('--version', action='version', version='vixcarve ' + VERSION)
    a = ap.parse_args()
    if a.kind == 'mdf':
        npg, rows, pages = scan_mdf(a.file, restore=not a.no_restore_first_byte)
        res = {'tool': 'vixcarve ' + VERSION, 'config': {'restore_first_byte': not a.no_restore_first_byte}, 'file': a.file.split('/')[-1], 'pages_in_file': npg, 'summary': summarize_mdf(rows), 'pages': pages, 'rows': rows}
        s = res['summary']
        print('mdf', res['file'], '| pages', npg, '| live base', s['live_base_rows'], '| live edge', s['live_edge_rows'], '| restored first-byte rows', s['restored_first_byte_rows'], '| residual edge rows', s['residual_edge_rows'],
              '| deleted by src', len(s['deleted_by_src']), '| by mention', len(s['deleted_by_mention']), '| by vector', len(s['deleted_by_vector']))
    else:
        res = scan_ldf(a.file)
        res['file'] = a.file.split('/')[-1]
        e = res['edge_rows']
        print('ldf', res['file'], '| blocks', res['blocks_found'], res['stat'], '| transactions', len(res['transactions']),
              '| edge rows rebuilt', sum(1 for x in e if x['cols'] is not None), 'of', len(e), '| deleted base rows', len(res['deleted_base_rows']))
    json.dump(res, open(a.out, 'w'), ensure_ascii=False)


if __name__ == '__main__':
    main()

"""Unit tests for the first byte restoration (v0.3) on synthetic 8 KiB pages. Run: python3 -m unittest discover -s tests"""
import os, struct, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import vixcarve as v

OBJ = 262


def edge_row(rid, nb, nvar=1):
    st = 13 + 2 * nvar
    return b'\x30\x00\x08\x00' + struct.pack('<i', rid) + b'\x03\x00\x00' + struct.pack('<H', nvar) + struct.pack('<H', st + 4 * len(nb)) + struct.pack('<%di' % len(nb), *nb)


def page(ptype, objid, slots, body, off=96):
    b = bytearray(v.PG)
    b[1] = ptype
    struct.pack_into('<H', b, 22, len(slots))
    struct.pack_into('<I', b, 24, objid)
    b[off:off + len(body)] = body
    for i, s in enumerate(slots):
        struct.pack_into('<H', b, v.PG - 2 * (i + 1), s)
    return b


def build(pages):
    f = bytearray(v.PG * (3 + len(pages)))
    for i in range(3, 3 + len(pages)):  # PFS page 1 marks fixture pages 3.. allocated (0x40)
        f[v.PG + 100 + i] = 0x40
    for i, p in enumerate(pages):
        f[(3 + i) * v.PG:(4 + i) * v.PG] = p
    return f


def run(pages, restore=True):
    with tempfile.TemporaryDirectory() as d:
        fn = os.path.join(d, 't.mdf')
        data = bytes(build(pages))
        open(fn, 'wb').write(data)
        r = v.scan_mdf(fn, restore=restore)
        assert open(fn, 'rb').read() == data   # the file is not modified
        return r


LIVE = page(1, OBJ, [96], edge_row(1, [2, 3]))          # live edge page, gives the object number of edge pages
ROW = edge_row(50, [51, 52, 53])


def damaged(ptype=20, objid=OBJ, nslot=0, off=96, first=0x00, body=ROW):
    b = bytearray(body)
    b[0] = first
    p = page(ptype, objid, [], b'', off)
    p[off:off + len(b)] = b
    struct.pack_into('<H', p, 22, nslot)
    return p


def restored(rows):
    return [r for r in rows if r.get('restored_first_byte')]


class T(unittest.TestCase):
    def test_restored(self):
        _, rows, pages = run([LIVE, damaged()])
        r = restored(rows)
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]['id'], r[0]['off'], r[0]['cls'], r[0]['cols']), (50, 96, 'free', [[51, 52, 53]]))
        self.assertEqual(v.summarize_mdf(rows)['restored_first_byte_rows'], 1)

    def test_original_page_bytes_unchanged_in_file(self):
        run([LIVE, damaged()])   # run() asserts the file bytes are identical afterwards

    def test_other_offset_not_restored(self):
        _, rows, _ = run([LIVE, damaged(off=104)])
        self.assertEqual(restored(rows), [])

    def test_other_value_not_restored(self):
        for val in (0x01, 0x3c, 0xff):
            _, rows, _ = run([LIVE, damaged(first=val)])
            self.assertEqual(restored(rows), [])

    def test_other_page_type_slots_object_not_restored(self):
        for kw in ({'ptype': 1}, {'nslot': 1}, {'objid': OBJ + 1}):
            _, rows, _ = run([LIVE, damaged(**kw)])
            self.assertEqual(restored(rows), [], kw)

    def test_unparsable_row_not_restored(self):
        bad = bytearray(ROW)
        bad[8:10] = b'\x00\x00'                       # column count marker broken
        neg = bytearray(ROW); neg[4:8] = struct.pack('<i', -5)
        for body in (bytes(bad), bytes(neg)):
            _, rows, _ = run([LIVE, damaged(body=body)])
            self.assertEqual(restored(rows), [])

    def test_other_index_id_not_restored(self):
        p = damaged(); struct.pack_into('<H', p, 6, 2)
        _, rows, _ = run([LIVE, p])
        self.assertEqual(restored(rows), [])

    def test_no_edge_object_in_file_not_restored(self):
        _, rows, _ = run([damaged()])
        self.assertEqual(restored(rows), [])

    def test_off_equals_v02(self):
        pgs = [LIVE, damaged()]
        _, rows, pages = run(pgs, restore=False)
        self.assertEqual(restored(rows), [])
        self.assertEqual([r['id'] for r in rows], [1])   # only the row the signature search finds
        _, rows_on, _ = run(pgs, restore=True)
        self.assertEqual([r for r in rows_on if not r.get('restored_first_byte')], rows)
        self.assertEqual(v.summarize_mdf(rows)['restored_first_byte_rows'], 0)


if __name__ == '__main__':
    unittest.main()

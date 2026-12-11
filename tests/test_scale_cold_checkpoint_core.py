import gzip
import io
import tarfile
from pathlib import Path

import pytest
from scripts.diagnostics import scale_cold_checkpoint_core as c


def make_entries():
    return c.source_hashes((c.sha(b'hello')+'  ./data/file\n').encode(),
        c.inventory(b'd\t42\t755\t0\t0\t.\0d\t4\t755\t0\t0\t./data\0f\t5\t644\t0\t0\t./data/file\0'))


def make_archive(path, *, payload=b'hello', name='./data/file', extra=False, link=False, mode=0o644):
    with tarfile.open(path,'w:gz') as archive:
        for dirname in ('.','./data'):
            item=tarfile.TarInfo(dirname)
            item.type=tarfile.DIRTYPE
            item.mode=0o755
            archive.addfile(item)
        item=tarfile.TarInfo(name)
        item.mode=mode
        if link:
            item.type=tarfile.SYMTYPE
            item.linkname='/etc/passwd'
            archive.addfile(item)
        else:
            item.size=len(payload)
            archive.addfile(item,io.BytesIO(payload))
        if extra:
            archive.addfile(tarfile.TarInfo('unexpected'),io.BytesIO(b''))


def test_valid_archive(tmp_path):
    path=tmp_path/'backup.tar.gz'
    make_archive(path)
    assert c.verify_archive(path,make_entries())=={'files':1,'logical_bytes':5}


@pytest.mark.parametrize('bad',[{'payload':b'world'},{'payload':b'hell'},{'name':'../escape'},
                              {'extra':True},{'link':True},{'mode':0o600}])
def test_invalid_archive(tmp_path,bad):
    path=tmp_path/'backup.tar.gz'
    make_archive(path,**bad)
    with pytest.raises(RuntimeError):
        c.verify_archive(path,make_entries())


def test_corrupt_gzip_trailer(tmp_path):
    path=tmp_path/'backup.tar.gz'
    make_archive(path)
    data=bytearray(path.read_bytes()); data[-8]^=1; path.write_bytes(data)
    with pytest.raises((OSError, EOFError)):
        c.verify_archive(path,make_entries())


@pytest.mark.parametrize('raw',[b'd\t0\t755\t0\t0\t.\0l\t1\t644\t0\t0\t./link\0',b'd\t0\t755\t0\t0\t.\0f\t1\t644\t0\t0\t./../bad\0',
                                b'd\t0\t755\t0\t0\t.\0f\t1\t644\t0\t0\t./missing/child\0',b'd\t0\t755\t0\t0\t.\0f\t1\t644\t0\t0\t./a\0f\t1\t644\t0\t0\t./a\0'])
def test_reject_bad_inventory(raw):
    with pytest.raises(RuntimeError):
        c.inventory(raw)


def test_hash_inventory_must_be_complete():
    with pytest.raises(RuntimeError):
        c.source_hashes(b'',c.inventory(b'd\t0\t755\t0\t0\t.\0f\t1\t644\t0\t0\t./a\0'))


def test_disk_budget():
    c.check_write_budget(202*c.GIB,c.GIB)
    with pytest.raises(RuntimeError):
        c.check_write_budget(202*c.GIB,c.GIB+1)


def test_cas(tmp_path):
    digest=c.sha(b'abc'); path=tmp_path/digest[:2]/digest[2:4]/digest
    path.parent.mkdir(parents=True); path.write_bytes(b'abc')
    assert c.cas_inventory(tmp_path,{digest:3},hash_contents=True)=={'objects':1,'bytes':3,'verified_sha256':True}
    path.write_bytes(b'xyz')
    with pytest.raises(RuntimeError):
        c.cas_inventory(tmp_path,{digest:3},hash_contents=True)

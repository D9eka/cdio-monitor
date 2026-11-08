import hashlib

from monitor.storage import BlobStore


def test_same_content_stored_once(tmp_path):
    store = BlobStore(tmp_path / "blobs")
    sha1, path1 = store.put_bytes(b"lecture slides")
    src = tmp_path / "copy.pptx"
    src.write_bytes(b"lecture slides")
    sha2, path2 = store.put_file(src)

    assert sha1 == sha2 == hashlib.sha256(b"lecture slides").hexdigest()
    assert path1 == path2
    assert path1.relative_to(tmp_path / "blobs").parts[:2] == (sha1[:2], sha1[2:4])
    files = [p for p in (tmp_path / "blobs").rglob("*") if p.is_file()]
    assert files == [path1]
    with store.open(sha1) as f:
        assert f.read() == b"lecture slides"


def test_blobs_dir_can_live_elsewhere(tmp_path):
    from monitor.config import Settings

    assert Settings(_env_file=None, data_dir=tmp_path / "d").blobs_dir == tmp_path / "d" / "blobs"
    assert Settings(_env_file=None, data_dir=tmp_path / "d", BLOBS_DIR=tmp_path / "big").blobs_dir == tmp_path / "big"

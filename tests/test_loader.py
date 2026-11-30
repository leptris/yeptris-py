

def test_input_typing_all_paths():
    import io as _io
    import pytest
    from yeptris import load, _loader

    doc = "k: v\n"
    assert load(doc) == {"k": "v"}
    assert load(doc.encode()) == {"k": "v"}
    assert load(bytearray(doc.encode())) == {"k": "v"}
    assert load(_io.BytesIO(doc.encode())) == {"k": "v"}
    assert load(_io.StringIO(doc)) == {"k": "v"}
    with open(__file__, "rb") as f:
        head = f.read(64)
    with pytest.raises(TypeError):
        _loader._as_bytes(object())


def test_null_key_is_not_the_pending_key_sentinel():
    """#220: the walks' pending-key slot used `is None` as its "no key
    pending" sentinel, so a legitimate null KEY (`~: 1` — the shape
    CBOR's a1f601 lands in after serialization) dropped its pair. Both
    walks are pinned: the columns walk (safe_load) and the record walk
    (load_all direct)."""
    import yeptris.yaml as pyml
    from yeptris import _loader

    walks = (
        pyml.safe_load,                    # the columns walk (when available)
        lambda s: _loader.load_all(s)[0],  # the record walk, directly
    )
    for load in walks:
        assert load("~: 1") == {None: 1}
        assert load("{~: 1}") == {None: 1}
        assert load("~: 1\ns: x\n3: 3") == {None: 1, "s": "x", 3: 3}
        # a null VALUE is unchanged
        assert load("a: ~") == {"a": None}

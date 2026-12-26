from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _assert_size_precedes_hash(source: str) -> None:
    size_key = '"check_calculate_archive_file_size"'
    hash_key = '"check_calculate_archive_file_hash"'
    assert size_key in source
    assert hash_key in source
    assert source.index(size_key) < source.index(hash_key)


def test_profile_transfer_calculate_size_option_precedes_hash() -> None:
    source = (ROOT / "src/mo2_vortex_bridge/transfer_gui.py").read_text(encoding="utf-8")
    archive_block = source[source.index('if key == "archive":'):source.index('if key == "mod_rules" and group_frame is profile_group:')]
    _assert_size_precedes_hash(archive_block)


def test_collections_calculate_size_option_precedes_hash() -> None:
    source = (ROOT / "src/mo2_vortex_bridge/collection_gui.py").read_text(encoding="utf-8")
    archive_block = source[source.index('if key == "archive":'):source.index('if key == "fomod":', source.index('if key == "archive":'))]
    _assert_size_precedes_hash(archive_block)

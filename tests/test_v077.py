"""0.7.7 - File Geodatabase (.gdb): on disk and zipped, layer by layer."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

import mot_fix
import mot_metadata
from motmeta import gdb as G
from motmeta.build import _field_entry, build_metadata
from motmeta.scan import read_column_counts, scan_folder, sole_layer
from motmeta.validate import validate

np = pytest.importorskip("numpy")
pyogrio = pytest.importorskip("pyogrio")
from pyogrio import raw  # noqa: E402


def _line(x: float) -> bytes:
    import struct
    return struct.pack("<BII4d", 1, 2, 2, x, 630000.0, x + 10, 630010.0)


def _layer(path: Path, name: str, n: int = 30, gis: bool = True, append: bool = False) -> None:
    fields = ["street_id", "walk_type", "width_of_the_sidewalk", "surveyed"]
    data = [np.arange(1, n + 1, dtype="int32"), np.array([i % 3 for i in range(n)], dtype="int16"),
            np.array([1.5 + i for i in range(n)]),
            np.array(["2025-12-31T10:00:00"] + ["2026-01-02T08:30:00"] * (n - 1), dtype="datetime64[ms]")]
    kw = dict(driver="OpenFileGDB", layer=name, append=append)
    if gis:
        geom = np.array([_line(200000.0 + i) for i in range(n)], dtype=object)
        raw.write(path, geom, data, fields, geometry_type="LineString", crs="EPSG:2039", **kw)
    else:
        raw.write(path, None, data, fields, geometry_type=None, crs=None, **kw)


@pytest.fixture()
def two_layers(tmp_path: Path) -> Path:
    d = tmp_path / "pkg"
    d.mkdir()
    _layer(d / "walks.gdb", "City_A")
    _layer(d / "walks.gdb", "Totals", n=6, gis=False, append=True)
    return d


def _zip_gdb(src: Path, out: Path, prefix: str) -> None:
    with zipfile.ZipFile(out, "w") as z:
        for f in src.iterdir():
            z.write(f, prefix + f.name)


def _codes(fx, sev=None):
    return [f["code"] for f in fx if sev in (None, f["severity"])]


def test_gdb_is_one_dataset_not_a_folder_of_files(two_layers):
    (two_layers / "walks.gdb" / "PC.123.sr.lock").write_text("x")
    s = scan_folder(two_layers)
    assert [e["name"] for e in s["files"]] == ["walks.gdb"]
    e = s["files"][0]
    assert (e["format"], e["role"], list(e["inner"])) == ("GDB", "data", ["City_A", "Totals"])
    assert e["size_bytes"] == sum(f.stat().st_size for f in (two_layers / "walks.gdb").iterdir() if f.suffix != ".lock")


def test_layer_schema_types_crs_and_dates(two_layers):
    a = scan_folder(two_layers)["files"][0]["inner"]["City_A"]
    assert (a["kind"], a["geometry_type"], a["n_rows"], a["crs"]["mot_value"]) == ("gis", "Polyline", 30, "EPSG:2039")
    assert a["bbox"] == [200000.0, 630000.0, 200039.0, 630010.0]
    f = {c["name"]: c for c in a["fields"]}
    assert [f[k]["inferred_type"] for k in ("street_id", "walk_type", "width_of_the_sidewalk", "surveyed")] \
        == ["Integer", "Integer", "Real", "DateTime"]
    assert f["walk_type"]["distinct_values"] == ["0", "1", "2"]
    # chronological, not alphabetical: as text "02/01/2026" sorts before "31/12/2025"
    assert (f["surveyed"]["min_value"], f["surveyed"]["max_value"]) == ("31/12/2025 10:00:00", "02/01/2026 08:30:00")


def test_table_in_gdb_is_not_asked_for_gis_keys(two_layers, spec):
    meta, scan = build_metadata(two_layers, spec, {"dataset_kind": "gis"})
    names = [f["File name"] for f in meta["Files"]]
    assert names == ["walks.gdb", "walks.gdb/City_A", "walks.gdb/Totals"]
    assert meta["Files list"] == names
    assert "Geographic type" in meta["Files"][1] and "Geographic type" not in meta["Files"][2]
    fx, _ = validate(meta, spec, two_layers, scan, deep={"all"})
    assert {f["code"] for f in fx if f["severity"] == "error"} == {"todo"}
    assert "dbf_name_length" not in _codes(fx)


def test_missing_and_extra_fields_are_reported(two_layers, spec):
    meta, scan = build_metadata(two_layers, spec, {"dataset_kind": "gis"})
    ff = meta["Files"][1]["File fields"]
    ff[:] = [f for f in ff if f["Name"] != "walk_type"]
    ff.append({"Name": "ghost", "Type": "Text", "Description": "x"})
    ff.append({"Name": "OBJECTID", "Type": "Integer", "Description": "row number"})
    fx, _ = validate(meta, spec, two_layers, scan)
    bad = {f["code"]: f["where"] for f in fx if f["code"].startswith("field_in_")}
    assert bad == {"field_in_file_not_meta": "walks.gdb/City_A.walk_type", "field_in_meta_not_file": "walks.gdb/City_A.ghost"}


def test_single_layer_gdb_is_the_layer(tmp_path, spec):
    _layer(tmp_path / "one.gdb", "Only")
    meta, scan = build_metadata(tmp_path, spec, {"dataset_kind": "gis"})
    assert [f["File name"] for f in meta["Files"]] == ["one.gdb"]
    assert meta["Files"][0]["Geographic type"] == "Polyline" and len(meta["Files"][0]["File fields"]) == 4
    assert read_column_counts(tmp_path, "one.gdb", "walk_type") == {"0": 10, "1": 10, "2": 10}
    fx, _ = validate(meta, spec, tmp_path, scan)
    assert not {"field_in_file_not_meta", "no_fields", "file_not_found"} & set(_codes(fx))


@pytest.mark.parametrize("prefix,label", [("walks.gdb/", "walks.gdb"), ("deliv/walks.gdb/", "deliv/walks.gdb"), ("", "w.gdb")])
def test_zipped_gdb(two_layers, tmp_path, spec, prefix, label):
    d = tmp_path / "z"
    d.mkdir()
    _zip_gdb(two_layers / "walks.gdb", d / "w.gdb.zip", prefix)
    meta, scan = build_metadata(d, spec, {"dataset_kind": "gis"})
    assert [f["File name"] for f in meta["Files"]] == ["w.gdb.zip", f"w.gdb.zip/{label}/City_A", f"w.gdb.zip/{label}/Totals"]
    assert meta["Files"][0]["File format"] == "GDB (ZIP)"
    assert read_column_counts(d, f"w.gdb.zip/{label}/Totals", "walk_type") == {"0": 2, "1": 2, "2": 2}
    fx, _ = validate(meta, spec, d, scan, deep={"all"})
    assert {f["code"] for f in fx if f["severity"] == "error"} == {"todo"}


def test_gdb_in_nested_zip(two_layers, tmp_path):
    d = tmp_path / "n"
    d.mkdir()
    _zip_gdb(two_layers / "walks.gdb", tmp_path / "in.zip", "walks.gdb/")
    with zipfile.ZipFile(d / "out.zip", "w") as z:
        z.write(tmp_path / "in.zip", "in.zip")
    assert "in.zip/walks.gdb/City_A" in scan_folder(d)["files"][0]["inner"]
    assert sum(read_column_counts(d, "out.zip/in.zip/walks.gdb/City_A", "walk_type").values()) == 30


def test_gdb_in_subfolder_joins(tmp_path):
    (tmp_path / "gis").mkdir()
    _layer(tmp_path / "gis" / "a.gdb", "L")
    assert sum(read_column_counts(tmp_path, "gis/a.gdb/L", "street_id").values()) == 30
    assert read_column_counts(tmp_path, "gis/a.gdb/L", "nope") is None


def test_folder_that_only_has_the_suffix_is_walked(tmp_path):
    (tmp_path / "x.gdb").mkdir()
    (tmp_path / "x.gdb" / "t.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    assert [e["name"] for e in scan_folder(tmp_path)["files"]] == ["x.gdb/t.csv"]


def test_missing_reader_names_the_cause(two_layers, spec, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "pyogrio", None)
    meta, scan = build_metadata(two_layers, spec, {"dataset_kind": "gis"})
    fx, _ = validate(meta, spec, two_layers, scan)
    hit = [f for f in fx if f["code"] == "layer_unread"]
    assert len(hit) == 1 and "pyogrio" in hit[0]["fix"] and "pyshp" not in hit[0]["fix"]


def test_broken_gdb_does_not_stop_the_scan(tmp_path):
    (tmp_path / "bad.gdb").mkdir()
    (tmp_path / "bad.gdb" / "a00000001.gdbtable").write_bytes(b"garbage")
    (tmp_path / "t.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    s = {e["name"]: e for e in scan_folder(tmp_path)["files"]}
    assert s["bad.gdb"]["error"] and s["t.csv"]["n_rows"] == 1


def test_domains_and_aliases_are_read_from_the_catalogue(monkeypatch):
    dom = ("<GPCodedValueDomain2><DomainName>Mark</DomainName><CodedValues><CodedValue><Name>מסומן</Name><Code>1</Code>"
           "</CodedValue></CodedValues></GPCodedValueDomain2>")
    lay = ("<DEFeatureClassInfo><AliasName>L</AliasName><GPFieldInfoExs><GPFieldInfoEx><Name>MARKING</Name>"
           "<AliasName>סימון</AliasName><DomainName>Mark</DomainName><FieldType>esriFieldTypeSmallInteger</FieldType>"
           "</GPFieldInfoEx></GPFieldInfoExs></DEFeatureClassInfo>")
    monkeypatch.setattr(raw, "read", lambda *a, **k: ({"fields": ["Name", "Definition"]}, None, None,
                                                      [["Mark", "L", "bad"], [dom, lay, "<x"]]))
    layers, domains = G.read_definitions(Path("x.gdb"))
    assert domains == {"Mark": [{"value": "1", "label": "מסומן"}]}
    assert layers["L"]["fields"]["MARKING"]["alias"] == "סימון"


def test_domain_fills_values_and_an_answer_wins():
    col = {"name": "MARKING", "inferred_type": "Integer", "alias": "סימון", "domain": "Mark",
           "domain_values": [{"value": "1", "label": "מסומן"}], "candidate_values": ["1", "2"]}
    fe = _field_entry(col, {}, None)
    assert fe["Description"] == "סימון" and fe["Values"] == [{"value": "1", "label": "מסומן", "comment": ""}]
    assert fe["_from_alias"] and fe["_from_domain"]
    mine = _field_entry(col, {"Description": "שלי", "Values": []}, None)      # [] = do not publish the list
    assert mine["Description"] == "שלי" and "Values" not in mine and "_from_alias" not in mine


def test_package_carries_the_whole_gdb(two_layers, spec):
    meta, _ = build_metadata(two_layers, spec, {"dataset_kind": "gis", "dataset_name": "walks"})
    (two_layers / "walks-metadata.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    (two_layers / "walks.gdb" / "PC.lock").write_text("x")
    assert mot_metadata.main(["package", str(two_layers)]) == 0
    with zipfile.ZipFile(two_layers / "walks.zip") as z:
        names = z.namelist()
    want = {f"walks.gdb/{f.name}" for f in (two_layers / "walks.gdb").iterdir() if f.suffix != ".lock"}
    assert want <= set(names) and len(names) == len(set(names)) == len(want) + 1


def test_mot_fix_never_touches_gdb_internals(two_layers):
    (two_layers / "walks.gdb" / "a b.csv").write_bytes("שם,b\n1,2\n".encode("cp1255"))
    before = {f.name: f.read_bytes() for f in (two_layers / "walks.gdb").iterdir()}
    mot_fix.main([str(two_layers), "--apply"])
    assert {f.name: f.read_bytes() for f in (two_layers / "walks.gdb").iterdir()} == before


def test_sole_layer_keeps_the_shapefile_rule():
    shp = {"kind": "gis"}
    assert sole_layer({"format": "ZIP", "inner": {"a.shp": shp}}) is shp
    assert sole_layer({"format": "ZIP", "inner": {"a.csv": {}}}) is None
    assert sole_layer({"format": "ZIP", "inner": {"a.shp": shp, "b.shp": shp}}) is None

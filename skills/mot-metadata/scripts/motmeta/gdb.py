"""Esri File Geodatabase (`x.gdb`) reader.

A `.gdb` is a FOLDER of internal files (`a00000001.gdbtable`, ...), not a file, and it holds any
number of layers and tables. The kit treats the folder as one container - the way it treats a ZIP -
and every layer or table in it as a documented member, named `x.gdb/LayerName`. A geodatabase may
also arrive inside a ZIP (`x.gdb.zip`, how ArcGIS and Survey123 ship it).

Read with `pyogrio` (its wheel carries GDAL; installed by `setup`). Nothing here writes to the
geodatabase. As everywhere in the scanner: it describes what is there, it never judges it.
"""
from __future__ import annotations

import os
import re
import tempfile
import zipfile
from collections import Counter
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Optional
from xml.etree import ElementTree

NOT_INSTALLED = "pyogrio not installed - run setup to read File Geodatabase (.gdb) layers"
GDB_BATCH = 50_000
#: Rows profiled per layer (the row count itself is always exact). Override with MOTMETA_GDB_MAX_ROWS.
GDB_MAX_ROWS = int(os.environ.get("MOTMETA_GDB_MAX_ROWS", "2000000"))
#: A zipped geodatabase larger than this (uncompressed) is listed, not extracted. MOTMETA_GDB_MAX_MB.
GDB_MAX_MB = int(os.environ.get("MOTMETA_GDB_MAX_MB", "4000"))

_GEOM = {"POINT": "Point", "MULTIPOINT": "Point", "LINESTRING": "Polyline", "MULTILINESTRING": "Polyline",
         "CURVE": "Polyline", "COMPOUNDCURVE": "Polyline", "MULTICURVE": "Polyline", "CIRCULARSTRING": "Polyline",
         "POLYGON": "Polygon", "MULTIPOLYGON": "Polygon", "CURVEPOLYGON": "Polygon", "MULTISURFACE": "Polygon"}
_OGR_TYPES = {"OFTInteger": "Integer", "OFTInteger64": "Integer", "OFTReal": "Real", "OFTString": "Text",
              "OFTDate": "Date", "OFTTime": "Time", "OFTDateTime": "DateTime"}
_ESRI_TYPES = {"esriFieldTypeTimeOnly": "Time", "esriFieldTypeDateOnly": "Date", "esriFieldTypeDate": "DateTime",
               "esriFieldTypeTimestampOffset": "DateTime", "esriFieldTypeBigInteger": "Integer"}


# --------------------------------------------------------------------------- recognising one
def is_gdb_dir(p: Path) -> bool:
    """A folder named *.gdb that really holds a geodatabase. An ordinary folder that happens to
    carry the suffix is walked like any other."""
    return p.name.lower().endswith(".gdb") and p.is_dir() and any(p.glob("a0000*.gdbtable"))


def gdb_files(p: Path) -> list[Path]:
    """The geodatabase's own files. `.lock` files belong to an open ArcGIS session, not to the data."""
    return sorted(f for f in p.rglob("*") if f.is_file() and f.suffix.lower() != ".lock")


def gdbs_in_zip(names: list[str], zip_name: str) -> dict[str, list[str]]:
    """{geodatabase name: its members}. A zip whose ROOT is the geodatabase takes the zip's name."""
    out: dict[str, list[str]] = {}
    for n in names:
        if not re.search(r"(^|/)a0000[0-9a-f]*\.gdbtable$", n, re.I):
            continue
        parent = n.rpartition("/")[0]
        if parent and not parent.lower().endswith(".gdb"):
            continue
        if not parent:
            stem = re.sub(r"\.zip$", "", zip_name, flags=re.I)
            label = stem if stem.lower().endswith(".gdb") else stem + ".gdb"
        else:
            label = parent
        if label not in out:
            out[label] = [m for m in names if m.rpartition("/")[0] == parent and not m.lower().endswith(".lock")]
    return out


@contextmanager
def extracted(zf: zipfile.ZipFile, members: list[str]) -> Iterator[Path]:
    """The geodatabase of a zip as a temporary folder. Only the members' own file names are used,
    so nothing in the archive can choose where it is written."""
    with tempfile.TemporaryDirectory(prefix="motgdb_", ignore_cleanup_errors=True) as td:
        g = Path(td) / "data.gdb"
        g.mkdir()
        for m in members:
            with zf.open(m) as src, open(g / PurePosixPath(m.replace("\\", "/")).name, "wb") as dst:
                while chunk := src.read(1 << 20):
                    dst.write(chunk)
        yield g


# --------------------------------------------------------------------------- cells
def _float_text(v: float, single: bool = False) -> str:
    if v != v:
        return ""
    if abs(v) < 1e15 and v == int(v):
        return str(int(v))              # 3.0 in a Double column is the code 3 of its domain
    return f"{v:.7g}" if single else repr(v)


def _column_text(arr: Any) -> list[str]:
    """One numpy column as the strings the profiler reads; every kind of missing value is ''."""
    from .scan import _cell_text
    k = arr.dtype.kind
    if k == "f":
        single = arr.dtype.itemsize <= 4
        return [_float_text(v, single) for v in arr.tolist()]
    if k == "M":
        import numpy as np
        if np.datetime_data(arr.dtype)[0] != "D":
            arr = arr.astype("datetime64[us]")
        return [_cell_text(v) for v in arr.tolist()]
    return [_cell_text(v) for v in arr.tolist()]


# --------------------------------------------------------------------------- the schema's own documentation
def _txt(el: Any, tag: str) -> str:
    return (el.findtext(tag) or "").strip()


def read_definitions(gdb: Path) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    """What the geodatabase says about itself: per layer its alias, field aliases, field domains and
    types, and the coded-value domains (code -> label). Empty when the catalogue cannot be read -
    the layers are still scanned."""
    from pyogrio import raw
    layers: dict[str, dict] = {}
    domains: dict[str, list[dict]] = {}
    try:
        _m, _f, _g, data = raw.read(gdb, layer="GDB_Items", columns=["Name", "Definition"], read_geometry=False)
    except Exception:
        return layers, domains
    cols = dict(zip(list(_m["fields"]), data))
    for name, xml in zip(cols.get("Name", []), cols.get("Definition", [])):
        if not xml:
            continue
        try:
            root = ElementTree.fromstring(xml)
        except ElementTree.ParseError:
            continue
        coded = root.find("CodedValues")
        if coded is not None:
            domains[_txt(root, "DomainName") or str(name)] = [
                {"value": _txt(cv, "Code"), "label": _txt(cv, "Name")} for cv in coded.findall("CodedValue")]
            continue
        infos = root.find("GPFieldInfoExs")
        if infos is None:
            continue
        fields = {}
        for fi in infos.findall("GPFieldInfoEx"):
            fields[_txt(fi, "Name")] = {"alias": _txt(fi, "AliasName"), "domain": _txt(fi, "DomainName"),
                                        "esri_type": _txt(fi, "FieldType")}
        layers[str(name)] = {"alias": _txt(root, "AliasName"), "fields": fields}
    return layers, domains


def _same_words(a: str, b: str) -> bool:
    f = lambda x: re.sub(r"[\W_]+", "", x).casefold()
    return f(a) == f(b)


# --------------------------------------------------------------------------- scanning
def _crs(crs: Optional[str], bbox: Optional[list]) -> dict:
    from .scan import _crs_from_bbox, _crs_from_prj
    if not crs:
        guess = _crs_from_bbox(bbox)
        return {"mot_value": guess, "missing_prj": True, "inferred_from_bbox": bool(guess)}
    m = re.fullmatch(r"EPSG:(\d+)", crs.strip(), re.I)
    if not m:
        return _crs_from_prj(crs)
    epsg = int(m.group(1))
    return {"epsg": epsg, "mot_value": {2039: "EPSG:2039", 4326: "WGS_1984"}.get(epsg)}


def _scan_layer(gdb: Path, name: str, geom: Optional[str], definition: dict, domains: dict) -> dict:
    import pyogrio
    from pyogrio import raw
    from .scan import TableProfiler
    info: dict[str, Any] = {"kind": "gis" if geom else "table", "format": "GDB", "layer": name, "fields": []}
    meta = pyogrio.read_info(gdb, layer=name, force_feature_count=True, force_total_bounds=bool(geom))
    info["n_rows"] = int(meta["features"])
    if geom:
        base = re.sub(r"\s+(Z|M|ZM)$", "", re.sub(r"^(2\.5D|3D|Measured)\s+", "", geom, flags=re.I), flags=re.I)
        info["geometry_type"] = _GEOM.get(base.upper().replace(" ", ""))
        info["geometry_type_ogr"] = geom
        b = meta.get("total_bounds")
        if b is not None and all(v == v and abs(v) != float("inf") for v in b):
            info["bbox"] = [round(float(v), 6) for v in b]
        info["crs"] = _crs(meta.get("crs"), info.get("bbox"))
    header = [str(f) for f in meta["fields"]]
    tp = TableProfiler(header)
    ranges: dict[int, list] = {}            # first / last date per column, compared as dates - not as text
    skip = 0
    while header and skip < min(info["n_rows"], GDB_MAX_ROWS):
        m, _f, _g, data = raw.read(gdb, layer=name, columns=header, read_geometry=False,
                                   skip_features=skip, max_features=GDB_BATCH)
        pos = {str(f): i for i, f in enumerate(m["fields"])}
        arrays = [data[pos[h]] for h in header]
        n = len(arrays[0])
        if not n:
            break
        for i, a in enumerate(arrays):
            if a.dtype.kind == "M":
                ok = a[a == a]              # NaT != NaT
                if len(ok):
                    r = ranges.setdefault(i, [ok.min(), ok.max()])
                    r[0], r[1] = min(r[0], ok.min()), max(r[1], ok.max())
        for row in zip(*[_column_text(a) for a in arrays]):
            tp.feed(list(row))
        skip += n
    if skip < info["n_rows"]:
        info["profiled_rows"] = skip
    span = {}
    for i, r in ranges.items():
        import numpy as np
        span[i] = _column_text(np.array(r))
    fields = tp.result()
    defs = definition.get("fields") or {}
    for i, (c, ogr) in enumerate(zip(fields, meta["ogr_types"])):
        t = _OGR_TYPES.get(str(ogr))
        c["gdb_type"] = (defs.get(c["name"]) or {}).get("esri_type") or str(ogr)
        if t:
            c["inferred_type"] = t
            if t not in ("Date", "DateTime", "Time"):
                c["format_hint"] = None
                c.pop("min_value", None), c.pop("max_value", None)
        if i in span:
            c["min_value"], c["max_value"] = span[i]
    read = {c["name"] for c in fields}
    system = [x for x in (meta.get("fid_column"), meta.get("geometry_name")) if x]
    for fname, fd in defs.items():
        if fd["esri_type"] in ("esriFieldTypeOID", "esriFieldTypeGeometry"):
            if fname not in system:
                system.append(fname)
        elif fname and fname not in read:
            # a type this reader does not carry (time only, raster, ...): the field still exists
            fields.append({"name": fname, "inferred_type": _ESRI_TYPES.get(fd["esri_type"], "Text"), "format_hint": None,
                           "n_sampled": 0, "n_null": 0, "n_distinct": 0, "unique_in_sample": False, "example": None,
                           "gdb_type": fd["esri_type"], "not_profiled": True})
    for c in fields:
        fd = defs.get(c["name"]) or {}
        if fd.get("alias") and not _same_words(fd["alias"], c["name"]):
            c["alias"] = fd["alias"]
        if fd.get("domain") and domains.get(fd["domain"]):
            c["domain"] = fd["domain"]
            c["domain_values"] = domains[fd["domain"]]
    info["fields"] = fields
    info["n_cols"] = len(fields)
    # OBJECTID and Shape are kept by the geodatabase itself: they need no description, and a
    # document that lists them anyway is not wrong
    info["system_fields"] = system
    if definition.get("alias") and not _same_words(definition["alias"], name):
        info["alias"] = definition["alias"]
    return info


def scan_gdb(gdb: Path) -> dict:
    """The container entry: `inner` = {layer or table name: its scan}."""
    info: dict[str, Any] = {"kind": "archive", "format": "GDB", "inner": {}}
    try:
        import pyogrio
    except ImportError:
        info["error"] = NOT_INSTALLED
        return info
    try:
        listing = [(str(n), None if g is None else str(g)) for n, g in pyogrio.list_layers(gdb)]
    except Exception as e:
        info["error"] = f"geodatabase read failed: {e}"
        return info
    layers, domains = read_definitions(gdb)
    for name, geom in listing:
        try:
            info["inner"][name] = _scan_layer(gdb, name, geom, layers.get(name) or {}, domains)
        except Exception as e:      # one unreadable layer does not hide the others
            info["inner"][name] = {"kind": "gis" if geom else "table", "format": "GDB", "layer": name, "fields": [],
                                   "error": f"layer read failed: {type(e).__name__}: {e}"}
    info["n_members"] = len(info["inner"])
    return info


def scan_gdbs_in_zip(zf: zipfile.ZipFile, names: list[str], zip_name: str) -> tuple[dict[str, dict], list[dict]]:
    """({"x.gdb/Layer": scan}, [{"name", "size_bytes", "n_layers"[, "error"]}]) for a zip's geodatabases."""
    inner: dict[str, dict] = {}
    found: list[dict] = []
    for label, members in gdbs_in_zip(names, zip_name).items():
        size = sum(zf.getinfo(m).file_size for m in members)
        rec: dict[str, Any] = {"name": label, "size_bytes": size}
        found.append(rec)
        if size > GDB_MAX_MB * 1024 * 1024:
            rec["error"] = f"geodatabase larger than {GDB_MAX_MB} MB - listed, not opened (MOTMETA_GDB_MAX_MB)"
            continue
        try:
            import pyogrio  # noqa: F401
        except ImportError:
            rec["error"] = NOT_INSTALLED
            continue
        with extracted(zf, members) as g:
            sub = scan_gdb(g)
        rec["n_layers"] = len(sub["inner"])
        if sub.get("error"):
            rec["error"] = sub["error"]
        for layer, e in sub["inner"].items():
            inner[f"{label}/{layer}"] = e
    return inner, found


# --------------------------------------------------------------------------- one column (deep checks)
def _layer_counts(gdb: Path, layer: str, column: str, limit: int) -> Optional[Counter]:
    import pyogrio
    from pyogrio import raw
    from .scan import NA_TOKENS
    names = [str(n) for n, _g in pyogrio.list_layers(gdb)]
    if layer:
        real = next((n for n in names if n.lower() == layer.lower()), None)
    else:
        real = names[0] if len(names) == 1 else None      # the file IS its only layer
    if real is None:
        return None
    fields = [str(f) for f in pyogrio.read_info(gdb, layer=real)["fields"]]
    col = next((f for f in fields if f.lower() == column.strip().lower()), None)
    if col is None:
        return None
    _m, _f, _g, data = raw.read(gdb, layer=real, columns=[col], read_geometry=False)
    out: Counter = Counter()
    for v in _column_text(data[0]):
        if len(out) >= limit:
            break
        v = v.strip()
        if v and v.lower() not in NA_TOKENS:
            out[v] += 1
    return out


def _zip_counts(zf: zipfile.ZipFile, zip_name: str, member: str, column: str, limit: int) -> Optional[Counter]:
    import io
    names = [n for n in zf.namelist() if not n.endswith("/")]
    gdbs = gdbs_in_zip(names, zip_name)
    for label, members in gdbs.items():
        if member and not (member.lower() + "/").startswith(label.lower() + "/"):
            continue
        if not member and len(gdbs) != 1:
            continue
        with extracted(zf, members) as g:
            return _layer_counts(g, member[len(label) + 1:], column, limit)
    for n in names:
        if n.lower().endswith(".zip") and member.lower().startswith(n.lower() + "/"):
            with zipfile.ZipFile(io.BytesIO(zf.read(n))) as sub:
                return _zip_counts(sub, PurePosixPath(n).name, member[len(n) + 1:], column, limit)
    return None


def column_counts(folder: Path, rel: str, column: str, limit: int) -> tuple[bool, Optional[Counter]]:
    """(is this path a geodatabase's, the counts). `rel` is `x.gdb/Layer`, `sub/x.gdb/Layer`,
    `x.zip/x.gdb/Layer`, or the container alone when it holds a single layer."""
    parts = rel.replace("\\", "/").split("/")
    for i in range(1, len(parts) + 1):
        p, rest = folder / "/".join(parts[:i]), "/".join(parts[i:])
        if is_gdb_dir(p):
            return True, _layer_counts(p, rest, column, limit)
        if p.suffix.lower() == ".zip" and p.is_file():
            if rest and ".gdb/" not in rest.lower():
                return False, None
            with zipfile.ZipFile(p) as zf:
                if not rest and not gdbs_in_zip(zf.namelist(), p.name):
                    return False, None
                return True, _zip_counts(zf, p.name, rest, column, limit)
    return False, None

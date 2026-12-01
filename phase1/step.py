"""Extract millimetre geometry and assembly counts from STEP with OCCT XDE."""

import json
import math
import sys
from importlib import import_module
from pathlib import Path

# OCP provides these submodules through a compiled extension at runtime.
occt = import_module("OCP.OCP")


def assembly_leaves(label, ancestors=()):
    shape_tool = occt.XCAFDoc.XCAFDoc_ShapeTool
    if shape_tool.IsReference_s(label):
        definition = occt.TDF.TDF_Label()
        if not shape_tool.GetReferredShape_s(label, definition):
            raise ValueError("STEP contains an unresolved assembly instance")
        label = definition
    if any(label.IsEqual(ancestor) for ancestor in ancestors):
        raise ValueError("STEP contains a cyclic assembly reference")
    if not shape_tool.IsAssembly_s(label):
        yield shape_tool.GetShape_s(label)
        return
    children = occt.collections.Sequence_TDF_Label()
    shape_tool.GetComponents_s(label, children)
    if not children.Length():
        raise ValueError("STEP contains an empty assembly")
    for index in range(1, children.Length() + 1):
        yield from assembly_leaves(children.Value(index), (*ancestors, label))


def solid_volumes(shape):
    explorer = occt.TopExp.TopExp_Explorer(shape, occt.TopAbs.TopAbs_SOLID)
    while explorer.More():
        properties = occt.GProp.GProp_GProps()
        occt.BRepGProp.BRepGProp.VolumeProperties_s(explorer.Current(), properties, True, False, False)
        yield abs(properties.Mass())
        explorer.Next()


def extract_step(path: Path) -> dict:
    reader = occt.STEPCAFControl.STEPCAFControl_Reader()
    if reader.ReadFile(str(path)) != occt.IFSelect.IFSelect_RetDone:
        raise ValueError(f"OCCT could not read STEP: {path.name}")
    transfer = reader.ChangeReader()
    lengths, angles, solid_angles = (occt.collections.Sequence_TCollection_AsciiString() for _ in range(3))
    transfer.FileUnits(lengths, angles, solid_angles)
    source_units = [lengths.Value(index).ToCString() for index in range(1, lengths.Length() + 1)]
    transfer.SetSystemLengthUnit(1.0)
    document = occt.TDocStd.TDocStd_Document(occt.TCollection.TCollection_ExtendedString("MDTV-XCAF"))
    if not reader.Transfer(document):
        raise ValueError(f"OCCT could not transfer STEP: {path.name}")
    tool = occt.XCAFDoc.XCAFDoc_DocumentTool.ShapeTool_s(document.Main())
    roots = occt.collections.Sequence_TDF_Label()
    tool.GetFreeShapes(roots)
    bounds = occt.Bnd.Bnd_Box()
    leaves = solid_count = missing_volumes = 0
    volume = 0.0
    for index in range(1, roots.Length() + 1):
        label = roots.Value(index)
        placed = tool.GetShape_s(label)
        if placed.IsNull():
            raise ValueError(f"STEP has a null root shape: {path.name}")
        occt.BRepBndLib.BRepBndLib.AddOptimal_s(placed, bounds, False, False)
        for part in assembly_leaves(label):
            leaves += 1
            masses = list(solid_volumes(part))
            solid_count += len(masses)
            if not masses or any(not math.isfinite(mass) or mass <= 0 for mass in masses):
                missing_volumes += 1
            else:
                volume += sum(masses)
    if bounds.IsVoid() or leaves == 0:
        raise ValueError(f"STEP has no measurable geometry: {path.name}")
    lower, upper = bounds.CornerMin(), bounds.CornerMax()
    extents = [lower.X(), lower.Y(), lower.Z(), upper.X(), upper.Y(), upper.Z()]
    dimensions = [extents[i + 3] - extents[i] for i in range(3)]
    if not all(math.isfinite(value) and value >= 0 for value in dimensions) or max(dimensions) <= 0:
        raise ValueError(f"STEP has invalid bounds: {path.name}")
    return {
        "bounds_mm": extents,
        "dimensions_mm": dimensions,
        "step_length_units": source_units,
        "part_instances": leaves,
        "solid_instances": solid_count,
        "volume_mm3": volume if not missing_volumes and math.isfinite(volume) else None,
        "parts_with_missing_volume": missing_volumes,
    }


if __name__ == "__main__":
    reading, output = map(Path, sys.argv[1:])
    output.write_text(json.dumps(extract_step(reading), allow_nan=False) + "\n", encoding="utf-8")

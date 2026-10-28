# AnnotatedVolume {: #metanno.ui.AnnotatedVolume }

::: metanno.ui.AnnotatedVolume
    options:
        heading_level: 2
        show_bases: false
        show_source: false
        only_class_level: true

## Load volumes from Python

`serve_volumes` turns a loader into the `describe` and `load_slices` server functions of the panel. The loader reads
any format and returns the voxels with their affine in DICOM patient coordinates, eg for a DICOM series read with
`pydicom`:

```python { .no-exec }
import functools
from pathlib import Path

import numpy as np
import pydicom

from metanno.volume import serve_volumes


@functools.lru_cache(maxsize=4)
def load_series(folder):
    slices = [pydicom.dcmread(path) for path in sorted(Path(folder).glob("*.dcm"))]
    row, col = np.array(slices[0].ImageOrientationPatient, dtype=float).reshape(2, 3)
    # Sort the slices along the normal of the image plane, ie the k axis
    normal = np.cross(row, col)
    slices.sort(
        key=lambda ds: np.dot(normal, np.array(ds.ImagePositionPatient, dtype=float))
    )
    origin = np.array(slices[0].ImagePositionPatient, dtype=float)
    step = np.array(slices[-1].ImagePositionPatient, dtype=float) - origin
    spacing_row, spacing_col = (float(x) for x in slices[0].PixelSpacing)
    affine = np.eye(4)
    # Columns of the affine are the world steps of i (along a row), j (along a column) and k (between slices)
    affine[:3, 0] = row * spacing_col
    affine[:3, 1] = col * spacing_row
    affine[:3, 2] = step / max(len(slices) - 1, 1)
    affine[:3, 3] = origin
    voxels = np.stack([ds.pixel_array for ds in slices])
    slope = float(slices[0].get("RescaleSlope", 1))
    intercept = float(slices[0].get("RescaleIntercept", 0))
    # Hounsfield units for CT, while MR series usually keep their int16 values (twice faster to download than float32)
    if (slope, intercept) != (1, 0):
        voxels = (voxels * slope + intercept).astype(np.float32)
    return {"voxels": voxels, "affine": affine}


describe, load_slices = serve_volumes(load_series)
```

- `describe(volume_id)` gives the metadata of the `volumes` prop, and `load_slices` is passed as is
- For a NIfTI file read with `nibabel`, negate the first two rows of `img.affine` (RAS to DICOM patient coordinates)
  and transpose the voxels from `(i, j, k)` to `(k, j, i)`

## Annotate studies with DataWidgetFactory

`create_volume_widget` shows the volumes of the row selected in a table, here the series of a study, and saves each
drawn shape as a row of a shapes list. Tables and forms of the shapes share its selection: selecting a row moves the
panels to its shape, and clicking a shape shows its fields in a form.

```python { .no-exec }
from pret import create_store
from pret_joy import Divider, Stack
from pret_simple_dock import Layout, Panel

from metanno import DataWidgetFactory

store = create_store(
    {"studies": [{"study_uid": "1.3.6.1.4", "patient": "A"}], "shapes": []},
    sync="prostate.pret",
)
factory = DataWidgetFactory(store)


def list_series(study):
    # Series folders of a study, as read by load_series above
    folder = f"dicom/{study['study_uid']}"
    return [
        {"id": f"{folder}/t2", "label": "T2"},
        {"id": f"{folder}/adc", "label": "ADC"},
    ]


studies = factory.create_table_widget(
    store_key="studies", primary_key="study_uid", fields=[]
)
toolbar, volume = factory.create_volume_widget(
    store_key="studies",
    primary_key="study_uid",
    store_shapes_key="shapes",
    shapes_primary_key="id",
    volumes=list_series,
    loader=load_series,
    # Plane names and edge letters in DICOM patient coordinates
    plane_labels={"xy": "axial", "xz": "coronal", "yz": "sagittal"},
    direction_labels=[["L", "R"], ["P", "A"], ["S", "I"]],
)
shapes = factory.create_table_widget(
    store_key="shapes", primary_key="id", fields=[{"key": "object", "kind": "text"}]
)
form = factory.create_form_widget(
    store_key="shapes",
    primary_key="id",
    fields=[{"key": "score", "kind": "select", "options": ["1", "2", "3", "4", "5"]}],
)
Layout(
    Panel(studies, key="Studies"),
    Panel(volume, key="Volume"),
    Panel(shapes, key="Shapes"),
    # The toolbar is a column of labelled controls, made for a side panel
    Panel(Stack(toolbar, Divider(), form, spacing=2, sx={"m": "10px"}), key="Info"),
)
```

Panels are named after the two world axes they show: `"xy"`, `"xz"` and `"yz"` are the axial, coronal and sagittal
planes. `plane_labels` renames them in the panel labels, and `direction_labels` gives the letters of the panel edges.

### Toolbar and keys

| Control | Effect |
| --- | --- |
| Layout | one volume in its slice plane with its two other planes in a column on the right, or one panel per volume |
| Move, Draw | pan and zoom, or draw with the point, polygon, lasso or box tool |
| Box tool | drag from corner to corner, and use the wheel during the drag to give the box a depth over several slices |
| New object | start a new object, eg `L2`, while a click on a shape picks its object |
| Delete shape, Delete key | remove the selected shape |
| Ctrl+Z | undo the last shape edit, in a panel or the toolbar |

While a box is drawn, the cursor follows its middle, so the other planes cut through it and draw it as it grows.

### Saved shapes

An outline is saved as:

```python { .no-exec }
{
    "id": "3f2a...",
    "study_uid": "1.3.6.1.4",
    "kind": "polygon",
    "object": "L1",
    "label": "L1",
    "thickness": 3.0,
    "points": [[1.2, -9.4, 0.5], ...],
}
```

and a box as the 4 corners of its middle slice, its `thickness` covering the slices it spans, eg 5 slices of 3 mm:

```python { .no-exec }
{
    "id": "8c1d...",
    "study_uid": "1.3.6.1.4",
    "kind": "box",
    "object": "L2",
    "label": "L2",
    "thickness": 15.0,
    "points": [[-4.0, 2.5, 6.0], [8.0, 2.5, 6.0], [8.0, 14.5, 6.0], [-4.0, 14.5, 6.0]],
}
```

- The shapes can also be a DataFrame with these columns, `points` holding a list of `[x, y, z]` lists, so that the
  `.pret` file keeps them as a table
- Without `store_shapes_key`, the toolbar only switches the layout and the volume, eg to browse studies read from a
  database before choosing the ones to annotate

### Linked volumes

All the volumes of a row share one cursor, zoom and pan, which suits the series of one exam. Images taken in different
positions, eg the four views of a mammography, should not move together, so a `space` key in the items of `volumes`
groups the volumes that do, eg by DICOM frame of reference. A shape drawn on a volume keeps its `space` and only shows
on the volumes of that space.

### Volumes as dock tabs

Many volumes do not fit one grid of panels. With `dock_anchor`, each volume becomes a tab of the dock of the view, in
the cell of its `anchor`:

- cells are anchor tabs of `default_config`, starting with `@`, and only show once a volume is in them
- the second returned value is then a function giving the panels of the open row, called where the dock is rendered
- panels are named by their label, so a panel moved by the user keeps its place for the next rows

```python { .no-exec }
from pret import component


def list_series(study):
    # 2D view then tomosynthesis of each breast, the right breast on the left
    return [
        {"id": "rcc-2d", "label": "R CC", "space": "1.2.840.1", "anchor": "@right"},
        {"id": "lcc-2d", "label": "L CC", "space": "1.2.840.2", "anchor": "@left"},
        {
            "id": "rcc-tomo",
            "label": "R CC tomosynthesis",
            "space": "1.2.840.1",
            "anchor": "@right",
        },
        {
            "id": "lcc-tomo",
            "label": "L CC tomosynthesis",
            "space": "1.2.840.2",
            "anchor": "@left",
        },
    ]


toolbar, volume_panels = factory.create_volume_widget(
    store_key="studies",
    primary_key="study_uid",
    volumes=list_series,
    loader=load_series,
    layout="sequence",
    dock_anchor="@right",
)


@component
def View():
    return Layout(
        *volume_panels(),
        Panel(studies, key="Studies"),
        Panel(toolbar, key="Toolbar"),
        default_config={
            "kind": "column",
            "children": [
                {
                    "kind": "row",
                    "size": 70,
                    "children": [{"tabs": ["@right"]}, {"tabs": ["@left"]}],
                },
                {
                    "kind": "row",
                    "size": 30,
                    "children": [{"tabs": ["Studies"]}, {"tabs": ["Toolbar"]}],
                },
            ],
        },
    )
```

- The first volume of a cell is the tab shown, and the others can be dragged next to it to compare them
- In the orthogonal layout, each volume is a tab of `dock_anchor` showing its three planes
- `arrangements` names other ways to place the volumes, offered in the toolbar, and an `anchor` can then give one cell
  per arrangement, eg `{"pairs": "@right", "tomosynthesis": "@right-tomo"}`
- A row only offers the arrangements its volumes have an anchor for, so a CT study gets no mammography layout
- With `layout=None`, a row opens in the last arrangement it offers, eg with `["grid", "pairs", "tomosynthesis"]` a
  tomosynthesis study opens in "tomosynthesis" and a CT in "grid"

### Volumes of one slice

A mammogram or the synthetic 2D view of a tomosynthesis has no depth:

- the panels parallel to it show it at any cursor depth, and their wheel and clicks keep the depth of the other
  volumes of its space
- without patient geometry, the loader can return `axis_labels` for both ends of the `i` and `j` axes, eg
  `[["P", "A"], ["L", "R"]]` from the DICOM PatientOrientation, to label the panel edges

## Add your own actions

The volume widget draws and saves shapes, and the view adds the actions of its project, eg filling slices between
outlines, running a segmentation model or exporting masks. A button reads its rows with `use_selected_rows`, computes
new rows with a server function, and saves them with `edit_rows` in one edit, so one Ctrl+Z reverts it.

A lesion is often outlined on a few slices only, eg 12, 15 and 18. The function below fills the slices in between by
blending the signed distance maps of the drawn outlines. Outlines are never matched, so a lesion drawn as one region
on a slice and two on the next splits on its own:

```python { .no-exec }
import itertools

import numpy as np
from pret.dataframe_sqlite import INTERNAL_ROW_ID
from scipy.ndimage import distance_transform_edt
from skimage.draw import polygon as fill_polygon
from skimage.measure import approximate_polygon, find_contours


def polygon_normal(points):
    # Unit normal of an (n, 3) polygon from the Newell sum of its edges
    normal = np.cross(points, np.roll(points, -1, axis=0)).sum(axis=0)
    return normal / np.linalg.norm(normal)


def plane_basis(normal):
    # Two unit vectors spanning the plane, to give polygons 2D coordinates
    u = np.cross(normal, np.eye(3)[np.argmin(np.abs(normal))])
    u /= np.linalg.norm(u)
    return u, np.cross(normal, u)


def interpolate_contours(rows, pixel_size=0.25):
    # Rows of a Store list have no `interpolated` field until a fill writes one
    drawn = [
        row for row in rows if row["kind"] == "polygon" and not row.get("interpolated")
    ]
    # Group outlines by plane orientation, eg axial apart from sagittal
    groups = []
    for row in drawn:
        points = np.asarray(row["points"], dtype=float)
        normal = polygon_normal(points)
        group = next(
            (group for group in groups if abs(normal @ group["normal"]) > 0.999), None
        )
        if group is None:
            group = {"normal": normal, "outlines": []}
            groups.append(group)
        group["outlines"].append((row, points))

    def distance_map(outlines, low, size):
        # Signed distance in mm to the filled outlines of one slice, negative inside
        mask = np.zeros((size[1], size[0]), dtype=bool)
        for _, coords in outlines:
            pixels = (coords[:, :2] - low) / pixel_size
            mask[fill_polygon(pixels[:, 1], pixels[:, 0], mask.shape)] = True
        return (
            distance_transform_edt(~mask) - distance_transform_edt(mask)
        ) * pixel_size

    new_rows = []
    for group in groups:
        normal, outlines = group["normal"], group["outlines"]
        origin = np.concatenate([points for _, points in outlines]).mean(axis=0)
        u, v = plane_basis(normal)
        step = float(np.median([row["thickness"] for row, _ in outlines]))
        # Outlines in plane coordinates, grouped by slice index along the normal
        flat = [
            (row, (points - origin) @ np.stack([u, v, normal]).T)
            for row, points in outlines
        ]
        low = (
            np.concatenate([coords[:, :2] for _, coords in flat]).min(axis=0)
            - 4 * pixel_size
        )
        high = (
            np.concatenate([coords[:, :2] for _, coords in flat]).max(axis=0)
            + 4 * pixel_size
        )
        size = np.ceil((high - low) / pixel_size).astype(int) + 1
        start = flat[0][1][:, 2].mean()
        slices = {}
        for row, coords in flat:
            idx = round(float(coords[:, 2].mean() - start) / step)
            slices.setdefault(idx, []).append((row, coords))
        for first, last in itertools.pairwise(sorted(slices)):
            first_map = distance_map(slices[first], low, size)
            last_map = distance_map(slices[last], low, size)
            first_depth = np.mean([coords[:, 2].mean() for _, coords in slices[first]])
            last_depth = np.mean([coords[:, 2].mean() for _, coords in slices[last]])
            # New rows copy the fields of the lower outline, except its id and the row identity of DataFrame shapes
            source = {
                key: value
                for key, value in slices[first][0][0].items()
                if key not in ("id", INTERNAL_ROW_ID)
            }
            for index in range(first + 1, last):
                weight = (index - first) / (last - first)
                depth = first_depth + weight * (last_depth - first_depth)
                for contour in find_contours(
                    (1 - weight) * first_map + weight * last_map, 0
                ):
                    contour = approximate_polygon(contour, tolerance=0.5)[:-1]
                    if len(contour) >= 3:
                        flat_points = low + contour[:, ::-1] * pixel_size
                        points = (
                            origin
                            + flat_points[:, :1] * u
                            + flat_points[:, 1:] * v
                            + depth * normal
                        )
                        new_rows.append(
                            {**source, "points": points.tolist(), "interpolated": True}
                        )
    return new_rows
```

The button below fills the object of the selected shape on its study. It replaces the outlines of an earlier click in
the same edit, and gives the new rows a fainter style since they are guesses to check:

```python { .no-exec }
from pret import component, use_store_snapshot
from pret.manager import server_only
from pret_joy import Button

from metanno import edit_rows, use_selected_rows

fill_slices = server_only(interpolate_contours)
# Shape selection shared by the factory widgets, taken outside the component since it runs in the browser
selected_shapes = factory.selected_rows["shapes"]


@component
def FillSlices():
    shape = use_store_snapshot(selected_shapes)["row"]
    outlines = use_selected_rows(
        store["shapes"],
        "id",
        None,
        {
            "kind": "and",
            "children": [
                {
                    "kind": "predicate",
                    "column": "study_uid",
                    "operator": "eq",
                    "value": shape["study_uid"],
                },
                {
                    "kind": "predicate",
                    "column": "object",
                    "operator": "eq",
                    "value": shape["object"],
                },
            ],
        }
        if shape
        else {"kind": "predicate", "column": "id", "operator": "in", "value": []},
    )[0]

    async def on_click(event):
        new_rows = await fill_slices(outlines)
        for row in new_rows:
            row["id"] = "".join(crypto.randomUUID().split("-"))
            row["style"] = "interpolated"
        earlier = [row for row in outlines if row["interpolated"]]
        await edit_rows(store["shapes"], "id", earlier, remove=True, insert=new_rows)

    return Button(
        "Fill slices", size="sm", variant="soft", disabled=not shape, on_click=on_click
    )
```

- `create_volume_widget(..., shape_styles={"interpolated": {"opacity": 0.5}})` defines the style
- The button goes below the toolbar, eg `Stack(toolbar, FillSlices(), Divider(), form)`
- A filled row keeps the fields of the drawn outline below it:

```python { .no-exec }
{
    "id": "9b0e...",
    "study_uid": "1.3.6.1.4",
    "kind": "polygon",
    "object": "L1",
    "label": "L1",
    "thickness": 3.0,
    "points": [[1.2, -9.4, 3.5], ...],
    "interpolated": True,
    "style": "interpolated",
}
```

## Show masks over the volumes

A segmentation made outside the viewer, eg by a model, is a volume of integer labels. The `overlays` of a volume item
draw such volumes over it, eg to compare the masks of two readers and a model on the same T2:

```python { .no-exec }
def list_series(study):
    folder = f"dicom/{study['study_uid']}"
    return [
        {
            "id": f"{folder}/t2",
            "label": "T2",
            "overlays": [
                {
                    "id": f"{folder}/reader-1.nii.gz",
                    "label": "Reader 1",
                    "color": "red",
                },
                {
                    "id": f"{folder}/model.nii.gz",
                    "label": "Model",
                    "color": "#2f80ed",
                    "opacity": 0.3,
                },
            ],
        }
    ]
```

- `loader` reads overlay ids like the others, and each overlay is placed by its own affine, so any grid works
- Label 0 is transparent, and without `color` each label gets its own color, eg for the structures of an atlas
- The toolbar has one button per overlay label to show or hide it, and at most 3 overlays are drawn over a volume
- Overlays are read only, outlines stay the way to draw and edit

## Display windows

A volume item can name display windows as `[level, width]`, offered in the "Window" list of the toolbar, eg the
standard CT windows:

```python { .no-exec }
{"id": "ct", "label": "CT", "windows": {"Lung": [-600, 1500], "Bone": [400, 1800]}}
```

Picking "Lung" applies it to every volume of the row that has a "Lung" window, and the next rows keep it until
"Default" is picked. A right drag still changes the window of one panel.

## Export masks

Outlines and boxes become a mask on the grid of a volume, eg to save a segmentation as NIfTI. A voxel gets the label of
a shape when its centre lies inside the shape's slab, ie the outline extruded by half its `thickness` on each side. With
`polygon_normal` and `plane_basis` from the fill example above:

```python { .no-exec }
from skimage.measure import points_in_poly


def rasterize_shapes(rows, affine, shape, label_key="object"):
    # Labels numbered from 1 in order of first appearance, later rows win where slabs overlap
    polygons = [row for row in rows if row["kind"] in ("polygon", "box")]
    values = list(dict.fromkeys(row[label_key] for row in polygons))
    mask = np.zeros(shape, dtype=np.uint8 if len(values) < 256 else np.uint16)
    affine = np.asarray(affine, dtype=float)
    inverse = np.linalg.inv(affine)
    for row in polygons:
        points = np.asarray(row["points"], dtype=float)
        normal = polygon_normal(points)
        half = row["thickness"] / 2
        # Voxel box around the slab
        corners = np.concatenate([points + half * normal, points - half * normal])
        ijk = corners @ inverse[:3, :3].T + inverse[:3, 3]
        low = np.maximum(np.floor(ijk.min(axis=0)).astype(int), 0)
        high = np.minimum(
            np.ceil(ijk.max(axis=0)).astype(int), np.array(shape[::-1]) - 1
        )
        if np.any(low > high):
            continue
        k, j, i = np.meshgrid(
            *[np.arange(low[axis], high[axis] + 1) for axis in (2, 1, 0)], indexing="ij"
        )
        offsets = (
            np.stack([i, j, k], axis=-1) @ affine[:3, :3].T + affine[:3, 3] - points[0]
        )
        inside = np.abs(offsets @ normal) <= half
        u, v = plane_basis(normal)
        flat = (points - points[0]) @ np.stack([u, v]).T
        inside[inside] = points_in_poly(offsets[inside] @ np.stack([u, v]).T, flat)
        mask[k[inside], j[inside], i[inside]] = values.index(row[label_key]) + 1
    return mask, values


volume = load_series("dicom/1.3.6.1.4/t2")
mask, values = rasterize_shapes(
    store["shapes"], volume["affine"], volume["voxels"].shape[-3:]
)
# mask has the (k, j, i) shape of the voxels, label n is values[n - 1], eg "L1"
```

These examples need `scipy` and `scikit-image`.

# Spiny morphology pack format, version 1

One file per `morphology_with_spines` asset: the neuron's morphology, its spine table, its soma and
its spines at two levels of detail, for the viewer of a morphology with spines. All lengths are in
micrometres, all numbers little-endian.

The file is read in three parts, each one byte range:

| Part | Holds | Read |
| --- | --- | --- |
| `morphology` | header, index, `table`, `points`, `structure` | when the results tab opens |
| `view` | `soma`, `spine-offsets`, `spine-codecs`, `spines`, `full-offsets`, `full-codecs` | when the 3D view opens |
| `full` | `full` | by spine, as the view zooms in |

Every request for a range names the file's sha256, so a range is never read from a file other than
the one its index came from.

## Header

| Offset | Type | Value |
| --- | --- | --- |
| 0 | 4 bytes | `SMPK` |
| 4 | u16 | format version, `1` |
| 6 | u16 | `0` |
| 8 | u32 | length of the index in bytes, a multiple of 4 |
| 12 | | the index: JSON in UTF-8, padded with spaces |

The sections follow the index. A section's `offset` counts from the end of the index, and every
section starts on a multiple of 4 bytes, padded with zeros.

## Index

```json
{
  "neuron": "864691135309722950",
  "spines": 3740,
  "fields": ["x", "y", "z", "..."],
  "typeNames": ["branched", "irregular", "..."],
  "morphology": { "points": 142908, "sections": 362 },
  "soma": { "triangles": 142432, "codec": 0 },
  "levels": {
    "view": { "triangles": 3800000, "errorUm": 0.001, "normalWeight": 0.05, "normalBits": 8 },
    "full": { "triangles": 26300000 }
  },
  "sections": [{ "name": "table", "offset": 0, "length": 403920 }],
  "parts": { "morphology": [0, 2700000], "view": [2700000, 13900000], "full": [13900000, 40600000] }
}
```

`parts` are absolute byte ranges, end excluded. Unknown keys are ignored, so a key can be added
without a new version.

## Sections

| Name | Type | Holds |
| --- | --- | --- |
| `table` | f32, `spines × fields.length` | One row per spine, in the order of `fields` (below) |
| `points` | f32, `points × 4` | The morphology's points as the H5 stores them: x, y, z, diameter |
| `structure` | i32, `sections × 3` | First point, type and parent of each section, as the H5 stores them. Row 0 is the soma |
| `soma` | Draco or raw, as `soma.codec` says | The soma mesh, simplified by shape, positions only |
| `spine-offsets` | u32, `spines + 1` | Where each spine's mesh starts in `spines`, and where the last one ends |
| `spine-codecs` | u8, `spines`, padded | How each spine's mesh in `spines` is stored: 0 Draco, 1 raw |
| `spines` | | The spines simplified, with the full mesh's normals |
| `full-offsets` | u32, `spines + 1` | As `spine-offsets`, for `full` |
| `full-codecs` | u8, `spines`, padded | As `spine-codecs`, for `full` |
| `full` | | The spines at full detail, positions only |

A spine's mesh is in its own frame, with +Y along its axis. It is placed by rotating it by
`qx, qy, qz, qw` and moving it by `x, y, z`.

### Draco

A Draco mesh, edgebreaker, compression level 5. Positions are quantized to steps of at most 1 nm;
normals, where there are any, to `levels.view.normalBits` bits. Draco drops triangles whose
corners fall on one quantized point, and nothing else. The index's triangle counts
(`soma.triangles`, `levels.*.triangles`) are those encoded, before Draco drops any: a viewer may
decode a few fewer, and should size buffers from what it decodes.

### Raw

What Draco cannot encode (one spine of 3,740 in the sample) is stored as is, and so is a mesh without triangles, with both counts 0. A spine without triangles has an `area`, `diagonal`, `radius` and `fullTriangles` of 0 and its box centre where it is placed.

| Type | Holds |
| --- | --- |
| u32 | vertex count `V` |
| u32 | index count `I` |
| f32, `V × 3` | positions |
| f32, `V × 3` | normals, in `spines` only |
| u32, `I` | indices, three a triangle |

## Table fields

| Field | Holds |
| --- | --- |
| `x`, `y`, `z` | `afferent_surface_*`: where the spine is placed |
| `qx`, `qy`, `qz`, `qw` | `spine_rotation_*` |
| `ax`, `ay`, `az` | `spine_orientation_vector_*` |
| `length` | `spine_length` |
| `section` | `afferent_section_id`, a row of `structure` |
| `sectionPos` | `afferent_section_pos` |
| `type` | `spine_type`, an index into `typeNames` |
| `arbor` | The first section of the spine's arbor, a row of `structure` |
| `area` | Surface of the full mesh |
| `diagonal` | Diagonal of the full mesh's box, in the spine's frame |
| `headLength`, `neckLength` | Extent along +Y of the head's and the neck's triangles, NaN without a split |
| `pathToSoma` | Path length along the morphology from the soma to the spine's segment and offset |
| `tx`, `ty`, `tz` | Unit tangent of the section at the spine |
| `cx`, `cy`, `cz` | Centre of the full mesh's box, placed |
| `radius` | Half the diagonal |
| `centerX`, `centerY`, `centerZ` | `afferent_center_*` |
| `fullTriangles` | Triangles of the full mesh, as the H5 stores it: what a swap to full detail costs |

Statistics come from the full meshes, never from the simplified ones.

## Versions

A change a version 1 reader cannot read raises the version. The API builds only its own version
and refuses a request for another, so a viewer and a server of different releases fail clearly.

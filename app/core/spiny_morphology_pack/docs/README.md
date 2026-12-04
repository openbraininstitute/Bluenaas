# Spiny morphology pack

A spiny morphology pack holds a morphology with spines in the form the web app's viewer reads: the
morphology, a table of the spines, the soma, and the spines' meshes at two levels of detail. It is
built from the cell morphology's `morphology_with_spines` asset, an H5 file. The format is in
[format.md](format.md).

## Built on demand

- `POST /cell-morphology/{morphology_id}/spiny-morphology-pack?version=<int>` gives the pack's status: its
  size, sha256 and the byte ranges of its parts once it is ready. It queues the build if the pack
  is neither built nor building. A `version` other than the one this server builds is refused
  with 409.
- `GET /cell-morphology/{morphology_id}/spiny-morphology-pack?sha256=<hex>` serves the pack, a part at a time
  by Range requests. It answers 404 while the pack is not built and 409 if the pack is not the one
  of that sha256, in which case the viewer asks for the status again. It never queues a build.

Both check, with the user's token, that the user may read the morphology. A viewer sends many
range requests, so the answer is kept for 60 seconds per token, project and morphology.

A morphology without that asset, or with one over 2 GiB, is refused without a build. A file the
builder can't read is refused once its build has run (`invalid_file`).

## Cache

The pack is kept under its asset's id. The cache is shared by every user, and entitycore keeps
the sha256 an uploader declares for a multipart upload without checking it, so a key by digest
would let one user's file stand in for another's.

```
<STORAGE_PATH>/spiny-morphology-pack/e<epoch>/v<version>/<asset id split as uuid_subpath>/
```

`version` is `SPINY_MORPHOLOGY_PACK_VERSION` in `app/domains/cell_morphology/spiny_morphology_pack.py`, which the API
reads without the builder's dependencies. A new version builds every pack again. The cache is
cleared, like the others, with `DELETE /admin/cache/spiny-morphology-pack`.

## Queue

Files up to 300 MiB are built on `low`, larger ones on `4cpu-16gb`. On one core of an M4 Pro, a
file of 282 MB builds in 13.6 s, peaks at 0.72 GB of memory and gives a pack of 38.5 MB; one of
2.13 GB builds in 108 s, peaks at 4.79 GB and gives a pack of 283 MB. Memory peaks while the H5 is
read, then stays flat.

## Libraries

The simplifier is meshoptimizer 1.2, vendored in `vendor/meshoptimizer` and built by
`make simplifier` into `build/libmeshopt_simplifier.so`, which `simplify.py` loads with ctypes.
Draco comes from DracoPy.
